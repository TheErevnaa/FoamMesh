"""Staged, per-body CAD healing orchestration with a lazy OCCT backend."""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

from foammesh.core.quantities import agreeing

_LOG = logging.getLogger(__name__)


CAD_ACTION_ORDER = (
    'cad.analyze', 'cad.fix_shape', 'cad.sew', 'cad.fix_wireframe',
    'cad.remove_small_faces', 'cad.unify_same_domain',
    'cad.orient_and_solidify', 'cad.retessellate', 'cad.rediagnose')


class CadHealingBackend(Protocol):
    def clone(self, shape): ...
    def split_bodies(self, shape) -> list: ...
    def combine_bodies(self, bodies: list): ...
    def run(self, body, action: str, params: dict) -> tuple[object, dict]: ...


@dataclass(frozen=True)
class CadRepairAction:
    action: str
    params: dict = field(default_factory=dict)
    enabled: bool = True


@dataclass
class CadHealingReport:
    route: str = 'cad'
    entries: list[dict] = field(default_factory=list)
    bodies: list[dict] = field(default_factory=list)
    bodies_total: int = 0
    bodies_failed: int = 0
    cancelled: bool = False
    measurement_boundary: str = (
        'Deviation is measured on before/after tessellations and is not exact B-Rep distance.')

    def to_dict(self):
        return {
            'route': self.route, 'entries': self.entries, 'bodies': self.bodies,
            'bodies_total': self.bodies_total, 'bodies_failed': self.bodies_failed,
            'cancelled': self.cancelled,
            'measurement_boundary': self.measurement_boundary,
        }


def execute(shape, actions: list[CadRepairAction], *, backend: CadHealingBackend,
            progress: Callable[[str, float], None] | None = None,
            cancelled: Callable[[], bool] | None = None):
    """Execute enabled rungs per body; one failed body never aborts its siblings."""
    progress = progress or (lambda _stage, _fraction: None)
    cancelled = cancelled or (lambda: False)
    enabled = [item for item in actions if item.enabled]
    unknown = [item.action for item in enabled if item.action not in CAD_ACTION_ORDER]
    if unknown:
        raise ValueError(
            f'unsupported CAD healing {agreeing(len(unknown), "action")}: '
            + ', '.join(unknown))
    bodies = backend.split_bodies(backend.clone(shape))
    report = CadHealingReport(bodies_total=len(bodies))
    output = []
    total = max(1, len(bodies) * max(1, len(enabled)))
    completed = 0
    for body_index, body in enumerate(bodies):
        body_entry_start = len(report.entries)
        current = body
        body_failed = False
        for item in enabled:
            if cancelled():
                report.cancelled = True
                output.extend([current, *bodies[body_index + 1:]])
                progress('cancelled', completed / total)
                return backend.combine_bodies(output), report
            started = time.perf_counter()
            try:
                candidate, metrics = backend.run(current, item.action, dict(item.params))
                elapsed = time.perf_counter() - started
                timeout = float(item.params.get('timeout_per_action_s', 600))
                if timeout < 30:
                    raise ValueError('timeout_per_action_s must be at least 30 seconds')
                if elapsed > timeout:
                    raise TimeoutError(
                        f'action exceeded {timeout:g} second wall-clock guard')
                current = candidate
                before_metrics = metrics.get('metrics_before')
                after_metrics = metrics.get('metrics_after')
                status = ('no_effect' if before_metrics is not None
                          and before_metrics == after_metrics
                          and int(metrics.get('entities_touched', 0)) == 0
                          else 'applied')
                detail = ''
            except Exception as error:  # body-level isolation is contractual
                status, detail, metrics = 'failed', str(error), {}
                body_failed = True
            completed += 1
            report.entries.append({
                'body_index': body_index, 'action': item.action,
                'params': dict(item.params), 'status': status,
                'metrics_before': metrics.get('metrics_before', {}),
                'metrics_after': metrics.get('metrics_after', {}),
                'entities_touched': int(metrics.get('entities_touched', 0)),
                'metrics': {key: value for key, value in metrics.items()
                            if key not in {'metrics_before', 'metrics_after'}},
                'duration_ms': round(
                    (time.perf_counter() - started) * 1000, 3), 'detail': detail,
            })
            progress(item.action, completed / total)
            if body_failed:
                break
        report.bodies_failed += int(body_failed)
        body_entries = report.entries[body_entry_start:]
        body_status = ('failed' if body_failed else
                       'applied' if any(item['status'] == 'applied'
                                        for item in body_entries)
                       else 'no_effect')
        report.bodies.append({
            'body_index': body_index, 'status': body_status,
            'actions_applied': sum(item['status'] == 'applied'
                                   for item in body_entries),
            'actions_no_effect': sum(item['status'] == 'no_effect'
                                     for item in body_entries),
        })
        output.append(current if not body_failed else body)
    progress('complete', 1.0)
    return backend.combine_bodies(output), report


#: DP-530. The tolerance a rung is run at when its plan states none, in the
#: shape's own units: OCCT's confusion scale, not a length the user chose.
_NATIVE_TOLERANCE = 1e-6


class OcctHealingBackend:
    """Real pythonocc adapter. Imports remain lazy so non-CAD installs stay usable."""

    def __init__(self, unit_factor: float = 1.0, wanted: dict | None = None):
        #: DP-530. Metres per unit of the shape's coordinates -- 0.001 for a
        #: STEP or IGES read, which comes back in millimetres. A plan's
        #: ``tolerance`` is in metres, the unit the Repair page labels it in
        #: and suggests it in; OCCT takes the shape's own units, and
        #: :meth:`run` converts at the one place the two meet. The census it
        #: reports is converted back, so every length a report carries is in
        #: metres too.
        self.unit_factor = float(unit_factor or 1.0)
        self._history_steps = []
        #: DP-8060. ``{name: faces of the shape as it came}`` of the
        #: boundaries no repair may take away whole.
        self.wanted = {str(name): set(faces)
                       for name, faces in (wanted or {}).items() if faces}
        self._root = None
        self._places_in_root = None
        self._gone: set[int] = set()

    def applied_tolerance(self, params: dict) -> float:
        """The OCCT tolerance, in the shape's units, for a rung's *params*.

        A ``tolerance`` the plan states is in metres and is converted. With
        none stated, the rung keeps OCCT's own confusion-scale default of
        ``1e-6`` of the shape's units -- a resolution of the data, not a
        length anybody typed.
        """
        if params.get('tolerance') is None:
            return _NATIVE_TOLERANCE
        return float(params['tolerance']) / self.unit_factor

    def _delta(self, before_shape, after_shape, tolerance: float,
               metrics: dict) -> dict:
        return _census_delta(before_shape, after_shape, tolerance, metrics,
                             unit_factor=self.unit_factor)

    def clone(self, shape):
        from .availability import require
        require()
        self._history_steps = []
        self._root, self._places_in_root, self._gone = shape, None, set()
        # Shapes are loaded afresh from the immutable revision for every
        # preview.  OCCT healing algorithms produce replacement shapes; using
        # the loaded handle as the lineage root preserves their history maps
        # without risking any persisted artifact.
        return shape

    def split_bodies(self, shape, *, loose_faces: bool = True) -> list:
        from OCC.Core.TopAbs import (
            TopAbs_COMPOUND, TopAbs_COMPSOLID, TopAbs_FACE, TopAbs_SHELL,
            TopAbs_SOLID)
        from OCC.Core.TopoDS import TopoDS_Iterator
        bodies = []

        def visit(item):
            kind = item.ShapeType()
            # DP-7004. A face on its own is geometry too: beside a solid it
            # was left out here, and every repair deleted it. It is no body,
            # so the check of which bodies overlap asks without it.
            if (kind in {TopAbs_SOLID, TopAbs_SHELL}
                    or kind == TopAbs_FACE and loose_faces):
                bodies.append(item)
                return  # do not count a solid's nested shells as extra bodies
            if kind in {TopAbs_COMPOUND, TopAbs_COMPSOLID}:
                iterator = TopoDS_Iterator(item)
                while iterator.More():
                    visit(iterator.Value())
                    iterator.Next()

        visit(shape)
        solids = [item for item in bodies if item.ShapeType() == TopAbs_SOLID]
        shells = [item for item in bodies if item.ShapeType() != TopAbs_SOLID]
        if solids and shells:
            return [*solids, self.combine_bodies(shells)]
        if solids:
            return solids
        # STEP face soups commonly arrive as one compound containing one shell
        # per face.  They must be sewn as one logical body, not six isolated
        # one-face repairs.
        return [shape] if shells else (bodies or [shape])

    def combine_bodies(self, bodies: list):
        if len(bodies) == 1:
            return bodies[0]
        from OCC.Core.BRep import BRep_Builder
        from OCC.Core.TopoDS import TopoDS_Compound
        compound, builder = TopoDS_Compound(), BRep_Builder()
        builder.MakeCompound(compound)
        for body in bodies:
            builder.Add(compound, body)
        return compound

    def run(self, body, action: str, params: dict):
        # DP-530. In the shape's units from here on; `stated` is the metres
        # the plan asked for, and is what the report records.
        tolerance = self.applied_tolerance(params)
        stated = tolerance * self.unit_factor
        if action == 'cad.analyze':
            census = _analyze(body, tolerance, self.unit_factor)
            return body, {'metrics_before': census, 'metrics_after': census,
                          'entities_touched': 0, **census}
        if action == 'cad.fix_shape':
            from OCC.Core.ShapeFix import ShapeFix_Shape
            fixer = ShapeFix_Shape(body)
            fixer.SetPrecision(tolerance)
            fixer.SetMinTolerance(tolerance / 100)
            fixer.SetMaxTolerance(tolerance * 10)
            fixer.Perform()
            output = fixer.Shape()
            self._history_steps.append(
                ('reshape', fixer.Context(), body, output))
            return output, self._delta(body, output, tolerance, {'precision': stated})
        if action == 'cad.sew':
            from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_Sewing

            def _sew(tol):
                sewing = BRepBuilderAPI_Sewing(tol)
                sewing.Add(body)
                sewing.Perform()
                return sewing, _solid_again(
                    body, sewing.SewedShape(), tol)

            sewing, output = _sew(tolerance)
            delta = self._delta(body, output, tolerance, {'tolerance': stated})
            after_free_edges = delta['metrics_after']['free_edges']
            escalated = False
            # Appendix A §3.2: one bounded, recorded escalation (×5) — only when
            # the plan opts in and the first pass leaves an unresolved opening.
            if params.get('allow_escalation') and after_free_edges > 0:
                escalated_tolerance = tolerance * 5
                sewing2, output2 = _sew(escalated_tolerance)
                delta2 = self._delta(body, output2, escalated_tolerance, {
                    'tolerance': escalated_tolerance * self.unit_factor,
                    'escalated_from': stated})
                if delta2['metrics_after']['free_edges'] < after_free_edges:
                    sewing, output, delta = sewing2, output2, delta2
                    escalated = True
            delta['escalation_attempted'] = bool(
                params.get('allow_escalation') and after_free_edges > 0)
            delta['escalated'] = escalated
            self._history_steps.append(('sewing', sewing, body, output))
            return output, delta
        if action == 'cad.fix_wireframe':
            from OCC.Core.ShapeFix import ShapeFix_Wireframe
            fixer = ShapeFix_Wireframe(body)
            fixer.SetPrecision(tolerance)
            small = bool(fixer.FixSmallEdges())
            gaps = bool(fixer.FixWireGaps())
            output = fixer.Shape()
            self._history_steps.append(
                ('reshape', fixer.Context(), body, output))
            return output, self._delta(body, output, tolerance, {
                'small_edges_fixed': small, 'wire_gaps_fixed': gaps})
        if action == 'cad.remove_small_faces':
            output, step = self._without_small_faces(body, tolerance)
            # DP-8060. The size is said with what it did, and a removal that
            # would cost a part or a wanted boundary is not made.
            kept = ({} if output is not None and output.IsSame(body) else
                    self._too_much(body, output, step, tolerance))
            if kept:
                return body, self._delta(body, body, tolerance, {
                    'tolerance': stated, **kept})
            self._history_steps.append(step)
            return output, self._delta(body, output, tolerance, {'tolerance': stated})
        if action == 'cad.unify_same_domain':
            from OCC.Core.ShapeUpgrade import ShapeUpgrade_UnifySameDomain
            unify = ShapeUpgrade_UnifySameDomain(
                body, bool(params.get('unify_edges', True)),
                bool(params.get('unify_faces', True)), False)
            unify.Build()
            output = unify.Shape()
            self._history_steps.append(
                ('history', unify.History(), body, output))
            return output, self._delta(body, output, tolerance, {'unified': True})
        if action == 'cad.orient_and_solidify':
            from OCC.Core.BRepClass3d import BRepClass3d_SolidClassifier
            from OCC.Core.TopAbs import TopAbs_IN, TopAbs_SHELL, TopAbs_SOLID
            from OCC.Core.TopoDS import topods
            current, solidified = body, False
            if body.ShapeType() == TopAbs_SHELL:
                from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_MakeSolid
                maker = BRepBuilderAPI_MakeSolid(topods.Shell(body))
                if maker.IsDone():
                    current, solidified = maker.Solid(), True
            reversed_body = False
            if current.ShapeType() == TopAbs_SOLID:
                classifier = BRepClass3d_SolidClassifier(current)
                classifier.PerformInfinitePoint(tolerance)
                if classifier.State() == TopAbs_IN:
                    current, reversed_body = current.Reversed(), True
            self._history_steps.append(('kept', None, body, current))
            return current, self._delta(body, current, tolerance, {
                'solidified': solidified, 'reversed': reversed_body,
                'open_shell': current.ShapeType() != TopAbs_SOLID})
        if action in {'cad.retessellate', 'cad.rediagnose'}:
            # These rungs are performed by the store's tessellation/diagnostic boundary.
            census = _analyze(body, tolerance, self.unit_factor)
            return body, {'delegated_to_artifact_store': True,
                          'metrics_before': census, 'metrics_after': census,
                          'entities_touched': 0}
        raise ValueError(f'unsupported CAD healing action: {action}')

    def _too_much(self, body, output, step, tolerance: float) -> dict:
        """Why the small faces of *body* have to stay, or ``{}``.

        ``not_whole`` when the part would no longer be the part it was: a plate
        thinner than the tolerance is left with its two sides and no edge
        between them. ``wanted`` names the boundaries that would go whole,
        ``others`` counts the small faces that stay with them, and ``smaller``
        how many of those a smaller tolerance can take away.
        """
        if not _still_the_part(body, output):
            return {'not_whole': True}
        if not self.wanted:
            return {}
        gone = self._gone_from_root(body, output, step, tolerance)
        missed = self._missed(gone)
        if missed:
            # DP-8115. What else would have gone, and what a smaller
            # tolerance takes away without the wanted ones.
            others = gone.difference(*(self.wanted[name] for name in missed))
            return {'wanted': missed, 'others': len(others), 'smaller': len(
                others & self._gone_at_less(body, tolerance)) if others else 0}
        self._gone |= gone
        return {}

    @staticmethod
    def _without_small_faces(body, tolerance: float) -> tuple:
        """*body* after OCCT took its small faces away, and the repair step."""
        from OCC.Core.ShapeFix import ShapeFix_FixSmallFace
        fixer = ShapeFix_FixSmallFace()
        fixer.Init(body)
        fixer.SetPrecision(tolerance)
        fixer.Perform()
        output = fixer.FixShape()
        return output, ('reshape', fixer.Context(), body, output)

    def _missed(self, gone: set) -> list[str]:
        """The wanted boundaries that would be gone whole with *gone*."""
        return sorted(name for name, numbers in self.wanted.items()
                      if numbers & gone and numbers <= self._gone | gone)

    def _gone_at_less(self, body, tolerance: float) -> set:
        """The faces the largest smaller tolerance that costs no wanted
        boundary takes away; empty when there is none (DP-8115).

        Eight halvings of four decades find it to within four per cent.
        """
        low, high, best = tolerance * 1e-4, tolerance, set()
        for _ in range(8):
            trial = (low * high) ** .5
            output, step = self._without_small_faces(body, trial)
            if output is not None and output.IsSame(body):
                low = trial
                continue
            gone = (self._gone_from_root(body, output, step, trial)
                    if _still_the_part(body, output) else None)
            if gone is None or self._missed(gone):
                high = trial
            else:
                low, best = trial, gone
        return best

    def _gone_from_root(self, body, output, step, tolerance: float) -> set:
        """The faces of the shape as it came that *step* takes away."""
        steps, root = [step], body
        for earlier in reversed(self._history_steps):
            _kind, _history, before, after = earlier
            if not after.IsSame(root):
                break
            steps.insert(0, earlier)
            root = before
        if self._places_in_root is None:
            self._places_in_root = _Places(_faces(self._root))
        faces = _faces(root)
        return {place for index, made in _faces_followed(
            root, output, steps, tolerance).items() if not made
            for place in self._places_in_root.of(faces[index])}

    def small_faces_gone(self, shape, tolerance: float) -> dict:
        """What ``cad.remove_small_faces`` would do to *shape*, tried out.

        DP-8065. ``parts``: for each part that loses faces, their numbers in
        *shape*; ``not_whole``: how many parts keep theirs because they would
        not stay whole. *tolerance* is in metres.
        """
        places = _Places(_faces(shape))
        parts, whole = [], 0
        for body in self.split_bodies(shape):
            trial = OcctHealingBackend(self.unit_factor)
            trial.clone(body)
            output, told = trial.run(
                body, 'cad.remove_small_faces', {'tolerance': tolerance})
            whole += bool(told.get('not_whole'))
            if not trial._history_steps:
                continue
            faces = _faces(body)
            gone = sorted({place for index, made in _faces_followed(
                body, output, trial._history_steps,
                tolerance / self.unit_factor).items() if not made
                for place in places.of(faces[index])})
            if gone:
                parts.append(gone)
        return {'parts': parts, 'not_whole': whole}

    def patch_map(self, before_shape, after_shape, patches: list[dict],
                  working_tolerance: float) -> dict:
        steps = getattr(self, '_history_steps', ())
        # DP-530. The working tolerance is in metres; the shapes are not.
        tolerance = float(working_tolerance) / self.unit_factor
        mapped = (history_patch_map(before_shape, after_shape, patches, steps,
                                    tolerance)
                  if any(kind != 'kept' for kind, *_rest in steps) else
                  carried_patch_map(before_shape, after_shape, patches))
        mapped = mapped or geometric_patch_map(
            before_shape, after_shape, patches, tolerance)
        from .cad_importer import entity_counts, gmsh_numbers, same_entities
        # DP-6994. Where Gmsh counts the healed solid's faces.
        numbers = gmsh_numbers(after_shape)
        # DP-7733. Whether a number picked before still means what it did.
        try:
            entities = {'counts': list(entity_counts(after_shape)),
                        'kept': same_entities(
                            before_shape, after_shape, tolerance)}
        except Exception:  # noqa: BLE001 - OCCT raises many kinds
            _LOG.warning('The entities of the repaired solid could not be '
                         'compared', exc_info=True)
            entities = {'counts': None, 'kept': [False] * 4}
        return {**mapped, 'entities': entities, **({'gmsh_faces': {
            str(face): list(where) for face, where in numbers.items()}}
            if numbers else {})}


#: DP-8060. The share of its size a part may change by when its small faces go.
_SAME_PART = .01


def _still_the_part(before, after) -> bool:
    """Whether *after* is *before* without some small faces of it.

    As many solids, as valid and as closed as they were, and as large.
    """
    from OCC.Core.BRepCheck import BRepCheck_Analyzer
    from OCC.Core.BRepGProp import brepgprop
    from OCC.Core.GProp import GProp_GProps
    from OCC.Core.TopAbs import TopAbs_SOLID
    if after is None or after.IsNull() or not _faces(after):
        return False
    solids = _count(before, TopAbs_SOLID)
    if _count(after, TopAbs_SOLID) != solids:
        return False
    if BRepCheck_Analyzer(before).IsValid() and not BRepCheck_Analyzer(
            after).IsValid():
        return False
    if solids and _open_edges(after) > _open_edges(before):
        return False

    def size(shape) -> float:
        props = GProp_GProps()
        (brepgprop.VolumeProperties if solids else
         brepgprop.SurfaceProperties)(shape, props)
        return abs(float(props.Mass()))

    was = size(before)
    return abs(size(after) - was) <= _SAME_PART * was


def _open_edges(shape) -> int:
    from OCC.Core.TopAbs import TopAbs_EDGE, TopAbs_FACE
    from OCC.Core.TopExp import topexp
    from OCC.Core.TopTools import TopTools_IndexedDataMapOfShapeListOfShape
    faces = TopTools_IndexedDataMapOfShapeListOfShape()
    topexp.MapShapesAndAncestors(shape, TopAbs_EDGE, TopAbs_FACE, faces)
    return sum(faces.FindFromIndex(index).Size() == 1
               for index in range(1, faces.Size() + 1))


def _solid_again(before, sewn, tolerance: float):
    """*sewn* as a solid when *before* was one and its shells are closed.

    DP-6996. Sewing works on faces and gives back shells: a solid part came
    out as a closed shell with no solid in it, which Gmsh has no volume for.
    A part that is not a solid, and one the sewing leaves open, are returned
    as sewn. A solid that holds another volume than the part did is refused,
    so the repair fails in words and the part stays as it was.
    """
    from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_MakeSolid
    from OCC.Core.BRepGProp import brepgprop
    from OCC.Core.GProp import GProp_GProps
    from OCC.Core.TopAbs import TopAbs_SHELL, TopAbs_SOLID
    from OCC.Core.TopExp import TopExp_Explorer
    from OCC.Core.TopoDS import topods

    if before.ShapeType() != TopAbs_SOLID or _count(sewn, TopAbs_SOLID):
        return sewn
    shells = []
    explorer = TopExp_Explorer(sewn, TopAbs_SHELL)
    while explorer.More():
        shells.append(topods.Shell(explorer.Current()))
        explorer.Next()
    if not shells or not all(shell.Closed() for shell in shells):
        return sewn

    def measure(shape, kind) -> float:
        props = GProp_GProps()
        kind(shape, props)
        return float(props.Mass())

    # The largest shell is the outside and the others are the voids in it.
    sized = sorted(((measure(BRepBuilderAPI_MakeSolid(shell).Solid(),
                             brepgprop.VolumeProperties), index)
                    for index, shell in enumerate(shells)),
                   key=lambda item: -abs(item[0]))
    maker = BRepBuilderAPI_MakeSolid()
    for place, (volume, index) in enumerate(sized):
        shell = shells[index]
        inward = volume < 0
        maker.Add(topods.Shell(shell.Reversed())
                  if inward != (place > 0) else shell)
    solid = maker.Solid()
    was = abs(measure(before, brepgprop.VolumeProperties))
    now = measure(solid, brepgprop.VolumeProperties)
    allowed = 1e-6 * was + tolerance * measure(
        before, brepgprop.SurfaceProperties)
    if abs(now - was) > allowed:
        raise ValueError(
            'Sewing left faces that no longer enclose the part, so the part '
            'was kept as it was. Try a smaller tolerance.')
    return solid


def _count(shape, kind) -> int:
    from OCC.Core.TopExp import TopExp_Explorer
    explorer, count = TopExp_Explorer(shape, kind), 0
    while explorer.More():
        count += 1
        explorer.Next()
    return count


def _analyze(shape, tolerance: float, unit_factor: float = 1.0,
             bounds=None) -> dict:
    """Native validity, free-wire, tolerance and small-entity census.

    *tolerance* is in the shape's units, as OCCT takes it. *unit_factor* is
    metres per unit of the shape (DP-530): the tolerances, lengths and areas
    the census reports are converted by it, so a STEP read in millimetres
    reports metres like everything else -- its 1 mm edge had been reported as
    an edge of ``1.0`` under a finding that says it speaks in metres.

    DP-8065. With the *bounds* of the part, in metres, its small faces and
    edges are counted at the tolerance a repair of it works at.
    """
    factor = float(unit_factor or 1.0)
    from OCC.Core.BRep import BRep_Tool
    from OCC.Core.BRepCheck import BRepCheck_Analyzer
    from OCC.Core.BRepGProp import brepgprop
    from OCC.Core.GProp import GProp_GProps
    from OCC.Core.TopoDS import topods
    from OCC.Core.ShapeAnalysis import ShapeAnalysis_FreeBounds, ShapeAnalysis_ShapeTolerance
    from OCC.Core.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_SHAPE, TopAbs_WIRE
    from OCC.Core.TopExp import TopExp_Explorer
    from OCC.Core.TopTools import TopTools_IndexedDataMapOfShapeListOfShape
    from OCC.Core.TopExp import topexp
    free = ShapeAnalysis_FreeBounds(shape, tolerance, False, False)
    census = ShapeAnalysis_ShapeTolerance()
    census.Tolerance(shape, TopAbs_SHAPE)
    average = float(census.GlobalTolerance(0)) * factor
    small = tolerance
    if bounds:
        from ..repair_plan import working_tolerance
        small = working_tolerance({'avg': average}, bounds) / factor
    face_areas, edge_lengths, small_faces = [], [], 0
    for kind, values, measure in (
            (TopAbs_FACE, face_areas, brepgprop.SurfaceProperties),
            (TopAbs_EDGE, edge_lengths, brepgprop.LinearProperties)):
        explorer = TopExp_Explorer(shape, kind)
        while explorer.More():
            # DP-7720. The point at each pole of a sphere or a cone is stored
            # as an edge with no length: it is no small edge of the part.
            if (kind == TopAbs_EDGE and BRep_Tool.Degenerated(
                    topods.Edge(explorer.Current()))):
                explorer.Next()
                continue
            props = GProp_GProps()
            measure(explorer.Current(), props)
            values.append(float(props.Mass()))
            if kind == TopAbs_FACE:
                # DP-8065. A long strip is small too: twice its area over the
                # length of its edges is how wide it is.
                rim = GProp_GProps()
                brepgprop.LinearProperties(explorer.Current(), rim)
                small_faces += (values[-1] < (4 * small) ** 2
                                or 2 * values[-1] < small * rim.Mass())
            explorer.Next()
    edge_faces = TopTools_IndexedDataMapOfShapeListOfShape()
    topexp.MapShapesAndAncestors(shape, TopAbs_EDGE, TopAbs_FACE, edge_faces)
    free_edges = sum(edge_faces.FindFromIndex(index).Size() == 1
                     for index in range(1, edge_faces.Size() + 1))
    nonmanifold_edges = sum(edge_faces.FindFromIndex(index).Size() > 2
                            for index in range(1, edge_faces.Size() + 1))
    return {
        'valid': bool(BRepCheck_Analyzer(shape).IsValid()),
        'free_closed_wires': _count(free.GetClosedWires(), TopAbs_WIRE),
        'free_open_wires': _count(free.GetOpenWires(), TopAbs_WIRE),
        'free_edges': free_edges,
        'nonmanifold_edges': nonmanifold_edges,
        'tolerance_census': {
            'min': float(census.GlobalTolerance(-1)) * factor,
            'avg': average,
            'max': float(census.GlobalTolerance(1)) * factor},
        'faces': len(face_areas), 'edges': len(edge_lengths),
        'small_faces': small_faces,
        'small_edges': sum(length < 2 * small for length in edge_lengths),
        'small_size': small * factor,
        'face_area_min': (min(face_areas) * factor * factor
                          if face_areas else None),
        'edge_length_min': (min(edge_lengths) * factor
                            if edge_lengths else None),
    }


def _census_delta(before_shape, after_shape, tolerance: float, metrics: dict,
                  *, unit_factor: float = 1.0) -> dict:
    before = _analyze(before_shape, tolerance, unit_factor)
    after = _analyze(after_shape, tolerance, unit_factor)
    touched = (abs(after['faces'] - before['faces']) +
               abs(after['edges'] - before['edges']) +
               abs(after['free_edges'] - before['free_edges']) +
               abs(after['free_open_wires'] - before['free_open_wires']) +
               abs(after['free_closed_wires'] - before['free_closed_wires']))
    return {**metrics, 'metrics_before': before, 'metrics_after': after,
            'entities_touched': touched}


def geometric_patch_map(before_shape, after_shape, patches: list[dict],
                        working_tolerance: float) -> dict:
    """Strict geometric face lineage including bounded split/merge detection.

    This is deliberately conservative: a relation is emitted only when surface
    type, normal/plane, total area and area-weighted centroid all agree.  Any
    ambiguity remains lost/created instead of silently changing patch identity.
    """
    return _match_signatures(
        _face_signatures(before_shape), _face_signatures(after_shape),
        patches, working_tolerance)


def _match_signatures(before: list[dict], after: list[dict],
                      patches: list[dict], working_tolerance: float) -> dict:
    tolerance = max(4 * float(working_tolerance), 1e-12)
    unused_old, unused_new = set(range(len(before))), set(range(len(after)))
    preserved, split, merged = [], [], []

    # One-to-one matches are resolved first and must be unique in both directions.
    forward = {old_id: [new_id for new_id in unused_new
                        if _same_face(before[old_id], after[new_id], tolerance)]
               for old_id in unused_old}
    reverse = {new_id: [old_id for old_id in unused_old
                        if _same_face(before[old_id], after[new_id], tolerance)]
               for new_id in unused_new}
    for old_id, candidates in forward.items():
        if len(candidates) != 1 or len(reverse[candidates[0]]) != 1:
            continue
        patch_uuid = _patch_uuid(patches, old_id)
        if patch_uuid:
            new_id = candidates[0]
            preserved.append({'patch_uuid': patch_uuid, 'new_face_ids': [new_id]})
            unused_old.discard(old_id)
            unused_new.discard(new_id)

    # Many old co-domain fragments becoming one new face (unify-same-domain).
    for new_id in tuple(sorted(unused_new)):
        group = [old_id for old_id in sorted(unused_old)
                 if _same_domain(before[old_id], after[new_id], tolerance)]
        if len(group) < 2 or not _same_aggregate(
                [before[index] for index in group], after[new_id], tolerance):
            continue
        uuids = [value for value in (_patch_uuid(patches, index) for index in group)
                 if value]
        if len(uuids) != len(group):
            continue
        merged.append({'patch_uuids': uuids, 'new_face_id': new_id,
                       'kept': uuids[0]})
        unused_old.difference_update(group)
        unused_new.remove(new_id)

    # One old face becoming several co-domain fragments.
    for old_id in tuple(sorted(unused_old)):
        group = [new_id for new_id in sorted(unused_new)
                 if _same_domain(before[old_id], after[new_id], tolerance)]
        if len(group) < 2 or not _same_aggregate(
                [after[index] for index in group], before[old_id], tolerance):
            continue
        patch_uuid = _patch_uuid(patches, old_id)
        if not patch_uuid:
            continue
        split.append({'patch_uuid': patch_uuid, 'new_face_ids': group})
        unused_old.remove(old_id)
        unused_new.difference_update(group)

    lost = [{'patch_uuid': patch_uuid,
             'reason': 'no unique geometric face match'}
            for old_id in sorted(unused_old)
            if (patch_uuid := _patch_uuid(patches, old_id))]
    created = [{'new_face_id': index, 'assigned_patch': f'repair_fill_{number + 1}'}
               for number, index in enumerate(sorted(unused_new))]
    return {'preserved': preserved, 'split': split, 'merged': merged, 'lost': lost,
            'created': created, 'unmapped_triangles': 0,
            'method': 'geometric_match'}


def carried_patch_map(before_shape, after_shape,
                      patches: list[dict]) -> dict | None:
    """DP-6854. The map when no rung replaced a face, as a re-tessellation.

    Every face is still itself, though not always at its old position: the
    healed bodies are put back together solids first. ``None`` when a face is
    not found, for the geometric match to answer.
    """
    final_faces = _faces(after_shape)
    places = _Places(final_faces)
    free = dict.fromkeys(range(len(final_faces)))
    preserved = []
    for old_id, face in enumerate(_faces(before_shape)):
        new_id = next((index for index in places.of(face)
                       if index in free), None)
        if new_id is None:
            return None
        del free[new_id]
        patch_uuid = _patch_uuid(patches, old_id)
        if patch_uuid:
            preserved.append({'patch_uuid': patch_uuid,
                              'new_face_ids': [new_id]})
    return {'preserved': preserved, 'split': [], 'merged': [], 'lost': [],
            'created': [{'new_face_id': index,
                         'assigned_patch': f'repair_fill_{number + 1}'}
                        for number, index in enumerate(free)],
            'unmapped_triangles': 0, 'method': 'topology_preserved'}


class _Places:
    """Where each shape stands in a list, by OCCT's ``IsSame``."""

    def __init__(self, faces):
        self._faces: list = []
        self._table: dict = {}
        for face in faces:
            self.add(face)

    def add(self, face) -> None:
        self._table.setdefault(self._key(face), []).append(len(self._faces))
        self._faces.append(face)

    @staticmethod
    def _key(face):
        from OCC.Core.TopoDS import TopoDS_Shape
        # The hash and ``IsSame`` both leave the orientation out.
        return hash(face) if isinstance(face, TopoDS_Shape) else None

    def of(self, face) -> list[int]:
        return [index for index in self._table.get(self._key(face), ())
                if self._faces[index].IsSame(face)]


def _is_face(shape) -> bool:
    from OCC.Core.TopAbs import TopAbs_FACE
    from OCC.Core.TopoDS import TopoDS_Shape
    return not isinstance(shape, TopoDS_Shape) or (
        shape.ShapeType() == TopAbs_FACE)


def _made_of(kind: str, history, face) -> list | None:
    """What one repair made of *face*: faces, or ``None`` when it took it away.

    OCCT answers a face that is gone with a null shape, and Python gets a null
    shape as ``None``.
    """
    if kind == 'reshape' and history is not None:
        # DP-8047. `Apply` follows every replacement to its end. `Value` gives
        # the first one only, which a later part of the same repair replaced
        # again, and it was in no list of the repaired faces.
        values = [history.Apply(face)]
    elif kind == 'sewing' and history.IsModifiedSubShape(face):
        values = [history.ModifiedSubShape(face)]
    elif kind == 'make_shape':
        values = list(history.Modified(face)) or [
            history.ModifiedShape(face)]
    elif kind == 'history' and history is not None:
        if history.IsRemoved(face):
            return None
        values = [*history.Modified(face), *history.Generated(face)] or [face]
    else:
        return [face]
    made = [piece for value in values
            if value is not None and not value.IsNull()
            for piece in (_faces(value) or [value]) if _is_face(piece)]
    return made or None


def _in_the_repaired_body(made: dict, after, tolerance) -> dict:
    """*made* (``{listing: faces}``) with every face as *after* holds it.

    OCCT makes a second copy of a face whose edges a repair changed when it is
    asked for that face alone, so the answer is the same face and not the same
    object. What is not in *after* itself takes the free face that lies where
    it does; one that has none stays as it was, for the end to judge.
    """
    held = _faces(after)
    places = _Places(held)
    taken, copies = set(), []
    for listing, faces in made.items():
        for place, face in enumerate(faces):
            found = places.of(face)
            taken.update(found)
            if not found:
                copies.append((listing, place, face))
    if not copies:
        return made
    free = [index for index in range(len(held)) if index not in taken]
    if not free:
        return made
    asked = _signatures([face for _listing, _place, face in copies])
    offered = _signatures([held[index] for index in free])
    near = sorted(
        (math.dist(one['centroid'], other['centroid'])
         + math.sqrt(abs(one['area'] - other['area'])), left, right)
        for left, one in enumerate(asked)
        for right, other in enumerate(offered)
        if _same_face(one, other, max(4 * float(tolerance), 1e-7)))
    out = {listing: list(faces) for listing, faces in made.items()}
    done, used = set(), set()
    for _distance, left, right in near:
        if left in done or right in used:
            continue
        done.add(left)
        used.add(right)
        listing, place, _face = copies[left]
        out[listing][place] = held[free[right]]
    return out


def _bodies_in(shape) -> list:
    """*shape* and what stands directly in it."""
    from OCC.Core.TopoDS import TopoDS_Iterator, TopoDS_Shape
    if not isinstance(shape, TopoDS_Shape):
        return [shape]
    bodies, iterator = [shape], TopoDS_Iterator(shape)
    while iterator.More():
        bodies.append(iterator.Value())
        iterator.Next()
    return bodies


def _faces_followed(before_shape, after_shape, history_steps,
                    tolerance) -> dict:
    """``{old listing: faces, or None for a face a repair took away}``.

    DP-8047. Each body is repaired on its own, and a face two bodies share is
    listed once in each, so a listing goes only through the repairs of its own
    body. A body whose repair failed or was stopped is in the result as it was
    before that repair, and its faces are taken from there.
    """
    original = _faces(before_shape)
    places = _Places(original)
    owned: set[int] = set()
    chains: list[list[tuple]] = []      # [(body, {listing: faces})] by body
    # Every body a repair gave out, and the chain it belongs to.
    given, giver = _Places([]), []

    def chain_of(body):
        if body is None:
            if chains:
                return chains[0]
        else:
            for place in reversed(given.of(body)):
                if giver[place][-1][0].IsSame(body):
                    return giver[place]
        listings = []
        for face in ([] if body is None else _faces(body)):
            free = [index for index in places.of(face) if index not in owned]
            if free:
                owned.add(free[0])
                listings.append(free[0])
        if body is None:
            listings = list(range(len(original)))
        chains.append([(body, {index: [original[index]]
                               for index in listings})])
        return chains[-1]

    for kind, history, *around in history_steps:
        body, output = around or (None, None)
        chain = chain_of(body)
        made = {}
        for listing, faces in chain[-1][1].items():
            following = None
            for face in faces or ():
                try:
                    pieces = _made_of(kind, history, face)
                except RuntimeError:
                    # OCCT's own refusal. The face is looked for where it lay.
                    _LOG.warning('OCCT could not say what a repair (%s) made '
                                 'of face %d', kind, listing, exc_info=True)
                    pieces = [face]
                if pieces:
                    following = [*(following or ()), *pieces]
            made[listing] = following
        if output is not None:
            kept = {key: faces for key, faces in made.items() if faces}
            made.update(_in_the_repaired_body(kept, output, tolerance))
        chain.append((output, made))
        if output is not None:
            given.add(output)
            giver.append(chain)

    result = {index: [face] for index, face in enumerate(original)}
    present = _Places(_bodies_in(after_shape))
    for chain in chains:
        states = [state for body, state in chain if body is not None
                  and present.of(body)]
        result.update(states[-1] if states else chain[-1][1])
    return result


def history_patch_map(before_shape, after_shape, patches: list[dict],
                      history_steps, tolerance: float = 0.0) -> dict | None:
    """Compose OCCT reshape/sewing/history relations across healing rungs.

    A face the relations do not lead to is matched by its geometry with what
    they left over; it used to make every face go that way, and the faces two
    touching parts share cannot be told apart by geometry (DP-8047). ``None``
    when the relations lead to no face at all.
    """
    if not history_steps:
        return None
    final_faces = _faces(after_shape)
    places = _Places(final_faces)
    followed = _faces_followed(before_shape, after_shape, history_steps,
                               tolerance)
    relations = {old_id: sorted({index for face in faces or ()
                                 for index in places.of(face)})
                 for old_id, faces in followed.items()}
    adrift = [old_id for old_id, faces in followed.items()
              if faces and not relations[old_id]]
    if len(adrift) == len(followed):
        return None  # no history to go by: use the strict geometric match

    by_final = {}
    for old_id, final_ids in relations.items():
        for final_id in final_ids:
            by_final.setdefault(final_id, []).append(old_id)
    preserved, split, merged, lost = [], [], [], []
    consumed_old, consumed_new = set(), set()
    # DP-6993. A face two solids share stands twice in the walk, once in each
    # solid, and each listing has a patch of its own. It is one face before
    # and after, so every old listing leads to every new one: they are the
    # same listings, not patches that became one.
    listings = {}
    for final_id, old_ids in sorted(by_final.items()):
        listings.setdefault(tuple(old_ids), []).append(final_id)
    for old_ids, final_ids in listings.items():
        if len(old_ids) < 2 or len(final_ids) != len(old_ids):
            continue
        for old_id, final_id in zip(old_ids, final_ids):
            patch_uuid = _patch_uuid(patches, old_id)
            if patch_uuid:
                preserved.append({'patch_uuid': patch_uuid,
                                  'new_face_ids': [final_id]})
                consumed_new.add(final_id)
            consumed_old.add(old_id)
            by_final.pop(final_id)
    for final_id, old_ids in sorted(by_final.items()):
        if len(old_ids) < 2:
            continue
        uuids = [_patch_uuid(patches, index) for index in old_ids]
        if all(uuids):
            merged.append({'patch_uuids': uuids, 'new_face_id': final_id,
                           'kept': uuids[0]})
            consumed_old.update(old_ids)
            consumed_new.add(final_id)
    for old_id, final_ids in relations.items():
        if old_id in consumed_old:
            continue
        patch_uuid = _patch_uuid(patches, old_id)
        if not patch_uuid:
            continue
        if len(final_ids) == 1:
            preserved.append({'patch_uuid': patch_uuid, 'new_face_ids': final_ids})
            consumed_new.update(final_ids)
        elif len(final_ids) > 1:
            split.append({'patch_uuid': patch_uuid, 'new_face_ids': final_ids})
            consumed_new.update(final_ids)
        elif old_id not in adrift:
            lost.append({'patch_uuid': patch_uuid, 'reason': 'removed by OCCT history'})
    if adrift:
        free = sorted(set(range(len(final_faces))) - consumed_new)
        rest = _match_signatures(
            _signatures([followed[old_id][0] for old_id in adrift]),
            _signatures([final_faces[index] for index in free]),
            [{'patch_uuid': _patch_uuid(patches, old_id)}
             for old_id in adrift], tolerance)
        for item in (*rest['preserved'], *rest['split']):
            item['new_face_ids'] = [free[index]
                                    for index in item['new_face_ids']]
            consumed_new.update(item['new_face_ids'])
        for item in rest['merged']:
            item['new_face_id'] = free[item['new_face_id']]
            consumed_new.add(item['new_face_id'])
        preserved += rest['preserved']
        split += rest['split']
        merged += rest['merged']
        lost += rest['lost']
    created = [{'new_face_id': final_id,
                'assigned_patch': f'repair_fill_{number + 1}'}
               for number, final_id in enumerate(
                   sorted(set(range(len(final_faces))) - consumed_new))]
    return {'preserved': preserved, 'split': split, 'merged': merged,
            'lost': lost, 'created': created, 'unmapped_triangles': 0,
            'method': 'occt_history'}


def _faces(shape):
    from OCC.Core.TopAbs import TopAbs_FACE
    from OCC.Core.TopExp import TopExp_Explorer
    result, explorer = [], TopExp_Explorer(shape, TopAbs_FACE)
    while explorer.More():
        result.append(explorer.Current())
        explorer.Next()
    return result


def _patch_uuid(patches: list[dict], index: int):
    return patches[index].get('patch_uuid') if index < len(patches) else None


def _same_normal(left: dict, right: dict) -> bool:
    if left.get('normal') is None or right.get('normal') is None:
        return True
    dot = abs(sum(a * b for a, b in zip(left['normal'], right['normal'])))
    return dot >= math.cos(math.radians(5))


def _same_domain(left: dict, right: dict, tolerance: float) -> bool:
    if left['surface_type'] != right['surface_type'] or not _same_normal(left, right):
        return False
    # Plane offset prevents unrelated parallel walls from being grouped.
    if left.get('plane_offset') is not None and right.get('plane_offset') is not None:
        if abs(left['plane_offset'] - right['plane_offset']) > tolerance:
            return False
    return True


def _same_face(left: dict, right: dict, tolerance: float) -> bool:
    return (_same_domain(left, right, tolerance)
            and abs(right['area'] - left['area']) / max(left['area'], 1e-30) <= .02
            and math.dist(right['centroid'], left['centroid']) <= tolerance)


def _same_aggregate(parts: list[dict], whole: dict, tolerance: float) -> bool:
    area = sum(item['area'] for item in parts)
    if abs(area - whole['area']) / max(whole['area'], 1e-30) > .02 or area <= 0:
        return False
    centroid = tuple(sum(item['centroid'][axis] * item['area'] for item in parts) / area
                     for axis in range(3))
    return math.dist(centroid, whole['centroid']) <= tolerance


def _face_signatures(shape):
    return _signatures(_faces(shape))


def _signatures(faces):
    from OCC.Core.BRepAdaptor import BRepAdaptor_Surface
    from OCC.Core.BRepGProp import brepgprop
    from OCC.Core.GProp import GProp_GProps
    signatures = []
    for face in faces:
        props = GProp_GProps()
        brepgprop.SurfaceProperties(face, props)
        center = props.CentreOfMass()
        adaptor = BRepAdaptor_Surface(face)
        normal = None
        try:
            from OCC.Core.gp import gp_Pnt, gp_Vec
            point, du, dv = gp_Pnt(), gp_Vec(), gp_Vec()
            u = (adaptor.FirstUParameter() + adaptor.LastUParameter()) / 2
            v = (adaptor.FirstVParameter() + adaptor.LastVParameter()) / 2
            adaptor.D1(u, v, point, du, dv)
            cross = du.Crossed(dv)
            if cross.Magnitude() > 1e-15:
                cross.Normalize()
                values = [cross.X(), cross.Y(), cross.Z()]
                # Canonical direction makes reversed topology compare equally.
                dominant = max(range(3), key=lambda index: abs(values[index]))
                if values[dominant] < 0:
                    values = [-value for value in values]
                normal = tuple(values)
        except RuntimeError:
            _LOG.debug('OCCT gave no normal for a face', exc_info=True)
        centroid = (center.X(), center.Y(), center.Z())
        signatures.append({'area': float(props.Mass()), 'centroid': centroid,
                           'surface_type': int(adaptor.GetType()), 'normal': normal,
                           'plane_offset': (sum(a * b for a, b in zip(normal, centroid))
                                            if normal is not None and int(adaptor.GetType()) == 0
                                            else None)})
    return signatures
