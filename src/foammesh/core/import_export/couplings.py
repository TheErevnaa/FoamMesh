"""Plan 49 SR4: the couplings an exported mesh is given after its split.

OpenFOAM 13 couples two regions non-conformally, and joins a periodic pair
on a snapped mesh, only with ``createNonConformalCouples`` -- and only once
the mesh is split into its regions: ``splitMeshRegions`` drops every coupled
patch made before it, and the positional form of the utility cannot name a
patch in another region (SR0 probe 2). So the export, which is where the
split happens, makes them, from the ``couplings`` the case builder recorded
in the case group manifest.

Engine-agnostic: it reads patch names and region meshes on disk and nothing
about the mesher, so any route that records the same list is coupled the
same way.

The written dictionary is OpenFOAM 13's ``createNonConformalCouplesDict``
(``etc/caseDicts/annotated/createNonConformalCouplesDict``):

* a region interface: ``owner { region <r1>; patch <p1>; }
  neighbour { region <r2>; patch <p2>; }`` -- each region gains a
  ``nonConformalMappedWall`` patch (DP-5761, DP-5762);
* a periodic pair: ``patches (<owner> <neighbour>);`` and its transform,
  with ``region <r>;`` on a multi-region case -- a ``nonConformalCyclic``
  pair.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from foammesh.db.surface_intent import REGION_EACH_SIDE
from foammesh.support.foam_word import named_dictionaries

DICTIONARY = 'createNonConformalCouplesDict'


class CouplingRefusal(RuntimeError):
    """A coupling the exported mesh cannot be given, named and explained."""


def recorded_couplings(case_path) -> list[dict]:
    """The couplings the mesher of the current mesh recorded; ``[]`` for none.

    snappy records them in the case group manifest, Gmsh in its publication
    record (``core/gmsh/role_publication``). DP-5762 / DP-5790: the export
    read only the manifest, so a Gmsh-meshed interface was never coupled.
    Both records outlive a run of the other mesher, so the one read is the
    publisher's, named by the patch-identity sidecar; with two records and
    no publisher on record, which one applies is not guessed.
    """
    from foammesh.core.gmsh.role_publication import \
        recorded_couplings as gmsh_couplings
    from foammesh.core.import_export.handoff import imported_mesh
    from foammesh.core.mesh import moved_pairs, transform_record
    from foammesh.openfoam.case_builder import group_manifest_path

    if imported_mesh(case_path):
        # DP-7508. The records are of the mesh that was there before.
        return []
    # DP-7741. The records are of the mesh as it was made; the distance, the
    # axis and the centre of a pair go with it when it is moved.
    frame = transform_record.load(case_path)
    snappy, gmsh = ([moved_pairs.moved_pair(frame, item) for item in found]
                    for found in (
                        _manifest_couplings(group_manifest_path(case_path)),
                        gmsh_couplings(case_path)))
    engine = _publishing_engine(case_path)
    if engine == 'gmsh':
        return gmsh
    if engine == 'snappy':
        return snappy
    if snappy and gmsh:
        raise CouplingRefusal(
            'the case holds couplings recorded by both snappyHexMesh and '
            'Gmsh, and no record says which mesher published the current '
            'mesh; run the mesher again before exporting.')
    return snappy or gmsh


def pairs_left_for_export(case_path) -> int:
    """How many pairs the snappyHexMesh mesh holds as plain walls until Export.

    snappy records its pairs in the case group manifest and the export joins
    them; the mesh itself shows two walls. Gmsh builds its pairs in the mesh,
    so for a Gmsh-published mesh there is nothing left for Export to join --
    except (DP-6678) a periodic pair set non-conformal, which Gmsh meshes as
    two plain patches and records for the export to couple.
    """
    return len(couplings_left_for_export(case_path))


def couplings_left_for_export(case_path) -> list[dict]:
    """The couplings :func:`pairs_left_for_export` counts, each with its
    ``kind`` (``non_conformal`` for a region interface)."""
    from foammesh.openfoam.case_builder import group_manifest_path
    if _publishing_engine(case_path) == 'gmsh':
        from foammesh.core.gmsh.role_publication import (
            recorded_couplings as gmsh_couplings)
        return [item for item in gmsh_couplings(case_path)
                if str(item.get('kind') or '') == 'periodic']
    return _manifest_couplings(group_manifest_path(case_path))


def _manifest_couplings(path) -> list[dict]:
    if not path.is_file():
        return []
    try:
        manifest = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    couplings = manifest.get('couplings') if isinstance(manifest, dict) \
        else None
    return [item for item in (couplings or ()) if isinstance(item, dict)]


def _publishing_engine(case_path) -> str:
    """``gmsh``/``snappy`` from the patch-identity sidecar, else ``''``."""
    from foammesh.core.quality import patch_identity

    path = (Path(case_path) / 'foammesh' / 'quality' / 'geometry'
            / patch_identity.IDENTITY_FILENAME)
    try:
        document = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return ''
    return str(document.get('engine_id') or '') \
        if isinstance(document, dict) else ''


def boundary_names(path) -> list[str]:
    """The patch names of one ``polyMesh/boundary`` file, in order."""
    path = Path(path)
    if not path.is_file():
        return []
    text = path.read_text(encoding='utf-8', errors='replace')
    start = text.find('(', text.find('}', text.find('FoamFile'))
                      if 'FoamFile' in text else 0)
    body = text[start + 1:] if start >= 0 else text
    return [name for name, *_rest in named_dictionaries(body)]


def rename_patch(path, old: str, new: str) -> None:
    """Rename one patch of a ``polyMesh/boundary`` file in place."""
    path = Path(path)
    # The file's own line endings are kept: OpenFOAM reads it in WSL. A
    # blank line may stand between the name and its brace (PyFoam's layout).
    with open(path, encoding='utf-8', newline='') as handle:
        text = handle.read()
    pattern = re.compile(
        rf'(^[ \t]*){re.escape(old)}([ \t]*(?:\r?\n[ \t]*)+\{{)',
        re.MULTILINE)
    replaced, count = pattern.subn(rf'\g<1>{new}\g<2>', text, count=1)
    if count != 1:
        raise CouplingRefusal(f'patch {old} was not found in {path}')
    with open(path, 'w', encoding='utf-8', newline='') as handle:
        handle.write(replaced)


def _vector(values) -> str:
    return '(' + ' '.join(f'{float(value):.17g}' for value in values) + ')'


def _inverse(values) -> list:
    """Each number negated; zero stays plain zero, never ``-0``."""
    return [0.0 - float(value) for value in values]


def _where(found: dict, patch: str) -> list:
    return [region for region, names in found.items() if patch in names]


def plan(couplings, meshes: dict) -> tuple[list[tuple], list[str]]:
    """``(renames, entries)`` for ``couplings`` on the region meshes.

    ``meshes`` maps a region name (``None`` for a single-region case) to its
    ``polyMesh/boundary`` path. ``renames`` is ``(region, old, new)`` per
    patch to rename before the utility runs; ``entries`` are the dictionary
    entries, one per coupling. Refuses -- naming the coupling, the reason and
    the remedy -- what the mesh cannot be given.
    """
    found = {region: boundary_names(path) for region, path in meshes.items()}
    multi = len(found) > 1 or None not in found
    renames, entries = [], []
    for coupling in couplings:
        kind = str(coupling.get('kind') or '')
        name = str(coupling.get('name') or 'coupling')
        owner = str(coupling.get('owner_patch') or '')
        neighbour = str(coupling.get('neighbour_patch') or '')
        if kind == 'non_conformal':
            baffle = str(coupling.get('baffle_patch') or f'{owner}_slave')
            if not multi:
                raise CouplingRefusal(
                    f'Interface {name}: a non-conformal region interface '
                    'joins two regions, and this export has one region, so '
                    'its two sides would stay two uncoupled patches. '
                    # DP-8256. A Gmsh region is a solid with a type.
                    + ('Give both bodies the type Fluid or Solid under 4. '
                       'Structure > Volume controls > Type, then mesh again.'
                       if coupling.get('source') == 'gmsh' else
                       f'Unlock and {REGION_EACH_SIDE}, and mesh again; or '
                       'make the surface a blocking baffle or an internal '
                       'face.'))
            owner_at = _where(found, owner)
            other = baffle if _where(found, baffle) else neighbour
            other_at = _where(found, other)
            if len(owner_at) != 1 or len(other_at) != 1:
                raise CouplingRefusal(
                    f'Interface {name}: the exported mesh does not hold its '
                    f'two sides once each ({owner}: '
                    f'{", ".join(map(str, owner_at)) or "none"}; {other}: '
                    f'{", ".join(map(str, other_at)) or "none"}). Mesh the '
                    'case again so the interface is cut, then export.')
            first, second = owner_at[0], other_at[0]
            if first == second:
                raise CouplingRefusal(
                    f'Interface {name}: both of its sides ended in region '
                    f'{first}, so it joins no two regions. '
                    + ('Check the bodies on 4. Structure > Volume controls: '
                       'each side needs a region of its own.'
                       if coupling.get('source') == 'gmsh' else
                       'Check the region points: one must lie on each side '
                       'of the interface.'))
            owner_zone = coupling.get('owner_zone')
            neighbour_zone = coupling.get('neighbour_zone')
            swapped = ((owner_zone and first != owner_zone
                        and second == owner_zone)
                       or (neighbour_zone and first == neighbour_zone
                           and second != neighbour_zone))
            if swapped:
                # snappy put the owner surface's name on the side that lies
                # in the neighbour's region: the names follow the regions.
                renames.append((first, owner, neighbour))
                if other != owner:
                    renames.append((second, other, owner))
                first, second = second, first
            elif other != neighbour:
                renames.append((second, other, neighbour))
            entries.append(
                f'{name}\n{{\n'
                f'    owner\n    {{\n        region {first};\n'
                f'        patch {owner};\n    }}\n'
                f'    neighbour\n    {{\n        region {second};\n'
                f'        patch {neighbour};\n    }}\n}}\n')
        elif kind == 'periodic':
            owner_at, neighbour_at = _where(found, owner), _where(found, neighbour)
            common = [region for region in owner_at if region in neighbour_at]
            if len(common) != 1:
                raise CouplingRefusal(
                    f'Periodic pair {name}: its two sides {owner} and '
                    f'{neighbour} are not both in one region of the exported '
                    'mesh, and a periodic pair couples one region to itself. '
                    'Pair two boundaries of the same region.')
            lines = [f'{name}\n{{\n']
            if common[0] is not None:
                lines.append(f'    region {common[0]};\n')
            lines.append(f'    patches ({owner} {neighbour});\n')
            transform = str(coupling.get('transform') or '')
            # DP-6678. The pair stores the transform that carries its first
            # side onto its second. OpenFOAM reads the entry's transform the
            # other way (second onto first, as a cyclic patch does), so the
            # dictionary holds the inverse. MEASURED 2026-12-08 on OpenFOAM
            # 13, fixture ``sector`` and a unit box: as stored, patchToPatch
            # answers "No couplings found" and the pair joins nothing;
            # inverted, coverage is 1.
            if transform == 'translational':
                lines.append('    transform translational;\n')
                lines.append('    separation ' + _vector(
                    _inverse(coupling.get('separation'))) + ';\n')
            elif transform == 'rotational':
                lines.append('    transform rotational;\n')
                lines.append(f'    rotationAxis '
                             f'{_vector(coupling.get("rotationAxis"))};\n')
                lines.append(f'    rotationCentre '
                             f'{_vector(coupling.get("rotationCentre"))};\n')
                angle, = _inverse([coupling.get('rotationAngle')])
                lines.append(f'    rotationAngle {angle:.17g};\n')
            else:
                raise CouplingRefusal(
                    f'Periodic pair {name}: it has no translation or rotation.'
                    ' Give the pair its transform.')
            lines.append('}\n')
            entries.append(''.join(lines))
    return renames, entries


def dictionary_text(entries) -> str:
    header = ('FoamFile\n{\n    format      ascii;\n    class       dictionary;\n'
              '    location    "system";\n'
              f'    object      {DICTIONARY};\n}}\n\n')
    return header + '\n'.join(entries)


def write(case_root, entries) -> Path:
    path = Path(case_root) / 'system' / DICTIONARY
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dictionary_text(entries), encoding='ascii', newline='\n')
    return path


def coupled_patch_types(meshes: dict) -> dict:
    """``{region: {patch: type}}`` of the non-conformal patches on disk."""
    result = {}
    for region, path in meshes.items():
        path = Path(path)
        if not path.is_file():
            continue
        text = path.read_text(encoding='utf-8', errors='replace')
        found = {}
        for match in re.finditer(
                r'^[ \t]*(\S+)[ \t]*(?:\r?\n[ \t]*)+\{[^}]*?\btype[ \t]+'
                r'(nonConformal\w*)[ \t]*;', text, re.MULTILINE):
            found[match.group(1)] = match.group(2)
        result[region] = found
    return result


# -- DP-6678: what createNonConformalCouples joined ------------------------
#
# The utility says it itself (OpenFOAM 13, ``patchToPatch``), once per
# couple, after the list of couples it is adding:
#
#     Adding nonConformalCyclic interfaces between patches:
#         (sector_a sector_b)
#     In regions:
#         (region0 region0)
#     Named:
#         (sector_on_sector_a sector_on_sector_b)
#     With transform:
#         transformType   rotational;
#     ...
#     patchToPatch: Calculating couplings between ...
#         source patch sector_a with 3405 faces and ...
#         target patch sector_b with 3413 faces ...
#         Source min/average/max coverage = 0.9999/0.9999/1
#         Target min/average/max coverage = 0.9991/0.9999/1
#         33910 couplings calculated in 0.07s
#
# or, for a pair whose sides do not meet, ``No couplings found`` in place of
# the coverage lines. In a case of several regions every line of the second
# block starts with the region's name, and the sides read ``source patch
# <p> in region <r>``.

#: The code the API answers when a couple joined no face.
JOINED_NOTHING = 'coupling_joined_nothing'

#: An average coverage under this, on either side, is said at Export.
#: MEASURED 2026-12-08 on OpenFOAM 13 (plans/evidence/dp6678/periodic-form/
#: coverage/angle_coverage_summary.txt). The healthy couples average 0.99984
#: to 1.0001 (snappy sector, Gmsh sector, rotor sliding pair, two-region
#: wall), while one face of the snapped snappy sector reads 0.793: the
#: lowest face says nothing about the pair, so the average is judged. The
#: Gmsh 90 degree sector with its angle typed wrong averages 0.99998 at
#: 89.9, 0.7036 at 89.5, 0.3585 at 89, 0.183 at 88 and 0.043 at 80. The
#: threshold lies between the lowest healthy average (a shortfall of
#: 0.00016) and the first wrong one (0.7036), sixty shortfalls under the
#: healthy pairs. A tenth of a degree is not seen by it.
LOW_COVERAGE = 0.99

#: How the sentence the Export page shows of such a couple begins. The page
#: knows the line by it and shows it with its warnings, in the warning
#: colour; the task's other notes stay plain.
LAST_EXPORT = 'Last export. '

_ADDING = re.compile(r'Adding (nonConformal\w+) interfaces between patches')
_TWO_WORDS = re.compile(r'\(\s*(\S+)\s+(\S+)\s*\)')
_TRANSFORM = re.compile(r'\btransformType\s+(\w+)\s*;')
_BLOCK = re.compile(r'patchToPatch: Calculating couplings between')
_SIDE = re.compile(
    r'\b(source|target) patch (\S+)(?: in region (\S+))? with (\d+) faces')
_COVERAGE = re.compile(
    r'\b(Source|Target) min/average/max coverage = ([^/\s]+)/([^/\s]+)/(\S+)')
_COUNT = re.compile(r'\b(\d+) couplings calculated')
_NONE_FOUND = re.compile(r'\bNo couplings found\b')
_BLOCK_END = re.compile(r'fvMeshStitcher|Writing mesh|^End\b')


def _number(text):
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if value == value and abs(value) != float('inf') else None


def _couple_name(named: str, patch: str) -> str:
    """``sector`` from ``sector_on_sector_a`` (made on ``sector_a``)."""
    tail = '_on_' + patch
    if named.endswith(tail):
        return named[:-len(tail)]
    return named.split('_on_', 1)[0]


def read_coverage(text: str) -> list[dict]:
    """What ``createNonConformalCouples`` printed for each couple.

    One record per couple the utility says it adds, in its order::

        {'name', 'type', 'transform', 'patches': [a, b], 'regions': [r, r],
         'coupledPatches': [name_on_a, name_on_b], 'reported': bool,
         'couplings': int | None,
         'source': {'patch', 'faces', 'min', 'average', 'max'} | None,
         'target': {...} | None}

    ``reported`` is False when the output holds no ``patchToPatch`` block
    for the couple: nothing is known then, and nothing is concluded. A
    couple that joined nothing has ``reported`` True, ``couplings`` 0 and
    no coverage numbers (the utility prints none).
    """
    couples, blocks = [], []
    couple = block = None
    expect = ''
    for line in str(text or '').splitlines():
        found = _ADDING.search(line)
        if found:
            couple = {'type': found.group(1), 'transform': '',
                      'patches': [], 'regions': [], 'coupledPatches': []}
            couples.append(couple)
            expect, block = 'patches', None
            continue
        if _BLOCK.search(line):
            block = {'sides': {}, 'coverage': {}, 'couplings': None,
                     'none': False, 'taken': False}
            blocks.append(block)
            couple, expect = None, ''
            continue
        if block is not None:
            if _BLOCK_END.search(line):
                block = None
                continue
            found = _SIDE.search(line)
            if found:
                block['sides'][found.group(1)] = {
                    'patch': found.group(2), 'region': found.group(3) or '',
                    'faces': int(found.group(4))}
                continue
            found = _COVERAGE.search(line)
            if found:
                block['coverage'][found.group(1).lower()] = [
                    _number(found.group(index)) for index in (2, 3, 4)]
                continue
            found = _COUNT.search(line)
            if found:
                block['couplings'] = int(found.group(1))
            elif _NONE_FOUND.search(line):
                block['none'] = True
            continue
        if couple is None:
            continue
        if 'In regions' in line:
            expect = 'regions'
        elif line.strip().startswith('Named'):
            expect = 'coupledPatches'
        elif 'With transform' in line:
            expect = 'transform'
        elif expect == 'transform':
            found = _TRANSFORM.search(line)
            if found:
                couple['transform'] = found.group(1)
                expect = ''
        elif expect:
            found = _TWO_WORDS.search(line)
            if found:
                couple[expect] = [found.group(1), found.group(2)]
                expect = ''

    records = []
    for couple in couples:
        patches = list(couple['patches'])
        named = list(couple['coupledPatches'])
        record = {
            'name': (_couple_name(named[0], patches[0])
                     if named and patches else ''),
            'type': couple['type'], 'transform': couple['transform'],
            'patches': patches, 'regions': list(couple['regions']),
            'coupledPatches': named, 'reported': False, 'couplings': None,
            'source': None, 'target': None}
        records.append(record)
        if len(patches) != 2:
            continue
        for block in blocks:
            sides = block['sides']
            if block['taken'] or set(sides) != {'source', 'target'}:
                continue
            if {sides['source']['patch'],
                    sides['target']['patch']} != set(patches):
                continue
            told = {side['region'] for side in sides.values()
                    if side['region']}
            if told and couple['regions'] and not told <= set(
                    couple['regions']):
                continue
            block['taken'] = True
            record['reported'] = block['none'] or block[
                'couplings'] is not None or bool(block['coverage'])
            record['couplings'] = (0 if block['none']
                                   else block['couplings'])
            for side in ('source', 'target'):
                low, average, high = block['coverage'].get(
                    side) or (None, None, None)
                record[side] = {
                    'patch': sides[side]['patch'],
                    'faces': sides[side]['faces'],
                    'min': low, 'average': average, 'max': high}
            break
    return records


def joined_nothing(record) -> bool:
    """The utility looked for the couple's faces and joined none."""
    return bool(record.get('reported')) and not int(
        record.get('couplings') or 0)


def low_coverage(record) -> bool:
    """Joined, with an average coverage under :data:`LOW_COVERAGE`."""
    if not record.get('reported') or joined_nothing(record):
        return False
    return any(
        (record.get(side) or {}).get('average') is not None
        and record[side]['average'] < LOW_COVERAGE
        for side in ('source', 'target'))


def default_labels(couplings) -> dict:
    """``{dictionary name: 'Periodic pair sector'}`` for the recorded
    couplings; the caller adds the couples it made itself."""
    labels = {}
    for item in couplings or ():
        name = str(item.get('name') or '')
        if not name:
            continue
        labels[name] = ('Interface ' if str(item.get('kind') or '')
                        == 'non_conformal' else 'Periodic pair ') + name
    return labels


def _label(record, labels) -> str:
    name = str(record.get('name') or '')
    return str((labels or {}).get(name) or f'Pair {name}'.strip())


def _percent(value) -> str:
    """``98.89 %``: cut, not rounded, so a low figure never reads as 99."""
    return f'{int(float(value) * 10000) / 100:g} %'


def _what_to_check(record) -> str:
    transform = str(record.get('transform') or '')
    if transform == 'rotational':
        return ('Check its transform: the rotation axis, centre and angle '
                'must carry the first side onto the second. Check that the '
                'two sides are the right boundaries.')
    if transform == 'translational':
        return ('Check its transform: the translation must carry the first '
                'side onto the second. Check that the two sides are the '
                'right boundaries.')
    return ('Check its two sides: they must lie on each other. It has no '
            'transform to check.')


def refusal_text(record, labels=None) -> str:
    """Why an export whose couple joined nothing is refused."""
    sides = ' and '.join(
        f'{(record.get(side) or {}).get("patch")} '
        f'({(record.get(side) or {}).get("faces")} faces)'
        for side in ('source', 'target'))
    return (f'{_label(record, labels)}: OpenFOAM joined '
            f'none of the faces of {sides}, so the two sides would stay '
            'uncoupled. The case is not exported. '
            + _what_to_check(record))


def coverage_note(record, labels=None) -> str:
    """What the Export page says of one couple, or ``''``.

    A sentence for a couple that joined with low coverage, and for one the
    utility did not report on; nothing for a couple that joined well.
    """
    label = _label(record, labels)
    if not record.get('reported'):
        return (f'{label}: OpenFOAM did not say how much '
                'of its two sides joined, so this export did not check it.')
    if not low_coverage(record):
        return ''
    parts = [f'{_percent(record[side]["average"])} of '
             f'{record[side]["patch"]}'
             for side in ('source', 'target')
             if (record.get(side) or {}).get('average') is not None]
    return (f'{label}: only {" and ".join(parts)} joined (average coverage '
            'reported by OpenFOAM). '
            + _what_to_check(record))


def coverage_summary(record, labels=None) -> dict | None:
    """The record of one couple the export files and the hand-off carries.

    ``None`` when the utility reported nothing for it.
    """
    if not record.get('reported'):
        return None
    return {
        'name': str(record.get('name') or ''),
        'label': _label(record, labels),
        'coupledPatches': list(record.get('coupledPatches') or ()),
        'couplings': int(record.get('couplings') or 0),
        'low': low_coverage(record),
        'threshold': LOW_COVERAGE,
        'source': dict(record.get('source') or {}),
        'target': dict(record.get('target') or {}),
        'note': coverage_note(record, labels)}


def with_coverage(couplings, coverage) -> list:
    """*couplings* with each record's ``coverage`` (by dictionary name)."""
    found = {str(item.get('name') or ''): item for item in coverage or ()
             if isinstance(item, dict)}
    result = []
    for item in couplings or ():
        name = str(item.get('name') or '') if isinstance(item, dict) else ''
        if name and name in found:
            item = dict(item, coverage=dict(found[name]))
        result.append(item)
    return result
