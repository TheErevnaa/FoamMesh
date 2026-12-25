"""Tolerant parser for Foundation-style ``checkMesh`` logs.

A failed check is not one thing. ``checkMesh -allGeometry -allTopology`` runs
diagnostics the plain tool does not, and those report *quality*, not validity:
a mesh can fail several of them and still run perfectly well.

MEASURED, on the same two meshes, plain against strict:

* Gmsh, ``centrifugal_impeller``: ``Mesh OK.`` -- then 3 cells with a small
  determinant and 4 faces with a small interpolation weight, out of 290,385.
* Snappy, ``torus``: ``Mesh OK.`` -- then 621 concave cells, an artefact of
  hanging nodes at refinement transitions that every cut-cell mesh carries.

Reporting both as "FAIL" says the mesh cannot be run, which is untrue and
hides the cases where it really is. So findings are split: **blocking** ones
mean the solver will not run, and **advisory** ones mean the mesh runs and the
quality is worth looking at.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from foammesh.core.quantities import agreeing, count_text

#: Checks that only ``-allGeometry`` / ``-allTopology`` perform. Failing one
#: means the quality is poor, not that the mesh is unusable -- plain
#: ``checkMesh``, which is what a solver run implies, does not even ask.
ADVISORY_CHECKS = (
    'concave cell',
    'small determinant',
    'small interpolation weight',
    'small volume ratio',
    'twisted face',
    'face tets',
    'underdetermined cell',
    # Plain checkMesh does report these, and they do count towards "Failed N
    # mesh checks" -- but OpenFOAM's own wording is "may impair the quality of
    # the result", not that the case cannot be run. They are graded as quality
    # indicators instead, where the figure is more use than the word.
    'highly skew',
    'severely non-orthogonal',
    'high aspect ratio',
    # DP-7376. The mesher's own limits (``-meshQuality``) are stricter than a
    # solver needs. A face outside them is a quality finding, not a fault.
    "mesher's own quality limits",
)

#: Findings that genuinely stop a run. Anything not recognised is treated as
#: blocking: an unknown failure is not assumed harmless.
BLOCKING_HINTS = (
    'negative volume',
    'zero volume',
    'open cell',
    'not closed',
    'incorrectly oriented',
    'illegal',
    'unordered face',
    'point not used',
    'edge not used',
    'multiply connected',
)


#: DP-6678. The checks OpenFOAM 13 runs only when asked with
#: ``-allGeometry`` or ``-allTopology`` and counts in ``Failed N mesh
#: checks`` (``src/meshCheck/checkGeometry.C`` and ``checkTopology.C``): the
#: words the check prints, its short name, and the option that asks for it.
#: Plain ``checkMesh`` never runs them, so a mesh that fails only these is
#: one plain ``checkMesh`` calls ``Mesh OK``. The other ``-all`` checks
#: (short edges, near points, concave faces, warped faces, duplicate faces)
#: report without being counted as failed.
EXTRA_CHECKS = (
    ('concave cells', 'concave cells', '-allGeometry'),
    ('cells with small determinant', 'cells with small determinant',
     '-allGeometry'),
    ('faces with small interpolation weight',
     'faces with small interpolation weight', '-allGeometry'),
    ('faces with small volume ratio', 'faces with small volume ratio',
     '-allGeometry'),
    ('error in face tets', 'face tets', '-allGeometry'),
    # Plain checkMesh prints "Open cells found, max cell openness"; this is
    # the zip-up check of -allTopology.
    ('open cells found, number of cells', 'cells with over used edges',
     '-allTopology'),
)


def extra_check(detail) -> tuple[str, str] | None:
    """``(short name, option)`` of the extra check *detail* is the failure
    of, or ``None`` for a check plain ``checkMesh`` runs (and for anything
    not recognised: an unknown failure is not assumed to be an extra)."""
    text = str(detail or '').lower()
    for words, name, option in EXTRA_CHECKS:
        if words in text:
            return name, option
    return None


def plain_checks(failed_checks, mesh_ok, details) -> dict:
    """What plain ``checkMesh`` says of a result read with the extra checks.

    DP-6678. *failed_checks* and *mesh_ok* are checkMesh's own tally under
    whatever options it was run with, *details* its failed-check lines.
    Returns ``{'mesh_ok', 'failed_checks', 'details', 'extra'}``: the
    verdict and tally of the plain checks alone, their lines, and the
    extra-check failures as ``[{'check', 'option', 'detail'}]``.

    ``mesh_ok`` is true only when every failure counted is an extra check's:
    a failed line that is not recognised, or a tally larger than the extra
    failures found, leaves it false.
    """
    details = [str(item) for item in details or () if item]
    extra, plain, seen = [], [], set()
    for detail in details:
        found = extra_check(detail)
        if found is None:
            plain.append(detail)
            continue
        if found[0] in seen:
            continue
        seen.add(found[0])
        extra.append({'check': found[0], 'option': found[1],
                      'detail': detail})
    counted = isinstance(failed_checks, int) and not isinstance(
        failed_checks, bool)
    if mesh_ok is not False or not counted:
        # Mesh OK, or no tally to read: checkMesh's own word stands.
        return {'mesh_ok': mesh_ok, 'failed_checks': failed_checks,
                'details': plain, 'extra': extra}
    remaining = max(0, failed_checks - len(seen))
    if not remaining and plain:
        remaining = len(plain)
    return {'mesh_ok': remaining == 0, 'failed_checks': remaining,
            'details': plain, 'extra': extra}


def classify_finding(detail: str) -> str:
    """``advisory`` when the mesh still runs, ``blocking`` when it does not."""
    text = (detail or '').lower()
    if any(hint in text for hint in ADVISORY_CHECKS):
        return 'advisory'
    return 'blocking'


@dataclass
class CheckMeshResult:
    points: int | None = None
    faces: int | None = None
    internal_faces: int | None = None
    cells: int | None = None
    #: How many faces checkMesh calls severely non-orthogonal; ``None`` when
    #: the log has no such line.
    severe_non_ortho_faces: int | None = None
    #: Directions the mesh has geometry in: 3, 2 for a 2D mesh, 1 for a 1D one.
    geometric_directions: int | None = None
    patches: int | None = None
    max_non_ortho: float | None = None
    avg_non_ortho: float | None = None
    max_skewness: float | None = None
    max_aspect_ratio: float | None = None
    #: Metrics whose *minimum* is the critical end: a single tiny value is the
    #: defect, and the average only says how much healthy mesh surrounds it.
    min_determinant: float | None = None
    avg_determinant: float | None = None
    min_face_weight: float | None = None
    avg_face_weight: float | None = None
    min_volume_ratio: float | None = None
    avg_volume_ratio: float | None = None
    min_cell_volume: float | None = None
    max_cell_volume: float | None = None
    min_face_area: float | None = None
    max_openness: float | None = None
    failed_checks: int | None = None
    mesh_ok: bool | None = None
    severity: str = 'incomplete'
    incomplete: bool = True
    warnings: list[str] = field(default_factory=list)
    #: DP-7375. The warnings said while the finished mesh was being checked.
    #: ``warnings`` also holds what a layer stage or a start-up line said
    #: before it, which is not about the finished mesh.
    check_warnings: list[str] = field(default_factory=list)
    failed_check_details: list[str] = field(default_factory=list)
    reported_sets: list[str] = field(default_factory=list)
    recommendations: list[str] = field(default_factory=list)
    #: Findings that stop a solver run.
    blocking_findings: list[str] = field(default_factory=list)
    #: Findings that describe poor quality on a mesh that still runs.
    advisory_findings: list[str] = field(default_factory=list)
    #: True when nothing blocking was found -- the question a user actually
    #: has, which "failed 2 mesh checks" does not answer.
    runnable: bool | None = None
    #: One line for a status bar or a console: what this mesh is.
    verdict: str = ''
    #: Plan 37 F-2. The connected cell regions checkMesh counted
    #: (``Number of regions: N``), or ``None`` when the log did not say.
    regions: int | None = None
    #: The cell count of each region checkMesh wrote as a set
    #: (``-writeSets``), largest first; empty when it wrote none.
    region_cells: list[int] = field(default_factory=list)
    #: ``Total volume`` from the cell-volume check, in the mesh's units.
    total_volume: float | None = None
    #: The retained-region judgement a snappy run attaches
    #: (``core/quality/retained_regions.assess``), or ``None``.
    retained: dict | None = None
    #: DP-2635. The thin-region judgement a snappy run attaches
    #: (``core/quality/thin_regions.assess``), or ``None``.
    thin_regions: dict | None = None
    #: DP-7561. Whether the mesh holds the regions and boundaries asked for
    #: (``core/quality/asked_for.assess``), or ``None``.
    asked_for: dict | None = None
    #: DP-7807. The steps that have not run on the mesh, as ``{'steps': [...],
    #: 'line': str}`` (``core/mesh/mesh_stage.judge``), or ``None``.
    unfinished: dict | None = None
    #: DP-7974. What is set and was left out of the mesh because its step is
    #: skipped, as a sentence, or ``''``.
    left_out: str = ''
    #: DP-8911. How a check that did not end well ended, or ``''``
    #: (``core/quality/check_stopped``).
    stopped: str = ''
    #: DP-7080. The ``-nonOrthThreshold`` and ``-skewThreshold`` this check
    #: ran with, or ``None`` for OpenFOAM's own (70 and 4). The limits the
    #: metrics are stated and graded against are the ones the user asked
    #: for on the Quality step, not the shipped defaults.
    non_orth_threshold: float | None = None
    skew_threshold: float | None = None
    #: DP-7375. What the layer record says of this mesh, as
    #: ``{'grown': bool, 'line': str}`` (``MeshCheckService.persist_result``):
    #: thin layer cells are not a fault, and layers that are missing are.
    layers: dict | None = None

    def to_dict(self) -> dict:
        from foammesh.core.quality.level import judge_result

        judged = judge_result(self)
        return {
            # DP-7375. How good the mesh is, in the word and the sentence
            # every surface shows. Judged when written and again when read.
            'level': judged['level'], 'level_line': judged['levelLine'],
            'points': self.points, 'faces': self.faces,
            'internal_faces': self.internal_faces, 'cells': self.cells,
            'patches': self.patches,
            'severe_non_ortho_faces': self.severe_non_ortho_faces,
            'geometric_directions': self.geometric_directions,
            'layers': dict(self.layers) if self.layers else None,
            'max_non_ortho': self.max_non_ortho,
            'avg_non_ortho': self.avg_non_ortho,
            'max_skewness': self.max_skewness,
            'max_aspect_ratio': self.max_aspect_ratio,
            # The minimum-critical metrics travel with the rest, or a caller
            # reading this dict sees only the maxima and concludes the mesh is
            # fine when its worst cell is flattened.
            'min_determinant': self.min_determinant,
            'avg_determinant': self.avg_determinant,
            'min_face_weight': self.min_face_weight,
            'avg_face_weight': self.avg_face_weight,
            'min_volume_ratio': self.min_volume_ratio,
            'avg_volume_ratio': self.avg_volume_ratio,
            'min_cell_volume': self.min_cell_volume,
            'max_cell_volume': self.max_cell_volume,
            'min_face_area': self.min_face_area,
            'max_openness': self.max_openness,
            'min_orthogonal_quality': self.min_orthogonal_quality,
            'failed_checks': self.failed_checks, 'mesh_ok': self.mesh_ok,
            'severity': self.severity, 'incomplete': self.incomplete,
            'warnings': list(self.warnings),
            'check_warnings': list(self.check_warnings),
            'failed_check_details': list(self.failed_check_details),
            'reported_sets': list(self.reported_sets),
            'recommendations': list(self.recommendations),
            'blocking_findings': list(self.blocking_findings),
            'advisory_findings': list(self.advisory_findings),
            'runnable': self.runnable,
            'non_orth_threshold': self.non_orth_threshold,
            'skew_threshold': self.skew_threshold,
            'verdict': self.verdict,
            'regions': self.regions,
            'region_cells': list(self.region_cells),
            'total_volume': self.total_volume,
            'retained': dict(self.retained) if self.retained else None,
            'thin_regions': (dict(self.thin_regions) if self.thin_regions
                             else None),
            'asked_for': dict(self.asked_for) if self.asked_for else None,
            'unfinished': dict(self.unfinished) if self.unfinished else None,
            'left_out': self.left_out,
            'stopped': self.stopped,
            'quality_grade': self.quality_grade,
            'quality_indicators': self.quality_indicators(),
        }

    @property
    def min_orthogonal_quality(self) -> float | None:
        """Worst orthogonal quality, in the ANSYS/Fluent convention.

        ``checkMesh`` reports the non-orthogonality *angle*, where the maximum
        is the critical end. Orthogonal quality is its cosine, where 1 is
        perfect and the *minimum* is the critical end -- the same geometry, the
        convention most users arrive with, and worth stating in both so a
        number is never read against the wrong scale.
        """
        if self.max_non_ortho is None:
            return None
        return round(math.cos(math.radians(self.max_non_ortho)), 4)

    @property
    def avg_orthogonal_quality(self) -> float | None:
        if self.avg_non_ortho is None:
            return None
        return round(math.cos(math.radians(self.avg_non_ortho)), 4)

    @property
    def quality_grade(self) -> str:
        """``good``, ``marginal`` or ``poor`` for the mesh as a whole."""
        grades = {item['grade'] for item in self.quality_indicators()}
        if 'poor' in grades:
            return 'poor'
        if 'marginal' in grades or self.advisory_findings:
            return 'marginal'
        return 'good'

    @property
    def worst_indicator(self) -> dict | None:
        """The indicator a user should look at first, if any is imperfect."""
        order = {'poor': 0, 'marginal': 1, 'good': 2, 'unknown': 3}
        ranked = sorted(self.quality_indicators(),
                        key=lambda item: order.get(item['grade'], 3))
        worst = ranked[0] if ranked else None
        if worst and worst['grade'] in ('poor', 'marginal'):
            return worst
        return None

    def quality_indicators(self) -> list[dict]:
        """The numbers worth showing next to a verdict.

        Each carries its own grade, so a mesh that runs but is poor says so
        with a figure attached rather than a bare word.
        """
        def grade(value, warn, bad):
            if value is None:
                return 'unknown'
            if value >= bad:
                return 'poor'
            if value >= warn:
                return 'marginal'
            return 'good'

        def floor(value, warn, bad):
            """Grade a metric whose *minimum* is the defect end."""
            if value is None:
                return 'unknown'
            if value <= bad:
                return 'poor'
            if value <= warn:
                return 'marginal'
            return 'good'

        non_ortho_limit = _limit(self.non_orth_threshold, 70.0)
        skew_limit = _limit(self.skew_threshold, 4.0)
        non_ortho_note = 'above 70 the solver needs non-orthogonal correctors'
        if non_ortho_limit != 70.0:
            non_ortho_note = (f'reported above {_text(non_ortho_limit)} (the '
                              'limit set on the Quality step); ' + non_ortho_note)
        skew_note = "4 is OpenFOAM's own limit; checkMesh reports no average"
        if skew_limit != 4.0:
            skew_note = (f'reported above {_text(skew_limit)} (the limit set '
                         'on the Quality step); ' + skew_note)
        # Every indicator names which end is critical, because it differs by
        # metric: a mesh is spoiled by its *worst* non-orthogonality and by its
        # *smallest* determinant. The average sits beside it, since one says
        # how bad the worst cell is and the other how much of the mesh is like
        # that -- 3 bad cells in 290,000 is a very different mesh from 30,000.
        return [
            {'name': 'non-orthogonality', 'critical_kind': 'max',
             'critical': self.max_non_ortho, 'average': self.avg_non_ortho,
             'value': self.max_non_ortho,
             'grade': grade(self.max_non_ortho, non_ortho_limit,
                            max(80.0, non_ortho_limit)),
             'ideal': 'max below 65',
             'acceptable': f'max below {_text(non_ortho_limit)}',
             'units': 'deg',
             # One convention on screen -- OpenFOAM's, since that is what
             # judges the mesh. The Fluent equivalent stays available as
             # ``min_orthogonal_quality`` for anyone who needs it.
             'note': non_ortho_note},
            {'name': 'skewness', 'critical_kind': 'max',
             'critical': self.max_skewness, 'average': None,
             'value': self.max_skewness,
             'grade': grade(self.max_skewness, skew_limit,
                            max(8.0, skew_limit)),
             'ideal': 'max below 1',
             'acceptable': f'max below {_text(skew_limit)}',
             'units': '',
             'note': skew_note},
            {'name': 'aspect ratio', 'critical_kind': 'max',
             'critical': self.max_aspect_ratio, 'average': None,
             'value': self.max_aspect_ratio,
             'grade': grade(self.max_aspect_ratio, 100, 1000),
             'ideal': 'max below 20', 'acceptable': 'max below 100',
             'units': '',
             'note': 'high ratios slow convergence; layers raise this by design'},
            {'name': 'cell determinant', 'critical_kind': 'min',
             'critical': self.min_determinant, 'average': self.avg_determinant,
             'value': self.min_determinant,
             'grade': floor(self.min_determinant, 0.01, 0.001),
             'ideal': 'min above 0.05', 'acceptable': 'min above 0.001',
             'units': '',
             'note': 'a near-zero determinant is a flattened cell'},
            {'name': 'face interpolation weight', 'critical_kind': 'min',
             'critical': self.min_face_weight, 'average': self.avg_face_weight,
             'value': self.min_face_weight,
             'grade': floor(self.min_face_weight, 0.05, 0.02),
             'ideal': 'min above 0.2', 'acceptable': 'min above 0.05',
             'units': '',
             'note': '0.5 is a perfectly centred face; low values bias gradients'},
            {'name': 'face volume ratio', 'critical_kind': 'min',
             'critical': self.min_volume_ratio, 'average': self.avg_volume_ratio,
             'value': self.min_volume_ratio,
             'grade': floor(self.min_volume_ratio, 0.01, 0.001),
             'ideal': 'min above 0.1', 'acceptable': 'min above 0.01',
             'units': '',
             'note': 'an abrupt volume jump between neighbouring cells'},
            {'name': 'cell volume', 'critical_kind': 'min',
             'critical': self.min_cell_volume, 'average': None,
             'value': self.min_cell_volume,
             'grade': ('poor' if self.min_cell_volume is not None
                       and self.min_cell_volume <= 0 else
                       'unknown' if self.min_cell_volume is None else 'good'),
             'ideal': 'min above 0', 'acceptable': 'min above 0',
             'units': 'm3',
             'note': 'a zero or negative volume stops the solver outright'},
        ]


def _limit(value, default: float) -> float:
    """A threshold the check ran with, or OpenFOAM's own when none was set."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    return number if number > 0 else float(default)


def _text(number: float) -> str:
    """``70`` rather than ``70.0``; ``0.4`` as typed."""
    number = float(number)
    return str(int(number)) if number.is_integer() else f'{number:g}'


_INT = r'([0-9]+)'
_FLOAT = r'([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)'


def _search_int(pattern, text):
    match = re.search(pattern, text, re.I)
    return int(match.group(1)) if match else None


def _search_float(pattern, text):
    match = re.search(pattern, text, re.I)
    return float(match.group(1)) if match else None


_FOAM_WARNING_HEADER = re.compile(r'^-->\s*FOAM Warning\s*:?\s*$')
#: DP-8976. A row of checkMesh's count table ("    internal edges: 10").
_COUNT_ROW = re.compile(
    r'^\s*(?:(?:internal )?(?:points|edges|faces)|cells|faces per cell|'
    r'internal edges using (?:one|two) boundary points?|boundary patches|'
    r'(?:point|face|cell) zones):\s+-?[\d.]+(?:e[-+]?\d+)?\s*$', re.IGNORECASE)

#: What checkMesh says as a matter of course. These stay in the warning list
#: -- they were said -- but they do not make a clean mesh a blemished one.
_HOUSEKEEPING_WARNINGS = (
    re.compile(r'No time specified or available', re.I),
    re.compile(r'^<<\s*Writing\b', re.I),
)


#: DP-7262. ``-meshQuality`` counts the faces outside system/meshQualityDict
#: as a failed check and says so in this line alone, without the ``***`` of
#: every other failed check (OpenFOAM 13, ``checkMeshQuality.C``).
_OWN_LIMITS = re.compile(r'^<<\s*Writing\s+(\d+)\s+faces in error to set\b')


def substantive_warnings(warnings) -> list[str]:
    """The warnings that say something about the mesh, housekeeping excluded."""
    return [
        warning for warning in warnings
        if not any(pattern.search(warning) for pattern in _HOUSEKEEPING_WARNINGS)]


def parse_checkmesh(log: str) -> CheckMeshResult:
    result = CheckMeshResult()
    result.points = _search_int(rf'\bpoints:\s*{_INT}', log)
    result.faces = _search_int(rf'(?m)^\s*faces:\s*{_INT}', log)
    result.internal_faces = _search_int(rf'\binternal faces:\s*{_INT}', log)
    result.cells = _search_int(rf'\bcells:\s*{_INT}', log)
    result.patches = _search_int(rf'\bboundary patches:\s*{_INT}', log)

    # One star only, so it is not among the warnings and not a failed check.
    result.severe_non_ortho_faces = _search_int(
        rf'severely non-orthogonal[^:\n]*faces:\s*{_INT}', log)
    result.geometric_directions = _search_int(
        rf'Mesh has {_INT} geometric \(non-empty/wedge\) directions', log)

    non_ortho = re.search(
        rf'non-orthogonality\D*Max:\s*{_FLOAT}\s*average:\s*{_FLOAT}',
        log, re.I)
    if non_ortho:
        result.max_non_ortho = float(non_ortho.group(1))
        result.avg_non_ortho = float(non_ortho.group(2))
    result.max_skewness = _search_float(rf'\bMax skewness\s*=\s*{_FLOAT}', log)
    # DP-7501. A failed check words its number differently from a passed one
    # (OpenFOAM 13, ``primitiveMeshCheck.C``): "Max aspect ratio: 5000",
    # "max cell openness: 0.2", "Minimum area: 0", "Minimum negative volume:
    # -1e-9". The bad number is the one that matters, so both are read.
    result.max_aspect_ratio = _search_float(
        rf'\bMax aspect ratio\s*[=:]\s*{_FLOAT}', log)
    result.max_openness = _search_float(
        rf'\bMax cell openness\s*[=:]\s*{_FLOAT}', log)
    result.min_face_area = _search_float(
        rf'\b(?:Minimum face area\s*=|face area detected\.\s*Minimum area:)'
        rf'\s*{_FLOAT}', log)
    result.min_cell_volume = _search_float(
        rf'\b(?:Min volume\s*=|Minimum negative volume:)\s*{_FLOAT}', log)
    result.max_cell_volume = _search_float(rf'\bMax volume\s*=\s*{_FLOAT}', log)
    # Plan 37 F-2. "   *Number of regions: 1182" when the mesh is in pieces,
    # "    Number of regions: 1 (OK)." when it is one. With -writeSets each
    # region is then written as a set, which is where the sizes come from.
    result.regions = _search_int(rf'\bNumber of regions:\s*{_INT}', log)
    result.region_cells = sorted(
        (int(count) for count in re.findall(
            r'Writing region \d+\b.*?\bwith\s+(\d+)\s+cells\b', log)),
        reverse=True)
    result.total_volume = _search_float(
        rf'\bTotal volume\s*=\s*{_FLOAT}', log)

    for attribute, label in (
            ('determinant', r'Cell determinant \(wellposedness\)'),
            ('face_weight', r'Face interpolation weight'),
            ('volume_ratio', r'Face volume ratio')):
        pair = re.search(
            rf'{label}\s*:\s*minimum:\s*{_FLOAT}\s*average:\s*{_FLOAT}',
            log, re.I)
        if pair:
            setattr(result, f'min_{attribute}', float(pair.group(1)))
            setattr(result, f'avg_{attribute}', float(pair.group(2)))

    failed = _search_int(rf'\bFailed\s*{_INT}\s*mesh checks?', log)
    mesh_ok = re.search(r'\bMesh\s+OK\b', log, re.I) is not None
    result.incomplete = failed is None and not mesh_ok
    if failed is not None:
        result.failed_checks = failed
        result.mesh_ok = failed == 0
    elif mesh_ok:
        result.failed_checks = 0
        result.mesh_ok = True
    else:
        from . import check_stopped

        check_stopped.read(result, log)                         # DP-8911

    lines = log.splitlines()
    index = 0
    checking = False
    while index < len(lines):
        line = lines[index].strip()
        index += 1
        if not line:
            continue
        checking = checking or line.startswith('Mesh stats')
        if _FOAM_WARNING_HEADER.match(line):
            # OpenFOAM prints the header on its own line and the message on
            # the lines after it. Keeping just the header recorded a warning
            # that said nothing, and every clean mesh wore a blemish for it.
            body = []
            # DP-8976. The rows of the count table can follow with no blank
            # line between; they are no part of the message.
            while (index < len(lines) and lines[index].strip()
                    and not (body and _COUNT_ROW.match(lines[index]))):
                body.append(lines[index].strip())
                index += 1
            message = ' '.join(
                part for part in body
                if not part.startswith(('From function', 'in file')))
            result.warnings.append(f'{line} {message}' if message else line)
            if checking and message:
                result.check_warnings.append(message)
            continue
        if '***' in line or '<<' in line or re.search(r'\bwarning\b', line, re.I):
            result.warnings.append(line)
            if checking and '***' not in line and '<<' not in line:
                result.check_warnings.append(line)
        # "Failed 2 mesh checks." is the tally, not a finding. Counting it as
        # one made every failure look like it had an unrecognised -- and so
        # blocking -- cause.
        is_tally = re.search(rf'\bFailed\s*{_INT}\s*mesh checks?', line, re.I)
        if not is_tally and (
                '***' in line or re.search(r'\bfailed\b.*\bcheck', line, re.I)):
            detail = re.sub(r'^[*<\s]+|[*<>\s]+$', '', line)
            if detail:
                result.failed_check_details.append(detail)
        own_limits = _OWN_LIMITS.match(line)
        if own_limits:
            result.failed_check_details.append(
                "Faces outside the mesher's own quality limits found, "
                f'number of faces: {own_limits.group(1)}')
        for pattern in (
                r'\b(?:set|Set)\s+["\']?([A-Za-z_][A-Za-z0-9_.-]*)',
                r'\bWriting\s+(?:failed\s+)?(?:cells|faces|points)\s+to\s+([A-Za-z_][A-Za-z0-9_.-]*)'):
            result.reported_sets.extend(re.findall(pattern, line))

    result.warnings = list(dict.fromkeys(result.warnings))
    result.check_warnings = substantive_warnings(
        dict.fromkeys(result.check_warnings))
    result.failed_check_details = list(dict.fromkeys(result.failed_check_details))
    result.reported_sets = list(dict.fromkeys(result.reported_sets))
    for detail in result.failed_check_details:
        if classify_finding(detail) == 'advisory':
            result.advisory_findings.append(detail)
        else:
            result.blocking_findings.append(detail)
    # DP-7262. A failed check no line accounts for is not known to be
    # harmless, so the tally alone keeps the mesh from passing. It is this
    # program's sentence, so it stays out of ``failed_check_details``.
    # DP-7376. Nor is it known to stop a solver: the level is Poor and the
    # line says to read the log.
    unexplained = (result.failed_checks or 0) - len(result.failed_check_details)
    if unexplained > 0:
        result.advisory_findings.append(
            f'checkMesh counted {count_text(unexplained, "failed check")} '
            'that its log does not explain')

    # DP-450. Size before faults. checkMesh grades what it looked for and
    # an empty domain is not on its list, so a mesh with no interior arrived
    # here with two advisory findings and left graded runnable.
    empty = empty_mesh_finding(result)
    if empty:
        result.blocking_findings.insert(0, empty)
        if empty not in result.failed_check_details:
            result.failed_check_details.insert(0, empty)

    if result.incomplete:
        result.runnable = None
    else:
        result.runnable = not result.blocking_findings

    result.recommendations = _recommendations(result)
    if result.incomplete:
        result.severity = 'incomplete'
    elif result.blocking_findings:
        result.severity = 'fail'
    elif result.advisory_findings or substantive_warnings(result.warnings):
        # Runs, but the quality is worth a look. Calling this "fail" would say
        # the mesh is unusable, which it is not.
        result.severity = 'warning'
    else:
        result.severity = 'pass'
    result.verdict = _verdict(result)
    return result


def _verdict(result: CheckMeshResult) -> str:
    """One line for a status bar, a console, or a report header.

    DP-7375. The sentence is the level's (:mod:`core.quality.level`), so the
    console, the report and the strip cannot describe one mesh in two ways
    (DP-137).
    """
    from foammesh.core.quality.level import judge_result

    return judge_result(result)['levelLine']


#: DP-8222. How a check that was left out for want of memory is said.
NO_MEMORY = 'Not checked, too little memory: '


def say_no_memory(result: CheckMeshResult, refusals) -> None:
    """Put the *refusals* of ``resource_budget.memory_refusal`` on *result*."""
    if result.incomplete or not refusals:
        return
    result.recommendations.extend(
        f'{NO_MEMORY}{refusal}. Look at the mesh there, or check it again '
        'with more memory free.' for refusal in refusals)
    result.verdict = _verdict(result)


def not_checked(result: Any) -> str:
    """What was left out for want of memory, without the numbers, or ``''``.

    DP-8424. It stood in the recommendations only, and the level of the mesh
    was read as if everything had been looked at.
    """
    left = dict.fromkeys(
        str(text)[len(NO_MEMORY):].split(' needs about ')[0]
        for text in getattr(result, 'recommendations', None) or ()
        if str(text).startswith(NO_MEMORY))
    return (f'{NO_MEMORY}{", ".join(left)}. Check the mesh again with more '
            'memory free.') if left else ''


def empty_mesh_finding(result: CheckMeshResult) -> str | None:
    """Why this mesh cannot carry a solve, from its size rather than its faults.

    DP-450, MEASURED on `flat helical_pipe/snappy`: 8 points, 6 faces, 0
    internal faces, 1 cell, 1 patch -- one hexahedron. checkMesh named two
    findings, a small determinant and a concave cell, one cell each; both
    classify advisory, which is correct for what they are. So
    `blocking_findings` was empty, the mesh graded `runnable: true, severity:
    warning`, and the sentence beside it advised the reader on refinement
    transitions and `nCellsBetweenLevels` -- on a mesh with no internal face.
    The paired refined leg published the identical mesh and graded the same.

    A mesh with nothing in it passed by having too little to be wrong with,
    because runnability was decided entirely by which of checkMesh's named
    checks fired. checkMesh is not wrong here and adding a check to it is not
    the repair: it reports the faults it looks for, and "there is no mesh" is
    not one of them. The counts are already parsed a hundred lines above and
    were consulted by nothing.

    `internal_faces` is the discriminator and it is unambiguous. A flux
    crosses internal faces; a domain that has none has no interior, whatever
    its cell count says, so nothing can be solved on it. Zero cells is the
    same statement one step earlier and is named separately, because a reader
    told "no cells" and a reader told "no internal faces" are being told
    different things about what went wrong upstream.

    Returns the sentence to file as a blocking finding, or None when the mesh
    has an interior or when the log did not report the counts -- a count that
    was never parsed is unknown, and grading unknown as empty would be this
    fault inverted.
    """
    if result.cells is not None and result.cells <= 0:
        return ('The mesh has no cells, so there is nothing to solve on it.')
    if result.internal_faces is not None and result.internal_faces <= 0:
        if result.cells is None:
            return ('The mesh has no internal faces, so it has no interior '
                    'for a solver to work across.')
        return (f'The mesh has no internal faces across its '
                f'{count_text(result.cells, "cell")}, so it has no interior '
                f'for a flux to cross; whatever else checkMesh reported, '
                f'nothing can be solved on this.')
    return None


def _recommendations(result: CheckMeshResult) -> list[str]:
    recommendations = []
    joined = ' '.join(result.failed_check_details + result.warnings).lower()
    if result.incomplete:
        recommendations.append('Run mesh check again; the log ended before a final verdict.')
    if result.max_non_ortho is not None and result.max_non_ortho > 70:
        recommendations.append('Review highly non-orthogonal cells and local refinement or geometry quality.')
    if result.max_skewness is not None and result.max_skewness > 4:
        recommendations.append('Inspect high-skewness sets and adjust snapping or refinement controls.')
    if 'negative' in joined or 'zero volume' in joined:
        recommendations.append('Do not run a solver until negative or zero-volume cells are removed.')
    if 'open' in joined or 'illegal' in joined:
        recommendations.append('Inspect the reported sets and patch topology before meshing again.')
    # Concave cells alone are normal and have their own line below.
    advisory = [item for item in result.advisory_findings
                if 'concave cell' not in item.lower()]
    if advisory and not result.blocking_findings:
        recommendations.append(
            count_text(len(advisory), 'quality finding')
            + agreeing(len(advisory), ' does', ' do')
            + ' not stop a solver. Improve the mesh if the solver struggles, '
            'rather than treating the run as blocked.')
    if 'concave cell' in joined:
        recommendations.append(
            'Concave cells are inherent to cut-cell meshing at refinement '
            'transitions; reduce them with fewer refinement levels or a '
            'higher nCellsBetweenLevels if they matter to your solver.')
    if result.mesh_ok is True and not recommendations:
        recommendations.append('Mesh check passed; review any application-specific quality limits before solving.')
    return recommendations
