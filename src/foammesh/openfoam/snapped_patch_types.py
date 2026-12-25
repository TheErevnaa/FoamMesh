"""The mesh type of a symmetry face while snappyHexMesh works on it.

DP-8068. snappyHexMesh moves only the faces it counts as its own, and
``meshRefinement::meshedPatches`` leaves every patch of a constraint type out
of them: a patch that is ``symmetry`` while the mesh is snapped is never
moved onto its surface. MEASURED on a box of 200 x 100 x 100 mm in 9 mm
cells: the flat face stood 4.00 mm off its plane, all 312 points of it, after
Snap and after Layers, and at 0.00 mm when the same patch was a ``patch``
while Snap ran; the same box turned by 17 degrees was off by -5.5 to +5.8 mm.
checkMesh passes both. What the type is in the other phases changes nothing.

So the face is a ``patch`` whenever snappyHexMesh runs, marked with a patch
group, and it has its own type again as soon as the program ends: in the
case's mesh, and in the parts of it a parallel run works on. No other step
sees the marked patch.
"""
from __future__ import annotations

import gzip
import re
from pathlib import Path

from foammesh.support.foam_word import WORD
from foammesh.support.utils import replace_retrying

#: The type of an external boundary snappyHexMesh is asked to snap and does
#: not. ``symmetryPlane``, ``empty`` and ``wedge`` are refused on this route.
SNAPPED_AS_PATCH = ('symmetry',)
#: The patch group a face carries while it is a ``patch``.
MARK = 'symmetryAfterSnap'

_ENTRY = re.compile(rf'({WORD})(\s*\{{)([^{{}}]*)(\}})')
_TYPE = re.compile(r'(\btype\s+)([^\s;]+)(\s*;)')
_GROUPS = re.compile(
    r'(\binGroups\s+)(?:List<word>\s*)?(?:\d+\s*)?\(([^()]*)\)(\s*;)')


#: DP-8220. What a run by hand has to do itself. As ``symmetry`` in this file
#: the face would be left off its plane, so the file says it instead.
BY_HAND = """\
// The symmetry faces are written as type patch, in the patch group
// %s: snappyHexMesh does not snap a face of type symmetry.
// FoamMesh gives them their type back after each run. When you run
// snappyHexMesh yourself, set "type symmetry;" for them in
// constant/polyMesh/boundary after the last run.
""" % MARK


def said_by_hand(text: str) -> str:
    """*text*, a dictionary file, with :data:`BY_HAND` where it applies."""
    head, brace, body = text.partition('\n}\n')
    return f'{head}{brace}\n{BY_HAND}{body}' if MARK in body else text


def dictionary_as_patch(entry) -> None:
    """Turn every symmetry ``patchInfo`` below *entry* into a marked patch."""
    if not isinstance(entry, dict):
        return
    info = entry.get('patchInfo')
    if isinstance(info, dict) and info.get('type') in SNAPPED_AS_PATCH:
        entry['patchInfo'] = {**info, 'type': 'patch', 'inGroups': [
            *(info.get('inGroups') or ()), MARK]}
    for key, value in entry.items():
        if key != 'patchInfo':
            dictionary_as_patch(value)


def _groups(body: str) -> list[str]:
    found = _GROUPS.search(body)
    return found.group(2).split() if found else []


def _with(body: str, patch_type: str, groups: list[str]) -> str:
    body = _TYPE.sub(rf'\g<1>{patch_type}\g<3>', body, count=1)
    text = f'List<word> {len(groups)}({" ".join(groups)})'
    if _GROUPS.search(body):
        return _GROUPS.sub(
            (lambda found: f'{found.group(1)}{text}{found.group(3)}')
            if groups else '', body, count=1)
    return _TYPE.sub(
        lambda found: f'{found.group(0)}\n        inGroups        {text};',
        body, count=1) if groups else body


def _rewritten(text: str, change) -> str:
    def entry(found):
        name, opening, body, closing = found.groups()
        kind = _TYPE.search(body)
        if name == 'FoamFile' or kind is None:
            return found.group(0)
        return name + opening + change(kind.group(2), body) + closing
    return _ENTRY.sub(entry, text)


def _as_patch(kind: str, body: str) -> str:
    groups = _groups(body)
    # A side of the background box is not one of snappyHexMesh's own faces.
    if kind not in SNAPPED_AS_PATCH or 'background' in groups:
        return body
    return _with(body, 'patch', [
        *(name for name in groups if name != kind), MARK])


def _as_declared(_kind: str, body: str) -> str:
    groups = _groups(body)
    if MARK not in groups:
        return body
    # OpenFOAM puts a constraint patch in the group of its own type.
    return _with(body, 'symmetry', [
        *(name for name in groups if name not in (MARK, 'symmetry')),
        'symmetry'])


def meshes(case_path, decomposed: bool) -> list[Path]:
    """The ``polyMesh`` folders a run of snappyHexMesh works on."""
    case = Path(case_path)
    roots = sorted(case.glob('processor[0-9]*')) if decomposed else [case]
    return [root / 'constant' / 'polyMesh' for root in roots]


def _rewrite(case_path, decomposed: bool, change) -> int:
    count = 0
    for mesh in meshes(case_path, decomposed):
        path = next((mesh / name for name in ('boundary', 'boundary.gz')
                     if (mesh / name).is_file()), None)
        if path is None:
            continue
        packed = path.suffix == '.gz'
        raw = path.read_bytes()
        text = (gzip.decompress(raw) if packed else raw).decode('latin-1')
        written = _rewritten(text, change)
        if written == text:
            continue
        data = written.encode('latin-1')
        temporary = path.with_name(path.name + '.foammesh-type')
        temporary.write_bytes(gzip.compress(data) if packed else data)
        replace_retrying(temporary, path)
        count += 1
    return count


def as_patch(case_path, *, decomposed: bool = False) -> int:
    """Before snappyHexMesh: the symmetry faces of the mesh it starts from
    are marked patches; how many files were written."""
    return _rewrite(case_path, decomposed, _as_patch)


def as_declared(case_path, *, decomposed: bool = False) -> int:
    """After snappyHexMesh: the marked patches have their own type again."""
    return _rewrite(case_path, decomposed, _as_declared)
