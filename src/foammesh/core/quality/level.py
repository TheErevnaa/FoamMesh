"""How good a finished mesh is, in one word a person can act on.

DP-7375. A mesh that passed checkMesh was shown as "blemish" for concave
cells every snappy mesh carries, and 70.1 degrees of non-orthogonality read
the same as 89. DP-7376. The mesher's own limits, which are stricter than a
solver needs, called a mesh "NOT runnable". There were also two sets of words
on screen: pass/blemish/fail and good/marginal/poor.

This module holds the one judgement every surface reads:

========== ================ ==============================================
level      word             meaning
========== ================ ==============================================
good       Good             ready to use
fair       Fair             fine to use; a small part is below the
                            preferred quality
poor       Poor             it runs, but results or convergence may suffer
unusable   Cannot be used   a solver cannot run on it, and why is named
unchecked  Not checked      no finished check
========== ================ ==============================================

:func:`judge` takes the verdict dictionary the strip and the tab already carry
(:mod:`core.quality.verdict`, :func:`core.gmsh.quality.gate_verdict_dict`), so
checkMesh, the SU2 readiness check and the Gmsh element gate are judged by the
same rules. :func:`with_level` writes the answer beside the stored words, which
stay as they are: ``verdict``, ``severity`` and ``runnable`` are read by stored
reports and by connected programs.
"""
from __future__ import annotations

import re
from typing import Any

from foammesh.core.quality.check_stopped import NO_VERDICT
from foammesh.core.quantities import count_text

GOOD = 'good'
FAIR = 'fair'
POOR = 'poor'
UNUSABLE = 'unusable'
UNCHECKED = 'unchecked'

#: Best first. ``unchecked`` is not on the scale.
LEVELS = (GOOD, FAIR, POOR, UNUSABLE)

#: The only words a person is shown for the state of a mesh.
LEVEL_WORDS = {GOOD: 'Good', FAIR: 'Fair', POOR: 'Poor',
               UNUSABLE: 'Cannot be used', UNCHECKED: 'Not checked'}

#: One mark per level, each in the application font (DP-173), so the colour is
#: never the only sign.
LEVEL_MARKS = {GOOD: '✓', FAIR: '●', POOR: '⚠', UNUSABLE: '✗', UNCHECKED: '?'}

#: Level -> the ``foammeshStatus`` role that colours it.
LEVEL_STATUS = {GOOD: 'success', FAIR: 'fair', POOR: 'poor',
                UNUSABLE: 'error', UNCHECKED: ''}

#: More than this share of the faces or cells makes a Fair part a Poor one.
SMALL_SHARE = 0.01

#: A Gmsh element quality below this is a nearly flat element. The same value
#: checkMesh's cell determinant is preferred to keep to.
_NEARLY_FLAT = 0.01

_LEAD = {
    GOOD: 'Good. The mesh is ready to use.',
    FAIR: 'Fair. The mesh is fine to use.',
    POOR: 'Poor. The mesh runs, but results or convergence may suffer.',
    UNUSABLE: 'Cannot be used. A solver cannot run on this mesh.',
}
#: DP-8424. A good mesh of which a part was not looked at.
GOOD_SO_FAR = 'Good, as far as it was checked.'
#: DP-9170. A second-order mesh on the OpenFOAM target: no polyMesh is made.
NO_POLYMESH = 'OpenFOAM cannot use this mesh.'
#: DP-9427. The cells are fine, and a body has none.
PART_WITHOUT_CELLS = 'Fair. Part of the model has no cells.'
NOT_CHECKED = ('Not checked. Run Mesh → Mesh check to see how good this '
               'mesh is.')
#: DP-9493. What stands for a check of a mesh that was changed since.
CHANGED_SINCE = 'The mesh was changed after its check. Run the check again.'
NOT_FINISHED = 'Not checked. The mesh check did not finish; run it again.'

#: DP-781. The one move that lowers each metric, said where the level is read.
_FINER = ('Smaller cells where the surface bends improve it: a smaller base '
          'cell size or a higher surface refinement level on snappyHexMesh, a '
          'smaller target size on Gmsh.')
#: DP-9064. The same advice where the mesher is known.
_FINER_FOR = {
    'gmsh': 'Smaller cells where the surface bends improve it: a smaller '
            'target size.',
    'snappy': 'Smaller cells where the surface bends improve it: a smaller '
              'base cell size or a higher surface refinement level.',
}
_LAYERS_NOTE = 'Boundary layers make thin cells on purpose.'

#: One row per checkMesh metric: the words in the headline, the value it is
#: preferred to keep to, whether checkMesh counts faces or cells, the words
#: that name it in a finding, and what to do about it.
_METRICS = {
    'non-orthogonality': (
        'the largest non-orthogonality is', None, 'face',
        ('non-orthogonal',), _FINER),
    'skewness': ('the largest skewness is', None, 'face', ('skew',), _FINER),
    'aspect ratio': (
        'the largest aspect ratio is', 100.0, 'cell', ('aspect ratio',),
        'Smaller steps in cell size along the wall improve it.'),
    'cell determinant': (
        'the smallest cell determinant is', 0.01, 'cell',
        ('small determinant', 'underdetermined'),
        'Look at the flattened cells in the Mesh quality tab.'),
    'face interpolation weight': (
        'the smallest face interpolation weight is', 0.05, 'face',
        ('interpolation weight',),
        'A slower change of cell size improves it.'),
    'face volume ratio': (
        'the smallest volume ratio between neighbouring cells is', 0.01,
        'face', ('volume ratio',),
        'A slower change of cell size improves it.'),
}

_CONCAVE = 'concave cell'
_OWN_LIMITS = "mesher's own quality limits"
_UNEXPLAINED = 'its log does not explain'
#: DP-7501. OpenFOAM 13 writes some counts without the colon ("number of
#: cells 864", "number of open cells 12").
_COUNT = re.compile(
    r'number of (?:(?:open |negative volume )?(?:faces|cells)|'
    r'non-orthogonality errors):?\s*(\d+)', re.I)
_COUNTED_FACES = re.compile(
    r'^(\d+) internal faces|,\s*(\d+)\s+highly skew faces|'
    r'face (?:tets|pyramids):\s*(\d+)\s+faces', re.I)


def rank(level) -> int:
    """How bad *level* is; ``-1`` for not checked."""
    return LEVELS.index(level) if level in LEVELS else -1


def level_word(level) -> str:
    return LEVEL_WORDS.get(str(level or ''), LEVEL_WORDS[UNCHECKED])


def share_text(count, total, what: str) -> str:
    """``12 of 300,000 faces (0.004%)``; the count alone without a total."""
    if count is None:
        return ''
    if not total:
        return count_text(int(count), what)
    share = 100.0 * count / total
    if share and share < 0.01:
        shown = 'less than 0.01%'
    elif share < 1:
        shown = f'{share:.2g}%'
    else:
        shown = f'{share:.1f}%'.replace('.0%', '%')
    return f'{int(count):,} of {count_text(int(total), what)} ({shown})'


def _point(level, text, action='', *, order=5, share=0.0, short='',
           key='') -> dict:
    return {'level': level, 'text': str(text).strip().rstrip('.'),
            'action': action, 'order': order, 'share': share or 0.0,
            'short': str(short or text).strip().rstrip('.'), 'key': key}


def _count_in(finding) -> int | None:
    text = str(finding or '')
    match = _COUNT.search(text)
    if match:
        return int(match.group(1))
    match = _COUNTED_FACES.search(text)
    if match:
        return int(next(item for item in match.groups() if item))
    return None


def _number(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        found = re.search(r'[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?', str(value or ''))
        return float(found.group(0)) if found else None


def _by_share(count, total) -> str:
    """Fair for a small part of the mesh, Poor for more than 1%."""
    if count and total and count / total > SMALL_SHARE:
        return POOR
    return FAIR


def _metric_point(row: dict, counts: dict, findings: list) -> dict | None:
    """What one checkMesh or SU2 metric says about the level."""
    name = str(row.get('measure') or '')
    grade = str(row.get('grade') or '')
    worst = _number(row.get('achievedMinimum'))
    if name == 'cell volume':
        if worst is not None and worst <= 0:
            return _point(UNUSABLE, f'the smallest cell volume is {worst:.4g}',
                          'Mesh again before running a solver.', order=1,
                          key=name)
        return None
    if name not in _METRICS or grade not in ('marginal', 'poor'):
        return None
    words, preferred, what, needles, action = _METRICS[name]
    count = next((n for n in (_count_in(item) for item in findings
                              if any(word in str(item).lower()
                                     for word in needles))
                  if n is not None), None)
    if count is None and name == 'non-orthogonality':
        count = counts.get('severeNonOrthoFaces')
    total = counts.get('faces' if what == 'face' else 'cells')
    level = POOR if grade == 'poor' else _by_share(count, total)
    if name == 'aspect ratio' and counts.get('layers'):
        # Boundary layers are thin by design, so they never make a mesh Poor.
        level, action = FAIR, _LAYERS_NOTE
    if (name == 'cell determinant' and level == POOR and counts.get('layers')
            and not counts.get('flatOutsideLayers')):
        # DP-9463. So are their first cells flat, 0.0003 for one of 0.1 mm
        # below cells of 6 mm. Other flat cells are counted by the check.
        level, action = FAIR, _LAYERS_NOTE
    if (name == 'cell determinant' and counts.get('directions') == 2
            and worst is not None and abs(worst) < 1e-9
            and _by_share(count, total) == FAIR):
        # DP-7377. In a 2D mesh a corner cell with one inner edge always reads
        # 0 here: checkMesh sums inner faces only. It says nothing of shape.
        return _point(GOOD, 'a few corner cells have a cell determinant of 0, '
                            'which is normal in a 2D mesh', key=name)
    limit = preferred if preferred is not None else _number(
        row.get('requestedMinimum'))
    units = str(row.get('units') or '')
    unit = {'m3': ' m³'}.get(units, f' {units}' if units else '')
    figure = f'{worst:.4g}{unit}' if worst is not None else 'not known'
    at_most = str(row.get('criticalKind') or 'max') == 'max'
    side = 'at most' if at_most else 'at least'
    text = f'{words} {figure}'
    if limit is not None:
        text += f' (preferred: {side} {limit:g})'
    short = f'{name} {figure}'
    if count is not None:
        part = share_text(count, total, what)
        text += f', on {part}'
        short += f', {part}'
    return _point(level, text[0].upper() + text[1:], action, short=short,
                  share=(count or 0) / total if total else 0.0, key=name)


def _gate_point(row: dict) -> dict | None:
    """What one Gmsh element limit says about the level."""
    word = str(row.get('verdict') or '')
    if word not in ('blemish', 'warning', 'fail', 'invalid'):
        return None
    total = int(_number(row.get('total')) or 0)
    below = int(_number(row.get('belowThreshold')) or 0)
    worst = _number(row.get('achievedMinimum'))
    measure = str(row.get('measure') or 'quality')
    limit = _number(row.get('requestedMinimum'))
    if word == 'fail' and not below:
        return _point(UNCHECKED, str(row.get('reason') or
                                     f'{measure} was not measured'), key=measure)
    part = share_text(below, total, 'element')
    if word == 'invalid' and (worst is None or worst <= 0):
        reason = str(row.get('reason') or '')
        found = re.match(r'([\d,]+) elements? ', reason)
        inverted = int(found.group(1).replace(',', '')) if found else below
        bad = (count_text(inverted, 'element') if inverted
               else 'At least one element')
        verb = 'are' if inverted > 1 else 'is'
        where = (' in the boundary layer' if 'in the boundary layer' in reason
                 else '')
        return _point(
            UNUSABLE,
            f'{bad}{where} {verb} inverted or without volume (worst '
            f'{measure} {worst or 0:.4g})',
            'Change the sizing, the layers or the geometry and mesh again.',
            order=1, short=f'{bad} inverted or without volume', key=measure)
    default = row.get('limitSetBy') == 'default'
    text = (f'{part} {"is" if below == 1 else "are"} below the '
            + (f'{measure} limit' if limit is None else
               f'preferred {measure} of {limit:g}' if default else
               f'{measure} limit of {limit:g}')
            + ('' if worst is None else f'; the worst is {worst:.4g}'))
    level = FAIR if word in ('blemish', 'warning') else POOR
    if default and (_by_share(below, total) == POOR
                    or (worst is not None and worst < _NEARLY_FLAT)):
        # DP-7376. FoamMesh's own starting limit was missed by more than a
        # small part of the mesh, or by an element that is nearly flat.
        level = POOR
    return _point(level, text, '' if level == FAIR else
                  'Change the sizing and mesh again.' if default
                  else 'Change the sizing and mesh again, or change the limit '
                  'on the Quality step.',
                  short=f'{part} below '
                        + (f'the {measure} limit' if limit is None else
                           f'{measure} {limit:g}'),
                  share=below / total if total else 0.0, key=measure)


def _finding_point(finding: str, blocking: bool, counts: dict,
                   covered) -> dict | None:
    """What a finding says that no metric row said already."""
    from foammesh.core.mesh.mesh_stage import is_finding as is_unfinished
    from foammesh.core.quality.asked_for import (
        BODY_PREFIX, NARROW_PREFIX, NONE_PREFIX, STRAY_PREFIX,
        is_finding as is_not_asked)
    from foammesh.core.mesh.region_room import TOO_FEW
    from foammesh.core.quality.check_stopped import is_cannot_open
    from foammesh.core.quality.thin_regions import is_finding as is_thin

    text = str(finding or '').strip().rstrip('.')
    lowered = text.lower()
    count = _count_in(text)
    from foammesh.core.quality.retained_regions import FINDING_PREFIX
    if lowered.startswith(FINDING_PREFIX):
        # DP-9363. It said to mesh again and no more; the same settings give
        # the same pieces.
        return _point(
            UNUSABLE, text,
            'On 5. Refinement raise the surface level of the walls, or mesh '
            'around the body in a domain box.', order=1, key='blocking')
    if is_cannot_open(text):
        return _point(UNUSABLE, text, 'Correct what it names, then mesh '
                      'again.', order=0, key='blocking')         # DP-8911
    if is_thin(text) and TOO_FEW in text:
        # DP-8967. The cause of whatever else is wrong with that region.
        said, act = text.split(TOO_FEW, 1)
        return _point(POOR, said + TOO_FEW, act.strip(' .') + '.', order=0,
                      key='thin')
    if is_thin(text):
        return _point(POOR, text, 'Refine that region, or use Accept anyway if '
                      'it does not need resolving.', order=2, key='thin')
    if is_unfinished(text):
        # DP-7807. Whatever its cells are like, steps of it have not run.
        return _point(POOR, text, 'Run to end finishes it.', order=0,
                      key='unfinished')
    if text.startswith(NARROW_PREFIX):
        # DP-8245. The mesh runs; what is wrong is that a fin is not in it.
        return _point(POOR, text, 'Refine it and mesh again, or use Accept '
                      'anyway if the mesh can do without that part.', order=1,
                      key='asked')
    if text.startswith(BODY_PREFIX):
        return _point(POOR, text, 'Refine its surfaces and edges and mesh '
                      'again, or use Accept anyway if the mesh can do without '
                      'its shape.', order=0, key='asked')
    if text.startswith(STRAY_PREFIX):
        # DP-8948. A solver would treat them as that boundary.
        return _point(POOR, text, 'Refine the surfaces where the two regions '
                      'meet and mesh again, or use Accept anyway if those '
                      'faces may stay.', order=1, key='asked')
    if text.startswith(NONE_PREFIX):
        # DP-8954. A body smaller than the cells is no surface to correct.
        return _point(POOR, text, 'Use a smaller base cell size or a volume '
                      'refinement round what it names, or correct the base '
                      'grid and the region points, then mesh again.',
                      order=1, key='asked')
    if is_not_asked(text):
        # DP-7561. Whatever its cells are like, it is not the mesh asked for.
        return _point(POOR, text, 'Correct the surfaces and regions it names, '
                      'then mesh again.', order=1, key='asked')
    if _OWN_LIMITS in lowered:
        part = share_text(count, counts.get('faces'), 'face')
        return _point(
            _by_share(count, counts.get('faces')),
            f"{part} {'is' if count == 1 else 'are'} outside the mesher's own "
            'quality limits, which are stricter than a solver needs',
            order=4, short=f"{part} outside the mesher's own limits",
            share=(count or 0) / (counts.get('faces') or 1), key='own')
    if _UNEXPLAINED in lowered:
        return _point(POOR, text, 'Read the checkMesh log to see which one.',
                      order=3, key='unexplained')
    if _CONCAVE in lowered:
        # DP-869. Every cut-cell mesh has these; plain checkMesh never asks.
        cells = share_text(count, counts.get('cells'), 'cell')
        return _point(GOOD, f'{cells or "Some cells"} '
                      f'{"is" if count == 1 else "are"} concave, which is '
                      'normal where the cell size changes', key='concave')
    for name, (_words, _limit, what, needles, action) in _METRICS.items():
        if any(word in lowered for word in needles):
            if blocking:
                # DP-7501. The row of the same metric says how large the angle
                # is, not that a solver cannot run on the faces past 90.
                break
            if name in covered:
                return None
            total = counts.get('faces' if what == 'face' else 'cells')
            level = _by_share(count, total)
            if counts.get('layers') and (name == 'aspect ratio' or (
                    name == 'cell determinant'
                    and not counts.get('flatOutsideLayers'))):
                level = FAIR
            return _point(level, text, action, key=name)
    if blocking:
        return _point(UNUSABLE, text, 'Mesh again before running a solver.',
                      order=1, key='blocking')
    total = counts.get('faces')
    return _point(_by_share(count, total), text,
                  share=(count or 0) / total if total else 0.0)


def _sentence(level: str, points: list) -> str:
    lead = _LEAD[level]
    if not points:
        return lead
    first = points[0]
    text = first['text']
    said = f'{lead} {text[0].upper()}{text[1:]}.'
    if first['action']:
        said += f' {first["action"]}'
    return said


def judge(verdict: dict | None) -> dict:
    """The level of the mesh *verdict* describes, and what to say about it.

    Returns ``level``, ``levelWord``, ``levelLine`` (the headline: the level,
    the one thing that matters most, what to do), ``levelShort`` (that one
    thing for a one-line strip, or ``''``) and ``levelNotes`` (everything else
    worth reading, none of it in the headline).
    """
    from foammesh.core.gmsh.quality import gate_verdict_dict

    verdict = dict(verdict or {})
    word = str(verdict.get('verdict') or '')
    source = str(verdict.get('source') or '')
    counts = dict(verdict.get('meshCounts') or {})
    metrics = [dict(row) for row in verdict.get('metrics') or ()
               if isinstance(row, dict)]
    blocking = [str(item) for item in verdict.get('blocking') or () if item]
    advisory = [str(item) for item in verdict.get('advisory') or () if item]
    if verdict.get('layerLine') or verdict.get('layersGrown'):
        counts['layers'] = True

    points = []
    if word in ('', 'unrated', 'incomplete'):
        if verdict.get('stopped') not in (None, '', NO_VERDICT):
            # DP-8911. Why, not only that it did not finish.
            why = str(verdict['stopped'])
            return _answer(
                UNCHECKED, f'Not checked. {why}. '
                'Put it right and check the mesh again.', why, [])
        if verdict.get('changedSince'):
            return _answer(UNCHECKED, f'Not checked. {CHANGED_SINCE}', '', [])
        unfinished = source and verdict.get('checkedAt')
        return _answer(UNCHECKED, NOT_FINISHED if unfinished else NOT_CHECKED,
                       '', [])
    for row in metrics:
        point = (_metric_point(row, counts, advisory + blocking) if source
                 else _gate_point(row))
        if point is not None:
            points.append(point)
            row['level'] = point['level']
    covered = {point['key'] for point in points}
    for finding in blocking:
        points.append(_finding_point(finding, True, counts, covered))
    for finding in advisory:
        points.append(_finding_point(finding, False, counts, covered))
    if not source and not metrics:
        # A gate report without its rows: its own word and reason.
        points.append(_gate_point(dict(verdict)))
    if verdict.get('gate'):
        gate = gate_verdict_dict(verdict['gate'])
        rows = [row for row in gate.get('metrics') or ()
                if isinstance(row, dict)] or [gate]
        points += [_gate_point(row) for row in rows]
    if verdict.get('ownLimits') and not any(
            _OWN_LIMITS in item.lower() for item in blocking + advisory):
        # DP-7992. The check asked for looked no different from one without it.
        points.append(_point(
            GOOD, "The mesh was judged against the mesher's own limits as "
            'well, and no face is outside them', key='own'))
    for line in verdict.get('meshWarnings') or ():
        points.append(_point(FAIR, line, order=6))
    if verdict.get('layerLine'):
        from foammesh.core.quality.layer_report import NOT_GROWN_REMEDY

        line = str(verdict['layerLine'])
        missing = 'not grown' in line or 'under half' in line
        points.append(_point(
            POOR if missing else FAIR, line[0].upper() + line[1:],
            verdict.get('layerAdvice') or (
                NOT_GROWN_REMEDY if missing else ''), order=2, short=line,
            key='layers'))
    points = [item for item in points if item is not None]
    for item in points:
        if item['key'] == 'thin' and verdict.get('thinLine'):
            item['short'] = str(verdict['thinLine'])
    unmeasured = [item for item in points if item['level'] == UNCHECKED]
    notes = [item['text'] for item in points if item['level'] == GOOD]
    points = [item for item in points if rank(item['level']) > 0]
    points.sort(key=lambda item: (-rank(item['level']), item['order'],
                                  -item['share']))
    level = points[0]['level'] if points else GOOD
    if level == GOOD and unmeasured:
        text = unmeasured[0]['text']
        return _answer(UNCHECKED, f'Not checked. {text[0].upper()}{text[1:]}.',
                       unmeasured[0]['short'], notes)

    waived = _waived_level(verdict)
    if rank(waived) > rank(level):
        # The mesh was kept over a limit another check judged; that check's
        # answer still stands (R119).
        level = waived
        points.insert(0, _point(
            waived, 'it was kept although it missed a quality limit'))
    if level == GOOD and word in ('fail', 'invalid'):
        # A failed report that says nothing else about why.
        level = POOR if word == 'fail' else UNUSABLE
        reason = str(verdict.get('reason') or '')
        if reason:
            points = [_point(level, reason)]
    if level == GOOD and verdict.get('notInMesh'):
        level = FAIR                    # DP-8968. A named boundary is missing.
    line = _sentence(level, points)
    if verdict.get('withoutCells') and line.startswith(_LEAD[FAIR]):
        line = PART_WITHOUT_CELLS + line[len(_LEAD[FAIR]):]     # DP-9427
    if verdict.get('noPolyMesh') and level in (FAIR, POOR):
        # DP-9170. Never "fine to use" or "the mesh runs" above no polyMesh.
        line = f'{LEVEL_WORDS[level]}. {NO_POLYMESH}' + line[len(_LEAD[level]):]
    if verdict.get('notChecked') and line == _LEAD[GOOD]:
        line = GOOD_SO_FAR                                      # DP-8424
    short = points[0]['short'] if points else ''
    if source and metrics and not verdict.get('stopped') and not any(
            row.get('achievedMinimum') is not None for row in metrics):
        # DP-761. A mesh nobody measured must not read as one that measured
        # well: the native SU2 check reads no cell shapes.
        line += ' The shape of its cells was not measured.'
        short = short or 'the shape of its cells was not measured'
    if verdict.get('leftOut'):
        line += ' ' + str(verdict['leftOut'])                   # DP-7974
    if verdict.get('notInMesh'):
        line += ' ' + str(verdict['notInMesh'])                 # DP-8181
    if verdict.get('notChecked'):
        line += ' ' + str(verdict['notChecked'])                # DP-8424
    if verdict.get('waived'):
        line += ' ' + accepted_text(verdict)
    notes = [item['text'] for item in points[1:]] + notes
    if verdict.get('checkLine'):
        notes.append(str(verdict['checkLine']))
    return _answer(level, line, short, notes)


def _answer(level, line, short, notes) -> dict:
    return {'level': level, 'levelWord': level_word(level), 'levelLine': line,
            'levelShort': short, 'levelNotes': list(notes)}


def _waived_level(verdict: dict) -> str:
    if not verdict.get('waived'):
        return ''
    word = str(verdict.get('waived_verdict') or '')
    return FAIR if word in ('blemish', 'warning') else POOR


def accepted_text(verdict: dict) -> str:
    """``Accepted by ana: the bracket is not in the flow.``"""
    who = str(verdict.get('waiver_actor') or 'an engineer')
    why = ' '.join(str(verdict.get('waiver_reason') or '').split()).rstrip('.')
    return f'Accepted by {who}: {why}.' if why else f'Accepted by {who}.'


def metric_level(row: dict, verdict: dict | None = None) -> str:
    """The level of one row of the metrics table.

    A row :func:`with_level` has judged carries its answer; an older row is
    judged from its own words.
    """
    row = dict(row or {})
    if row.get('level'):
        return str(row['level'])
    source = str((verdict or {}).get('source') or '')
    point = (_metric_point(row, dict((verdict or {}).get('meshCounts') or {}),
                           list((verdict or {}).get('advisory') or ()))
             if source else _gate_point(row))
    if point is not None:
        return point['level']
    word = str(row.get('verdict') or '')
    if word in ('', 'unrated'):
        return UNCHECKED
    if not row.get('grade') and word != 'pass':
        # Nothing here says how far off it is, so the row's own word decides.
        return FAIR if word in ('blemish', 'warning') else POOR
    return GOOD


def finding_level(finding: str, verdict: dict | None = None, *,
                  blocking: bool = False) -> str:
    """The level one checkMesh finding earns on its own."""
    verdict = dict(verdict or {})
    counts = dict(verdict.get('meshCounts') or {})
    if verdict.get('layerLine') or verdict.get('layersGrown'):
        counts['layers'] = True
    lowered = str(finding or '').lower()
    for row in verdict.get('metrics') or ():
        needles = _METRICS.get(str(row.get('measure') or ''), ((),) * 5)[3]
        if any(word in lowered for word in needles):
            # The metric's own row has judged this one.
            return metric_level(row, verdict)
    point = _finding_point(finding, blocking, counts, ())
    return point['level'] if point else GOOD


def needs_attention(verdict: dict | None) -> bool:
    """Whether the outline marks the Quality step with a warning.

    A Good or a Fair mesh is fine to use, so its step reads done.
    """
    return level_of(verdict) not in (GOOD, FAIR)


def with_level(verdict: dict) -> dict:
    """*verdict* with its level written beside the stored words.

    ``reason`` becomes the headline, so every surface that shows the reason
    shows the same sentence.
    """
    if not verdict:
        return verdict
    out = dict(verdict)
    out['metrics'] = [
        dict(row, level=metric_level({key: value for key, value in row.items()
                                      if key != 'level'}, out))
        if isinstance(row, dict) else row for row in out.get('metrics') or ()]
    if not out.get('source') and 'gateReason' not in out:
        # The gate's own sentence, with its allowance, stays readable.
        out['gateReason'] = str(out.get('reason') or '')
    out.update(judge(dict(out, reason=out.get('gateReason')
                          or out.get('reason'))))
    out['reason'] = out['levelLine']
    return out


def for_mesher(line: str, engine_id: str) -> str:
    """*line* advising only the settings of the mesher *engine_id*."""
    words = _FINER_FOR.get(str(engine_id or '').split('.')[0].split('_')[0]
                           .replace('snappyhexmesh', 'snappy'))
    return str(line or '').replace(_FINER, words) if words else str(line or '')


def level_of(verdict: dict | None) -> str:
    """The level *verdict* carries, or the one an older record earns."""
    known = str((verdict or {}).get('level') or '')
    return known if known in LEVEL_WORDS else judge(verdict)['level']


def level_of_result(result: dict | None) -> dict:
    """``level`` and ``levelLine`` of a stored ``CheckMeshResult.to_dict()``."""
    result = dict(result or {})
    if result.get('level'):
        return {'level': str(result['level']),
                'levelLine': str(result.get('level_line') or '')}
    from foammesh.core.quality.checkmesh_service import QualityReport

    if not result:
        return {'level': UNCHECKED, 'levelLine': NOT_CHECKED}
    said = judge_result(QualityReport.from_dict({'result': result}).result)
    return {'level': said['level'], 'levelLine': said['levelLine']}


def judge_result(result: Any) -> dict:
    """:func:`judge` for a bare ``CheckMeshResult``."""
    from foammesh.core.quality.verdict import facts_of_result

    return judge(facts_of_result(result))


__all__ = ['FAIR', 'GOOD', 'LEVELS', 'LEVEL_MARKS', 'LEVEL_STATUS',
           'LEVEL_WORDS', 'POOR', 'UNCHECKED',
           'UNUSABLE', 'accepted_text', 'finding_level', 'judge',
           'judge_result', 'level_of',
           'level_of_result', 'level_word', 'metric_level',
           'needs_attention', 'rank', 'share_text', 'with_level']
