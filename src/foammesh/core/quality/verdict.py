"""Translate a stored ``checkMesh`` report into the GUI's verdict shape.

Two quality paths exist and they measure different things. Gmsh's gate
(:mod:`core.gmsh.quality`) judges *elements* against requested limits and can
name the offenders; ``checkMesh`` judges a *finished polyMesh* and reports
per-metric extrema plus the cell sets it wrote. WP3's strip and Mesh quality
tab were wired to the first only, so a mesh that was opened rather than
generated -- the entire external-mesh path -- had no verdict at all, and the
strip read "No mesh yet." over a mesh that was on screen.

This is the adapter. It lives in core rather than the view because the mapping
is a judgement, not a rendering: which severity becomes which word, and what
happens when checkMesh passes a mesh whose indicators are poor.

Four rules govern it:

* **The report's own severity decides runnability, indicators only worsen it.**
  ``checkMesh`` passing means the solver will start, which is not the same as
  the mesh being good. A mesh that passes with a ``poor`` indicator reads
  ``blemish``, never ``pass`` -- taking the better of the two is how a bad mesh
  comes to look fine, which WP8 already forbids for the report document.
* **An unread or incomplete check is ``unrated``, never ``pass``.** Absence of
  a finding is not a finding of absence.
* **The level is what a person reads** (DP-7375). The words above stay for
  stored reports and connected programs; :mod:`core.quality.level` judges the
  same dictionary into Good, Fair, Poor, Cannot be used or Not checked.
* **Nothing here is overridable.** "Accept anyway" re-publishes a *generated*
  mesh with a recorded waiver; there is no run behind an opened mesh to accept,
  so the button stays disabled with that stated rather than offering an
  override that would bind to nothing.
"""
from __future__ import annotations

import re
from typing import Any

from foammesh.core.quality.level import with_level
from foammesh.core.quantities import NAMES_SHOWN, count_text, names_text

#: ``checkMesh`` severity -> the strip's vocabulary. ``incomplete`` means the
#: log was truncated or the run did not finish; it is not a pass.
SEVERITY_VERDICT = {
    'pass': 'pass',
    'warning': 'blemish',
    'fail': 'fail',
    'incomplete': 'unrated',
}

#: An indicator grade can only *worsen* the severity's verdict. ``poor`` maps
#: to ``blemish`` rather than ``fail`` deliberately: a mesh with a 300:1 aspect
#: ratio is bad, and it still runs. What makes a mesh unrunnable is a blocking
#: finding, and that already sets the severity to ``fail``.
GRADE_VERDICT = {'good': 'pass', 'marginal': 'blemish', 'poor': 'blemish',
                 'unknown': 'unrated'}

#: Worst-first, matching :data:`core.gmsh.quality.VERDICT_SEVERITY` for the
#: values they share. ``unrated`` sorts below ``pass``: "we did not measure" is
#: weaker evidence than "we measured and it was fine", so it must not win a
#: max() against a real result, but it must beat nothing at all.
_RANK = {'unrated': -1, 'pass': 0, 'blemish': 1, 'fail': 2, 'invalid': 3}


def _worst(*verdicts: str) -> str:
    known = [item for item in verdicts if item in _RANK]
    if not known:
        return 'unrated'
    return max(known, key=lambda item: _RANK[item])


#: DP-761. The names a verdict is shown under. The Gmsh element gate's
#: verdict (``core.gmsh.quality.QualityVerdict.to_dict``) carries no
#: ``source``; checkMesh's and the SU2 readiness check's do. One label,
#: ``Quality limits:``, used to stand for all three, so a Gmsh gate pass read
#: as a checkMesh pass over a table of unmeasured checkMesh metrics.
GMSH_GATE_SOURCE = 'Gmsh quality gate'
CHECKMESH_SOURCE = 'checkMesh'
SU2_READINESS_SOURCE = 'SU2 readiness check'


def verdict_source(verdict) -> str:
    """Who produced *verdict*, in the words the strip and the tab use."""
    return str((verdict or {}).get('source') or GMSH_GATE_SOURCE)


def verdict_tier(verdict) -> str:
    """Which max-non-orthogonality tier judged *verdict*, '' if none did.

    Plan 40 UXD9 (N7). checkMesh and the SU2 readiness check judge at the
    ``report`` tier (70). The Gmsh element gate has no non-orthogonality
    limit at all. Reading this changes no verdict.
    """
    from .policy import TIER_REPORT

    if verdict_source(verdict) in (CHECKMESH_SOURCE, SU2_READINESS_SOURCE):
        return TIER_REPORT
    return ''


def verdict_tier_line(verdict) -> str:
    """The sentence that says which tier a verdict used, '' when none did."""
    from .policy import (
        TIER_NAMES, TIER_RELAXED, TIER_REPORT, TIER_STRICT, tier_default_value)

    tier = verdict_tier(verdict)
    if not tier or str((verdict or {}).get('verdict') or '') in ('', 'unrated'):
        return ''
    # DP-8432. The limit of this check, which its metric row states; the
    # default was named whatever the case holds.
    from .level import _number
    limit = next((number for row in verdict.get('metrics') or ()
                  if row.get('tier') == TIER_REPORT
                  and (number := _number(row.get('requestedMinimum')))
                  is not None), tier_default_value(TIER_REPORT))
    if verdict.get('ownLimits'):
        return (
            f'Judged at the {TIER_NAMES[TIER_REPORT]} tier (non-orthogonality '
            f'above {limit:g} deg). Judged against the mesher\'s own limits as '
            f'well, as the Quality step asks: the {TIER_NAMES[TIER_STRICT].lower()}, '
            'set on Refinement.')
    return (
        f'Judged at the {TIER_NAMES[TIER_REPORT]} tier (non-orthogonality '
        f'above {limit:g} deg). The {TIER_NAMES[TIER_STRICT].lower()} and the '
        f'{TIER_NAMES[TIER_RELAXED].lower()} are the limits of the mesher, set on '
        'Refinement and Layers; they decide nothing here.')


def _report_source(report: Any) -> str:
    command = tuple(getattr(report, 'command', ()) or ())
    return SU2_READINESS_SOURCE if command[:1] == ('su2-readiness',)         else CHECKMESH_SOURCE


def verdict_from_report(report: Any, *, offending=()) -> dict:
    """Map a :class:`~core.quality.checkmesh_service.QualityReport` to a verdict.

    ``report`` may be ``None`` -- an unchecked mesh -- in which case the
    verdict is ``unrated`` and says which command would produce one, rather
    than leaving the surface blank for the user to interpret.

    Plan 41 GN14 (F5d). ``offending`` is the Gmsh gate's own element rows for
    the same mesh. checkMesh names cell sets, not elements, so a refresh used
    to replace the gate's rows with ``[]``; passing them keeps them.
    """
    if report is None:
        return with_level({
            'verdict': 'unrated',
            'source': 'checkMesh',
            'metrics': [],
            'offending': [],
            'overridable': False,
            'stale': False,
        })

    result = report.result
    indicators = result.quality_indicators()
    severity = SEVERITY_VERDICT.get(str(result.severity or ''), 'unrated')
    grades = _worst(*(GRADE_VERDICT.get(str(item.get('grade')), 'unrated')
                      for item in indicators))
    if severity == 'unrated':
        # An incomplete or unparsed log. Whatever numbers were recovered came
        # from a run that did not finish, so grading them would let a truncated
        # check report a pass on the strength of the checks it got through --
        # which is the failure mode this whole adapter exists to avoid.
        verdict = 'unrated'
    else:
        # `unrated` indicators must not drag a real severity down to unrated,
        # so the two are combined by rank rather than by "whichever is worse".
        verdict = severity if grades == 'unrated' else _worst(severity, grades)

    names = failed_check_names(result)
    failed_checks = result.failed_checks
    if failed_checks is None and names:
        failed_checks = len(names)

    worst = result.worst_indicator
    measure = str(worst['name']) if worst else ''
    # No indicator is bad enough to name, yet checkMesh still had something to
    # say -- the elbow case is exactly this: every metric grades `good` and the
    # run is still a warning. Naming a metric here would point the user at a
    # number that is fine, so the mesh-wide grade stands in and the strip is
    # never reduced to a single bare word.
    # DP-137. `quality: good` here put the word "quality" on the grade scale
    # while the label in front of this very line -- `Quality limits:` -- put
    # it on the verdict scale. The grade is named for what it grades.
    detail = (_detail(worst) if worst
              else f'mesh grades {result.quality_grade}')

    out = {
        'verdict': verdict,
        'measure': measure,
        'detail': detail,
        **_facts(result),
        # checkMesh names cell *sets*, not element ids: it writes
        # `constant/polyMesh/sets/…` for the cells that failed. The tab's
        # element table is for the Gmsh gate; the sets are carried separately
        # so the viewport can still be pointed at them.
        'offending': [dict(item) for item in offending or ()],
        'sets': [dict(item) for item in report.sets],
        'overridable': False,
        'source': _report_source(report),
        'checkedAt': str(report.checked_at or ''),
        'stale': bool(report.stale),
        # DP-542. checkMesh's own tally, carried as its own fact. Its absence
        # let a formally failed check read as `blemish · mesh grades
        # marginal` on the strip and as nothing at all on Export.
        'failedChecks': failed_checks,
        'failedCheckNames': names,
        'failedCheckLine': failed_check_line(
            failed_checks, names, only_extra_checks_failed(result)),
    }
    from .check_artifacts import command_words
    if '-meshQuality' in command_words(getattr(report, 'command', ())):
        # DP-7992, DP-8094. The mesher's own limits judged this mesh too.
        out['ownLimits'] = True
    if out['source'] == SU2_READINESS_SOURCE and result.verdict:
        # DP-761. What this check read and what it could not measure.
        out['checkLine'] = str(result.verdict)
    # Plan 37 F-2. A snappy mesh in more pieces than its seeds ask for is
    # carried as its own fact, with the sentence the QA page and the summary
    # say; only when it is split, so an ordinary verdict is unchanged.
    retained = getattr(result, 'retained', None)
    if isinstance(retained, dict) and retained.get('split'):
        out['retainedRegions'] = dict(retained)
    # DP-2635. A region meshed too thin fails, and is the one blocking
    # finding a user may knowingly accept: the mesh runs, it only does not
    # resolve that region. So a failure whose every blocking finding is a
    # thin region offers Accept anyway; any other blocking finding does not.
    from .asked_for import may_be_accepted

    thin = getattr(result, 'thin_regions', None)
    if isinstance(thin, dict) and thin.get('findings'):
        from .thin_regions import is_finding, line as thin_line

        out['thinRegions'] = dict(thin)
        out['thinLine'] = thin_line(thin)
        blocking = list(result.blocking_findings)
        out['overridable'] = bool(
            verdict == 'fail' and blocking
            and all(is_finding(item) or may_be_accepted(item)
                    for item in blocking))
    # DP-7561. The regions or boundaries are not the ones asked for. A mesh
    # that only lacks a boundary runs, so it may be accepted too.
    asked = getattr(result, 'asked_for', None)
    if isinstance(asked, dict) and asked.get('findings'):
        out['askedFor'] = dict(asked)
        from .thin_regions import is_finding as is_thin

        out['overridable'] = out['overridable'] or bool(
            verdict == 'fail' and all(
                is_thin(item) or may_be_accepted(item)
                for item in result.blocking_findings))
    # DP-7807. Steps have not run on it. The mesh runs, so it may be kept.
    unfinished = getattr(result, 'unfinished', None)
    if isinstance(unfinished, dict) and unfinished.get('steps'):
        from foammesh.core.mesh.mesh_stage import is_finding as is_unfinished
        from .thin_regions import is_finding as is_thin

        out['unfinished'] = dict(unfinished)
        out['overridable'] = bool(verdict == 'fail' and all(
            is_unfinished(item) or is_thin(item) or may_be_accepted(item)
            for item in result.blocking_findings))
    return with_level(out)


def verdict_of_changed_mesh() -> dict:
    """DP-9493. The verdict to write down for a mesh that was changed after
    its check: that check says nothing of it."""
    from foammesh.core.quality.level import CHANGED_SINCE

    return with_level({**verdict_from_report(None), 'verdict': 'incomplete',
                       'changedSince': CHANGED_SINCE})


def not_acceptable(findings) -> list[str]:
    """DP-9024. Those of the blocking *findings* no one may accept: why Accept
    anyway is not offered."""
    from foammesh.core.mesh.mesh_stage import is_finding as is_unfinished

    from .asked_for import may_be_accepted
    from .thin_regions import is_finding as is_thin
    return [str(item) for item in findings or () if not (
        is_thin(item) or is_unfinished(item) or may_be_accepted(item))]


def _facts(result: Any) -> dict:
    """The parts of a result the level is judged from (DP-7375)."""
    layers = getattr(result, 'layers', None) or {}
    facts = {
        'metrics': [_metric(item) for item in result.quality_indicators()],
        'blocking': list(result.blocking_findings),
        'advisory': list(result.advisory_findings),
        'meshCounts': {
            'faces': getattr(result, 'faces', None),
            'cells': getattr(result, 'cells', None),
            'severeNonOrthoFaces': getattr(
                result, 'severe_non_ortho_faces', None),
            'directions': getattr(result, 'geometric_directions', None)},
        'meshWarnings': list(getattr(result, 'check_warnings', None) or ()),
    }
    if getattr(result, 'stopped', ''):
        facts['stopped'] = str(result.stopped)                  # DP-8911
    if getattr(result, 'left_out', ''):
        facts['leftOut'] = str(result.left_out)
    if not getattr(result, 'incomplete', False):
        from .asked_for import sentences

        # DP-8181. A mention: the mesh runs, and is not Good (DP-8968).
        asked = getattr(result, 'asked_for', None)
        absent = sentences(asked)
        if absent:
            facts['notInMesh'] = ' '.join(absent)
        if (asked or {}).get('without_cells'):
            facts['withoutCells'] = True                        # DP-9427
        from .checkmesh_parser import not_checked

        if missed := not_checked(result):                       # DP-8424
            facts['notChecked'] = missed
    if layers.get('grown'):
        facts['layersGrown'] = True
        if layers.get('flatOutside') is not None:               # DP-9463
            facts['meshCounts']['flatOutsideLayers'] = \
                layers['flatOutside']
    if layers.get('line'):
        facts['layerLine'] = str(layers['line'])
        if layers.get('advice'):
            facts['layerAdvice'] = str(layers['advice'])
    return facts


def facts_of_result(result: Any) -> dict:
    """What :func:`core.quality.level.judge` reads of a bare result."""
    severity = str(getattr(result, 'severity', '') or '')
    unfinished = getattr(result, 'incomplete', False)
    return {
        'verdict': ('unrated' if unfinished
                    else SEVERITY_VERDICT.get(severity, 'pass')),
        'source': CHECKMESH_SOURCE, 'checkedAt': 'now', **_facts(result)}


def merge_offending(verdict: dict, gate: dict | None) -> dict:
    """*verdict* with the Gmsh gate's offending elements carried through.

    Plan 41 GN14 (F5d). A verdict that already names elements is left alone.
    """
    gate_rows = [dict(item) for item in (gate or {}).get('offending') or ()]
    if not gate_rows or (verdict or {}).get('offending'):
        return verdict
    return dict(verdict, offending=gate_rows)


def layers_fact(coverage) -> dict | None:
    """``{'grown', 'line'}`` from a layer record, or ``None`` without one.

    DP-7375. Filed with the check, so every reader of the stored report
    judges the same mesh the same way.
    """
    rows = [row for row in (coverage or {}).get('patches') or ()
            if isinstance(row, dict)]
    if not rows:
        return None
    from foammesh.core.quality.layer_report import (
        MERGED_REMEDY, merged_line, not_grown_advice)

    line, advice = layer_shortfall_line(coverage), not_grown_advice(coverage)
    if merged := merged_line(coverage):                         # DP-8160
        line = f'{line}; {merged}' if line else merged
        advice = f'{advice} {MERGED_REMEDY}'.strip()
    return {'grown': any(_positive(row.get('layers')) for row in rows),
            'line': line, 'advice': advice}


def _positive(value) -> bool:
    try:
        return float(value or 0) > 0
    except (TypeError, ValueError):
        return False


def verdict_with_gate(report: Any, gate: dict | None) -> dict:
    """What a refresh publishes, given the target check and the Gmsh gate.

    Plan 41 GN14 (F5d). ``report`` is the target check's stored report
    (checkMesh or SU2 readiness), ``gate`` the Gmsh element gate's stored
    report (``foammesh/quality/mesh-quality.json``). With only a gate, the gate
    is the verdict; with both, the target check's verdict stands and carries
    the gate's offending elements, so a refresh no longer drops them.
    """
    from foammesh.core.gmsh.quality import gate_verdict_dict

    gate_rows = (gate or {}).get('offending') or ()
    if report is None and gate:
        return with_level(gate_verdict_dict(gate))
    # DP-8374. The check itself says what is not as asked for.
    gate = {key: value for key, value in (gate or {}).items()
            if key != 'asked_for'}
    verdict = verdict_from_report(report, offending=gate_rows)
    if gate.get('askedSizes'):
        verdict = dict(verdict, askedSizes=gate['askedSizes'])
    judged = gate_verdict_dict(gate)
    if (verdict.get('source') == SU2_READINESS_SOURCE
            and judged.get('verdict') in ('pass', 'blemish')):
        # DP-9036. The readiness check measures no cell shape on a mesh.su2:
        # what the Gmsh gate measured of this mesh stays listed beside it.
        verdict = dict(verdict, metrics=[
            *(judged.get('metrics') or ()), *(verdict.get('metrics') or ())])
    if judged.get('verdict') == 'blemish':
        # DP-7375. Elements below a limit, within the allowance: one mesh gets
        # one word, whichever check is read. A refused candidate's gate report
        # may describe another mesh, so only this one is carried.
        verdict = with_level(dict(verdict, gate=gate_verdict_dict(gate)))
    return verdict


def case_verdict(report: Any, gate: dict | None = None, waivers=(),
                 coverage=None) -> dict:
    """The one verdict of a case's mesh, from everything filed about it.

    DP-7375, DP-137. The strip, the Export page, the mesh report and Mesh info
    each put these four together in their own way, so one mesh could read Good
    on one and Fair on another.
    """
    return apply_layer_coverage(
        apply_waivers(verdict_with_gate(report, gate), waivers), coverage)


def verdict_of_payload(payload, coverage=None) -> dict:
    """:func:`case_verdict` of what ``quality.report`` answers."""
    from .checkmesh_service import QualityReport

    data = (payload or {}).get('report')
    report = QualityReport.from_dict(data) if data else None
    return case_verdict(report, (payload or {}).get('gate') or None,
                        (payload or {}).get('waivers') or (), coverage)


def stored_case_verdict(case_path) -> dict:
    """:func:`case_verdict` read from the files of a case."""
    import json
    from pathlib import Path

    from foammesh.core.gmsh.quality import REPORT_PATH

    from .checkmesh_service import MeshCheckService
    from .of_this_mesh import acceptances, gate_of_mesh

    def document(relative) -> dict:
        try:
            found = json.loads(
                (Path(case_path) / relative).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        return found if isinstance(found, dict) else {}

    report = MeshCheckService.load_report(case_path)
    gate = document(REPORT_PATH)
    return case_verdict(
        report, gate_of_mesh(case_path, gate),
        acceptances(case_path, gate, report),               # DP-9496
        document('foammesh/quality/layer-coverage.json'))


def layer_shortfall_line(coverage) -> str:
    """``boundary layers not grown on elbow (3 requested)``, or ``''``.

    DP-664, MEASURED on mesh campaign 0925 S8: three layers were asked for
    on ``elbow``, snappy rolled every one of them back, and the layer record
    said so -- ``no prism layers were added across 1197 faces`` -- while the
    Export page read ``Mesh is runnable. Every metric grades good.`` checkMesh
    grades the cells that exist; a layer stage that grew nothing leaves no
    bad cell for it to find. So the shortfall is read from the layer record
    and said beside the grade.

    *coverage* is the ``mesh.layer_coverage`` payload. A patch that was not
    grown (below the coverage floor, or none at all) is a shortfall; a
    partial one is named as partial; a frozen one was a decision and a
    complete one is fine, so neither is mentioned.

    DP-8246. MEASURED on a duct with a porous slab, one layer group over both:
    the duct had its 2 layers everywhere, the mesh was good, and it was called
    Poor because the slab has none. No layers can grow on faces inside the
    mesh, so that is said apart and is no worse than Fair.
    """
    from foammesh.core.quality.layer_report import NOT_POSSIBLE, coverage_rows

    missing, short, partial, never = [], [], [], []
    for row in coverage_rows(coverage):
        try:
            requested = float(row.get('requested') or 0)
        except (TypeError, ValueError):
            requested = 0.0
        if requested <= 0:
            continue
        if row['verdict'] == 'not grown':
            # DP-9438. Some layers are there: say how many, not none.
            (short if _some_grown(row) else missing).append(row)
        elif row['verdict'] == NOT_POSSIBLE:
            never.append(row)
        elif row['verdict'] == 'partial':
            partial.append(row)
    parts = []
    if missing:
        parts.append('boundary layers not grown on ' + (_many(missing) or ', '.join(
            f"{row['patch']} ({row['requested_text']} requested)"
            for row in missing)))
    if short:
        parts.append('under half the boundary layers grown on ' + ', '.join(
            f"{row['patch']} ({row['achieved_text']} of "
            f"{row['requested_text']})" for row in short))
    if len(partial) > NAMES_SHOWN + 1:
        # DP-9318. One sentence for them all, not one a face.
        parts.append(
            'boundary layers partial on '
            f"{names_text([row['patch'] for row in partial])} "
            f'({_range_of(partial)})')
    elif partial:
        parts.append('boundary layers partial on ' + ', '.join(
            f"{row['patch']} ({row['achieved_text']} of "
            f"{row['requested_text']}"
            + (f', {thickness_share(row)}' if row['thinned'] else '') + ')'
            for row in partial))
    if never:
        parts.append('no boundary layers can grow on ' + (_many(never) or ', '.join(
            f"{row['patch']} ({row['requested_text']} requested)"
            for row in never)))
    return '; '.join(parts)


#: The most boundaries the layer line names one by one.
_NAMED_AT_MOST = 6


def _many(rows: list) -> str:
    """DP-9432. A count and the range for a long list; '' for a short one.

    MEASURED: 132 faces made a 6,600-character verdict that pushed the Export
    fields out of sight. The Quality page's layer table lists each.
    """
    if len(rows) <= _NAMED_AT_MOST:
        return ''
    text = f'{len(rows)} boundaries'
    shares = []
    for row in rows:
        found = re.match(r'[0-9.]+', str(row.get('coverage_text') or ''))
        if found and row.get('thinned'):
            shares.append(float(found.group()))
    if shares:
        low, high = f'{min(shares):.3g}', f'{max(shares):.3g}'
        span = low if low == high else f'{low} to {high}'
        text += f' ({span}% of requested thickness)'
    return text


def _some_grown(row) -> bool:
    try:
        achieved = float(row.get('achieved') or 0)
    except (TypeError, ValueError):
        return False
    return achieved > 0 and row.get('thickness_text') != f'0 {row["thickness_unit"]}'


def thickness_share(row) -> str:
    """``49.3% of requested thickness``: one decimal (DP-9318)."""
    share, _, rest = row['coverage_text'].partition(' ')
    try:
        return f'{round(float(share.rstrip("%")), 1):g}% {rest}'
    except ValueError:
        return row['coverage_text']


def _range_of(rows) -> str:
    """``12 to 49% of requested thickness``, else the layers grown."""
    from foammesh.core.quality.layer_report import COVERAGE_UNIT

    shares, layers = [], []
    for row in rows:
        for text, into in ((row['coverage_text'], shares),
                           (row['achieved_text'], layers)):
            try:
                into.append(float(text.split()[0].rstrip(COVERAGE_UNIT)))
            except (IndexError, ValueError):
                pass
    values, unit = ((shares, '% of requested thickness') if shares
                    else (layers, ' layers'))
    if not values:
        return f'{len(rows)} surfaces'
    low, high = round(min(values)), round(max(values))
    return f'{low}{unit}' if low == high else f'{low} to {high}{unit}'


def apply_layer_coverage(verdict: dict, coverage) -> dict:
    """Carry a layer shortfall into the verdict the strip and Export show.

    DP-664. A patch whose requested layers were not grown worsens a ``pass``
    to ``blemish`` and the level to Poor -- the mesh still runs, it is not
    the mesh that was asked for -- and the line is in the headline and carried
    as ``layerLine`` for the strip and the Export page. A partial patch is at
    most Fair (DP-7375). An unrated verdict stays unrated: there
    is no measured mesh for the shortfall to qualify.
    """
    fact = layers_fact(coverage)
    if not verdict or not fact:
        return verdict
    line = fact['line']
    result = dict(verdict)
    result['layersGrown'] = fact['grown']
    if line:
        result['layerLine'] = line
        result['layerAdvice'] = fact['advice']
        if ('not grown' in line or 'under half' in line) \
                and result.get('verdict') == 'pass':
            result['verdict'] = 'blemish'
    return with_level(result)


def failed_check_names(result: Any) -> list[str]:
    """Short names of the checks checkMesh itself counted as failed.

    DP-542, MEASURED on S5 (venturi) and S6 (two cubes), 24 Sep 2026: both
    logs end ``Failed 1 mesh checks.`` over ``***Concave cells (using face
    planes) found, number of cells: 1151`` (536 on S6). The strip read
    ``Quality limits: blemish · mesh grades marginal`` and the Export page
    said nothing, so a formally failed check reached the handoff reading like
    a clean pass. The finding classifies advisory -- the mesh does run -- and
    that stays; what was lost is that checkMesh *counted* it.

    ``Concave cells (using face planes) found, …`` names ``concave cells``:
    the text before the first parenthesis, ``found``, ``detected`` or
    punctuation. The size findings DP-450 adds are the app's judgement, not a
    checkMesh check, and are left out of the names.
    """
    from foammesh.core.quality.checkmesh_parser import empty_mesh_finding

    ours = empty_mesh_finding(result)
    names = []
    for detail in getattr(result, 'failed_check_details', None) or ():
        if not detail or detail == ours:
            continue
        text = re.sub(r'^[*\s]+', '', str(detail))
        head = re.split(r'\s*\(|\s+(?:found|detected)\b|[:,=]', text, 1)[0]
        name = head.strip().rstrip('.').lower()
        if name and name not in names:
            names.append(name)
    return names


def only_extra_checks_failed(result: Any) -> bool:
    """Whether every check checkMesh counted as failed is an extra check.

    DP-6678. The Quality step runs ``checkMesh -allTopology -allGeometry``;
    a mesh that fails only what those options add (concave cells and the
    like) is one plain ``checkMesh`` calls ``Mesh OK``.
    """
    from foammesh.core.quality.checkmesh_parser import (
        empty_mesh_finding, plain_checks)

    try:
        ours = empty_mesh_finding(result)
    except AttributeError:
        ours = None
    if ours:
        return False
    plain = plain_checks(getattr(result, 'failed_checks', None),
                         getattr(result, 'mesh_ok', None),
                         getattr(result, 'failed_check_details', None))
    return bool(plain['extra']) and plain['mesh_ok'] is True


def failed_check_line(count, names=(), extra: bool = False) -> str:
    """``1 checkMesh check failed: concave cells``, or ``''`` for none.

    One spelling for the strip, the Mesh quality tab and the Export page, so
    the same tally is never said two ways.

    DP-6678. With *extra* (:func:`only_extra_checks_failed`) the line says
    which kind of check it was: ``1 extra checkMesh check failed (the plain
    checks pass): concave cells``. Read bare, "1 checkMesh check failed"
    said the mesh had failed checkMesh, and plain checkMesh calls it OK.
    """
    if not count:
        return ''
    line = (f'{count_text(count, "extra checkMesh check")} failed '
            '(the plain checks pass)' if extra
            else f'{count_text(count, "checkMesh check")} failed')
    names = [str(item) for item in (names or ()) if item]
    return f'{line}: {", ".join(names)}' if names else line


def apply_waivers(verdict: dict, waivers) -> dict:
    """Mark a verdict that a human had to override to get this far.

    R119/R158. ``checkMesh`` and the generator's own element gate measure
    different things, and a mesh can pass the first while failing the second.
    On the measured run it did exactly that: **Accept anyway** recorded a
    waiver over a ``sicn`` failure (1,107 of 90,418 elements below 0.1) and the
    strip then re-read ``checkMesh`` and painted ``Quality limits: pass ·
    quality: good``. Nothing on screen said a gate had been overridden.

    The verdict word is *not* rewritten -- ``checkMesh`` really did pass, and
    inventing a failure it did not report would be the same class of lie in
    the other direction. What is added is the decision itself, so a surface
    can show the flag beside the word.

    ``waivers`` is any sequence of waiver records: :class:`Waiver` instances or
    the plain dicts the facade and ``summary.json`` carry.
    """
    records = [_waiver_fields(item) for item in (waivers or ())]
    records = [item for item in records if item['verdict']]
    if not records:
        return dict(verdict or {})
    out = dict(verdict or {})
    out['waived'] = True
    out['waivers'] = records
    # The worst overridden verdict is what the flag has to say: a surface
    # showing "waived" without saying waived *from what* has moved the
    # failure out of sight again rather than into view.
    out['waived_verdict'] = max(
        (item['verdict'] for item in records),
        key=lambda word: _RANK.get(_WAIVED_VERDICT.get(word, word), 0))
    out['waiver_reason'] = records[0]['reason']
    out['waiver_actor'] = records[0]['actor']
    return with_level(out)


#: A waiver spells the gate's severities the way §8.6 does; the strip's
#: vocabulary is the one in :data:`_RANK`.
_WAIVED_VERDICT = {'warning': 'blemish', 'incomplete': 'unrated'}


def _waiver_fields(waiver) -> dict:
    reader = (waiver.get if isinstance(waiver, dict)
              else lambda key, default=None: getattr(waiver, key, default))
    return {
        'task_id': str(reader('task_id', '') or ''),
        'verdict': str(reader('verdict', '') or ''),
        'actor': str(reader('actor', '') or ''),
        'reason': str(reader('reason', '') or ''),
        'fingerprint': str(reader('fingerprint', '') or ''),
    }


def _metric(indicator: dict) -> dict:
    """One indicator as a Mesh quality table row.

    ``checkMesh`` reports extrema, not counts, so ``belowThreshold`` and
    ``total`` stay ``None`` and the table renders them as unmeasured. Filling
    them with zeros would read as "nothing failed", which is a different claim
    from "this was never counted".
    """
    return {
        'measure': str(indicator.get('name') or ''),
        'requestedMinimum': str(indicator.get('acceptable') or ''),
        'achievedMinimum': indicator.get('critical'),
        'achievedMean': indicator.get('average'),
        'criticalKind': str(indicator.get('critical_kind') or ''),
        'units': str(indicator.get('units') or ''),
        'belowThreshold': None,
        'total': None,
        'allowance': None,
        'verdict': GRADE_VERDICT.get(str(indicator.get('grade')), 'unrated'),
        # Plan 40 UXD9 (N7). Which non-orthogonality tier this row's limit is.
        'tier': ('report' if str(indicator.get('name') or '')
                 == 'non-orthogonality' else ''),
        'grade': str(indicator.get('grade') or ''),
        'reason': str(indicator.get('note') or ''),
    }


def _detail(indicator: dict) -> str:
    """``max 66.13 deg`` -- the figure behind the word, or nothing."""
    critical = indicator.get('critical')
    if critical is None:
        return ''
    units = str(indicator.get('units') or '').replace('m3', 'm³')
    kind = str(indicator.get('critical_kind') or '')
    return f'{kind} {critical:g}{" " + units if units else ""}'.strip()
