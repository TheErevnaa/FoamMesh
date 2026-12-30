"""Boundary-layer derivation.

Measured in WP0, and the reason this module has the shape it does:

* ``geo.extrudeBoundaryLayer`` grows real prisms off OCC-imported CAD, but only
  when the imported solid is removed first and the core volume is rebuilt from
  the layer's inner surfaces. Skip that and the tet mesh is bit-identical to
  the unlayered one with the prisms stacked on top -- 8.75% too much volume,
  no inverted cells, and every quality metric looking healthy.
* R118. The extrusion **can** be restricted to selected patches, but only if
  the surfaces left out are rebuilt. The earlier audit
  (``plans/evidence/plan22-audit/per-patch-layers.txt``) concluded otherwise
  because every closure it tried -- ``tops_only``, ``tops_plus_remaining``,
  ``tops_plus_laterals_plus_remaining``, ``free_boundary``, keeping the
  original volume -- reused the *original* un-extruded cap, which lies in the
  same plane as the extrusion's own lateral faces and double-covers it; the
  result was 8022 prisms, zero tets, 9.3% of the analytic volume. MEASURED
  live on Gmsh 4.15.2 with a 0.1x0.1x0.6 m duct (0.006 m3): every surface
  extruded gives 13891 tets + 17888 prisms with **392 prisms rooted on the
  inlet and outlet planes**; walls only, with each skipped cap deleted and
  rebuilt from the extrusion's inner rim, gives 13911 tets + 16320 prisms,
  the same 0.006 m3, and **zero prisms on the caps**. The discrete/STL path
  measures the same way (14199 tets + 16712 prisms, 0 cap prisms).
* Multi-volume assemblies get no layers at all. The layer is carved out of a
  single core volume, so a shared interface leaves neither side closed --
  ``runner_v1`` refuses outright rather than producing a shell.
* Thicknesses are cumulative, and their sign is a direction along the surface
  normal rather than a direction in the domain. On the outermost shell
  **negative** grows inward, into the fluid; positive inverted ten prisms on
  the elbow.
* DP-55. That sign is per shell, not per run. Each shell's normals face away
  from its own interior, so on an obstacle standing inside the domain the
  fluid is at *+n* and the same negative heights grow the layer into the
  solid. MEASURED on ``box_with_obstacle_two_files``: 2082 open cells, 2082
  wrongly oriented face pyramids, 2082 concave cells, four failed checkMesh
  checks, and 63.156 m3 of fluid where the analytic answer is 63.000 -- the
  shell around the obstacle covered twice over. ``runner_v1`` therefore grows
  each base along the direction that leaves the fluid: off the shell topology
  where it ran, which already records which shells are voids and which way
  each is wound, and off bounding-box containment on the CAD route, where
  nothing is meshed yet. Each direction group is extruded in its own call.

Growing prisms on an inlet or an outlet is wrong for every flow case, so the
scope is a real control: name the patches that get layers and the rest keep
their plain faces.
"""

from __future__ import annotations

from dataclasses import dataclass
import json

from .layer_targets import (
    MODE_ALL_WALLS,
    MODE_SELECTED,
    normalise_mode,
)

CALCULATION_VERSION = 'gmsh.layers.v1'

#: What an empty selection used to mean. Kept because cases written before
#: Plan 33 recorded it, and the adoption pass reads it; no derivation writes
#: it any more.
SCOPE = 'all_boundary_surfaces'

#: R118. Layers grow only on the patches the plan names; every other surface
#: is rebuilt flat off the extrusion's inner rim so the core volume closes.
SCOPE_SELECTED = 'selected_patches'

#: Plan 33 section 1.1. Layers grow on every boundary the shared rule calls a
#: wall, resolved against the geometry the run imports rather than against a
#: list saved when the case was last edited.
SCOPE_WALLS = 'eligible_walls'


class LayerError(ValueError):
    pass


@dataclass(frozen=True)
class BoundaryLayers:
    enabled: bool
    mode: str
    layer_count: int
    first_height: float
    ratio: float
    total_thickness: float
    quads: bool
    #: Cumulative depths handed to Gmsh, already negated to grow inward.
    cumulative_heights: tuple[float, ...] = ()
    #: R118. Patch names that get layers. Under ``selected`` this is the
    #: whole of the answer, empty included: growing on nothing is a state a
    #: user can ask for, and it is not the same as growing on everything.
    patches: tuple[str, ...] = ()
    #: Plan 33 section 1.1. ``selected`` or ``all_eligible_walls``. The
    #: second is resolved by the run against the surfaces it imported, so a
    #: case that gains a wall gains a layer with nobody editing a list.
    patch_mode: str = MODE_SELECTED
    scope: str = SCOPE_SELECTED
    warnings: tuple[str, ...] = ()
    calculation_version: str = CALCULATION_VERSION
    #: Plan 41 GN10 (M-34). Elements each layer is split into; the heights
    #: above stay the layer boundaries, the elements divide each of them.
    elements_per_layer: int = 1
    #: Plan 41 GN10 (M-34). One stack per named patch, each with its own
    #: count, first height, ratio, total, elements per layer and quads. A
    #: patch with no row keeps the stack above.
    stacks: tuple[dict, ...] = ()

    def stack_for(self, patch: str) -> dict | None:
        for stack in self.stacks:
            if stack['patch'] == patch:
                return stack
        return None

    def named_as_imported(self, names: dict) -> 'BoundaryLayers':
        """This plan with each patch named as the run imports it.

        DP-6472. *names* maps a name the window shows (the geometry tree's
        ``left_surface``) to the name the job imports that surface under
        (``left``). A name not in it is kept as given, so a name nothing
        stands for still reaches the runner and is refused there with the
        list of what was imported. Order is kept; a surface named twice, once
        each way, is one patch.
        """
        if not names:
            return self
        patches, seen = [], set()
        for name in self.patches:
            name = names.get(name, name)
            if name not in seen:
                seen.add(name)
                patches.append(name)
        stacks, held = [], set()
        for stack in self.stacks:
            patch = names.get(stack['patch'], stack['patch'])
            if patch in held:
                continue
            held.add(patch)
            stacks.append({**stack, 'patch': patch})
        from dataclasses import replace

        return replace(self, patches=tuple(patches), stacks=tuple(stacks))

    def to_dict(self) -> dict:
        # The GN10 keys only when the job uses them: a job with one element
        # per layer and no per-patch stack is the job it was before GN10, and
        # keeps the digest that keys its mesh cache (the runner reads both
        # with these defaults).
        gn10 = ({'elementsPerLayer': self.elements_per_layer,
                 'stacks': [dict(stack) for stack in self.stacks]}
                if self.elements_per_layer != 1 or self.stacks else {})
        return {
            **gn10,
            'enabled': self.enabled,
            'mode': self.mode,
            'layerCount': self.layer_count,
            'firstHeight': self.first_height,
            'ratio': self.ratio,
            'totalThickness': self.total_thickness,
            'quads': self.quads,
            'cumulativeHeights': list(self.cumulative_heights),
            'patches': list(self.patches),
            'patchMode': self.patch_mode,
            'scope': self.scope,
            'warnings': list(self.warnings),
            'calculation_version': self.calculation_version,
        }


def _enum_value(value, default=''):
    if value is None:
        return default
    token = str(getattr(value, 'value', value))
    return token.split('.')[-1].lower()


def _patch_names(value) -> tuple[str, ...]:
    """R118. The patch selection, however the store happens to hold it.

    The GUI writes a comma-separated string because that is what the schema
    field is; the facade and the tests pass a list. Both mean the same thing,
    and order is kept so the run manifest reads the way the user picked.
    """
    if value is None:
        return ()
    if isinstance(value, str):
        candidates = value.replace('\n', ',').split(',')
    else:
        candidates = list(value)
    names, seen = [], set()
    for candidate in candidates:
        name = str(candidate).strip()
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    return tuple(names)


def _patch_mode(values, *, enabled, patches) -> str:
    """Which spelling of the selection this plan carries.

    A case saved before the choice existed carries none, and the reading it
    gets is the one the migration gives it: layers on with nothing named used
    to grow on every boundary, so it becomes an explicit request for every
    eligible wall rather than a silent request for nothing.
    """
    stored = normalise_mode(values.get('patchMode'))
    if stored:
        return stored
    if enabled and not patches:
        return MODE_ALL_WALLS
    return MODE_SELECTED


def _elements(value, owner: str) -> int:
    """Elements each layer is divided into (``extrudeBoundaryLayer``'s
    ``numElements``): a whole number, 1 or more."""
    if value in (None, ''):
        return 1
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise LayerError(
            f'{owner}: elements per layer needs a whole number, '
            f'not {value!r}') from None
    if number != int(number) or number < 1:
        raise LayerError(
            f'{owner}: elements per layer is a whole number of 1 or more, '
            f'not {value!r}')
    return int(number)


def _stack_numbers(mode, count, ratio, first, total, owner):
    """First height, ratio and the cumulative heights of one stack."""
    if count < 1:
        raise LayerError(f'{owner} needs at least one layer')
    if ratio < 1.0:
        raise LayerError(
            f'{owner}: growth ratio {ratio} would shrink each layer; '
            'it must be >= 1')
    if mode == 'first_and_ratio':
        if first <= 0:
            raise LayerError(f'{owner}: first layer height must be positive')
    elif mode == 'total_and_count':
        if total <= 0:
            raise LayerError(f'{owner}: total thickness must be positive')
        # Invert the geometric series to recover the first height.
        if abs(ratio - 1.0) < 1e-12:
            first = total / count
        else:
            first = total * (ratio - 1.0) / (ratio ** count - 1.0)
    else:
        raise LayerError(f'{owner}: unknown boundary-layer mode: {mode!r}')
    heights, running, step = [], 0.0, first
    for _ in range(count):
        running += step
        heights.append(running)
        step *= ratio
    return first, ratio, heights


def stacks_from_text(text) -> list[dict]:
    """The per-patch stack rows however the store holds them (JSON text or a
    list); an empty store has none."""
    text = getattr(text, 'value', text)
    if isinstance(text, (list, tuple)):
        data = list(text)
    else:
        text = str(text or '').strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except ValueError as error:
            raise LayerError(
                f'the stored layer stacks are not valid JSON: {error}'
            ) from None
        if isinstance(data, dict):
            data = data.get('rows', [])
    if not isinstance(data, list):
        raise LayerError('the stored layer stacks are not a list of rows')
    return [dict(item) for item in data if isinstance(item, dict)]


def stacks_to_text(rows) -> str:
    rows = [dict(item) for item in (rows or ())]
    return json.dumps(rows, separators=(',', ':'), sort_keys=True) if rows else ''


#: DP-8903. What a row of the layer stacks holds.
STACK_KEYS = ('patch', 'enabled', 'mode', 'layerCount', 'firstHeight',
              'ratio', 'totalThickness', 'elementsPerLayer', 'quads')


def _derive_stacks(value, inherited: dict, warnings: list,
                   target_size) -> tuple[dict, ...]:
    """One stack per named patch; what a row leaves out is the global's."""
    out: list[dict] = []
    seen: set[str] = set()
    for index, row in enumerate(stacks_from_text(value), start=1):
        patch = str(row.get('patch') or '').strip()
        if not patch:
            raise LayerError(
                f'layer stack {index}: name the patch it grows on')
        owner = f'the layer stack on {patch!r}'
        for name in row:
            if name not in STACK_KEYS:
                raise LayerError(f'{owner} has no setting {name!r}; the '
                                 'settings are ' + ', '.join(STACK_KEYS))
        if not bool(row.get('enabled', True)):
            continue
        key = ''.join(c for c in patch.lower() if c.isalnum())
        if key in seen:
            raise LayerError(f'{owner}: two rows name that patch; a patch '
                             'grows one stack')
        seen.add(key)
        mode = _enum_value(row.get('mode'), inherited['mode'])
        # DP-9255. A first height typed on a row holds: under the page's
        # Total and count, which works it out, the row was dropping it.
        if (mode == 'total_and_count' and row.get('mode') in (None, '')
                and row.get('firstHeight') not in (None, '')
                and row.get('totalThickness') in (None, '')):
            mode = 'first_and_ratio'

        def number(name, kind=float):
            raw = row.get(name)
            if raw in (None, ''):
                return inherited[name]
            try:
                return kind(raw)
            except (TypeError, ValueError):
                raise LayerError(
                    f'{owner}: {name} needs a number, not {raw!r}') from None

        count = int(number('layerCount', float))
        ratio = number('ratio')
        first = number('firstHeight')
        total = number('totalThickness')
        elements = _elements(row.get('elementsPerLayer',
                                     inherited['elementsPerLayer']), owner)
        first, ratio, heights = _stack_numbers(
            mode, count, ratio, first, total, owner)
        if target_size and heights[-1] > target_size * 2.0:
            warnings.append(
                f'{owner} is {heights[-1]:.6g} m deep against a target '
                f'element size of {target_size:.6g} m; the core mesh may be '
                'crowded out')
        quads = row.get('quads')
        out.append({
            'patch': patch, 'mode': mode, 'layerCount': count,
            'firstHeight': first, 'ratio': ratio,
            'totalThickness': heights[-1], 'elementsPerLayer': elements,
            'quads': inherited['quads'] if quads in (None, '')
            else bool(quads),
            'cumulativeHeights': [-value for value in heights]})
    return tuple(out)


def derive_boundary_layers(values: dict, *, target_size: float | None = None,
                           first_default: float | None = None
                           ) -> BoundaryLayers:
    """Turn persisted layer values into the stack the runner will extrude."""
    values = dict(values or {})
    mode = _enum_value(values.get('mode'), 'first_and_ratio')
    enabled = bool(values.get('enabled', False)) and mode != 'none'
    warnings: list[str] = []

    patches = _patch_names(values.get('patches'))
    patch_mode = _patch_mode(values, enabled=enabled, patches=patches)
    count = int(values.get('layerCount', 3) or 0)
    ratio = float(values.get('ratio', 1.2) or 1.0)
    # Plan 40 UXA1: unset means the Mesh size choice's first layer; 0.0006 is
    # the figure a case saved before the choice ran on.
    first = values.get('firstHeight')
    if first in (None, ''):
        first = first_default if first_default else 0.0006
    first = float(first or 0.0)
    values['firstHeight'] = first
    total = float(values.get('totalThickness', 0.0) or 0.0)

    if not enabled:
        return BoundaryLayers(
            enabled=False, mode='none', layer_count=0, first_height=0.0,
            ratio=1.0, total_thickness=0.0, patch_mode=patch_mode,
            quads=bool(values.get('quads', True)))

    elements = _elements(values.get('elementsPerLayer'), 'the stack')
    first, ratio, heights = _stack_numbers(
        mode, count, ratio, first, total, 'a boundary layer')
    total_actual = heights[-1]

    if target_size and total_actual > target_size * 2.0:
        warnings.append(
            f'the layer stack is {total_actual:.6g} m deep against a target '
            f'element size of {target_size:.6g} m; the core mesh may be '
            'crowded out')

    return BoundaryLayers(
        enabled=True, mode=mode, layer_count=count, first_height=first,
        ratio=ratio, total_thickness=total_actual,
        quads=bool(values.get('quads', True)),
        # Negative grows into the volume. Positive inverts cells.
        cumulative_heights=tuple(-value for value in heights),
        # Plan 33 section 1.1. Naming no patch is an answer, not a blank.
        patches=patches,
        patch_mode=patch_mode,
        scope=(SCOPE_WALLS if patch_mode == MODE_ALL_WALLS
               else SCOPE_SELECTED),
        warnings=tuple(warnings),
        elements_per_layer=elements,
        stacks=_derive_stacks(
            values.get('stacks'),
            {'mode': mode, 'layerCount': count, 'ratio': ratio,
             'firstHeight': float(values.get('firstHeight', 0.0) or 0.0),
             'totalThickness': total,
             'elementsPerLayer': elements,
             'quads': bool(values.get('quads', True))},
            warnings, target_size))


def _median(spread) -> float:
    """The middle of one of the runner's ``{min, median, max}`` readings."""
    if not isinstance(spread, dict):
        return 0.0
    try:
        return float(spread.get('median') or 0.0)
    except (TypeError, ValueError):
        return 0.0


def achieved_coverage(statistics: dict, layers_intent=None) -> dict:
    """What one Gmsh run grew, per patch, in the shape snappy already writes.

    Plan 32 check 5. The runner has measured this since CP-08: it walks every
    prism stack from the wall face it stands on to its inner face and records
    ``statistics.layers.achieved.byPatch`` -- how many of the patch's faces
    grew a column, how deep the columns are, and how far the stack reaches
    perpendicular to the wall. The manifest keeps that verbatim. Nothing
    turned it into the one document the Quality page and the HTML report read,
    ``foammesh/quality/layer-coverage.json``, which only the snappy layers
    stage ever wrote -- so a Gmsh reader was told the run recorded no per-patch
    layer measurement while the run directory held exactly that.

    The projection is deliberately the snappy one, ``LayerReport.to_dict()``,
    because the page renders both through ``coverage_rows`` and two documents
    that describe a layer differently are how a reader ends up comparing a
    length against a percentage. So:

    * ``faces`` is the number of faces that actually grew a column, which is
      what the achieved table means by the word; on a patch where nothing grew
      it is the patch's own face count, so the sentence can say how big the
      wall that got nothing was.
    * ``layers`` is the shallowest stack on the patch. The runner records the
      distinct depths it found, not one per column, and a layer is only as
      deep as its thinnest part; a patch with more than one depth is noted.
    * ``thickness`` is the median perpendicular reach in metres, and
      ``coverage_pct`` is that reach as a share of the thickness that was
      asked for -- a share of a request, not of the wall.
    * partial area coverage is a warning of its own, because a full-thickness
      stack over half a wall reads as a complete layer in the numbers above
      and is worse for the solver than no layer at all.

    *layers_intent* is the job's ``intent.layers``, read for the patches that
    have a stack of their own.

    Returns ``{}`` when the run measured no layers, which is what a run that
    was never asked for any looks like.
    """
    from foammesh.core.quality.layer_report import (
        LayerReport,
        PatchLayerCoverage,
    )

    record = (statistics or {}).get('layers')
    if not isinstance(record, dict):
        return {}
    achieved = record.get('achieved')
    if not isinstance(achieved, dict):
        return {}
    by_patch = achieved.get('byPatch')
    if not isinstance(by_patch, dict) or not by_patch:
        return {}

    try:
        requested_layers = int(record.get('requestedLayers') or 0)
    except (TypeError, ValueError):
        requested_layers = 0
    try:
        requested_thickness = float(record.get('requestedTotalThickness') or 0)
    except (TypeError, ValueError):
        requested_thickness = 0.0

    rows, notes, warnings = [], [], []
    for name in sorted(by_patch):
        entry = by_patch[name] if isinstance(by_patch[name], dict) else {}
        depths = [int(value) for value in (entry.get('layersPerColumn') or ())]
        columns = int(entry.get('columns') or 0)
        total_faces = int(entry.get('faces') or 0)
        thickness = _median(entry.get('reach')) if columns else 0.0
        spread = entry.get('firstHeight') if columns else None
        spread = spread if isinstance(spread, dict) else {}
        asked = entry.get('requested') or {}
        first_asked = (asked.get('firstHeight')
                       or record.get('requestedFirstHeight') or 0.0)
        rows.append(PatchLayerCoverage(
            patch=str(name),
            faces=columns or total_faces,
            layers=float(min(depths)) if depths else 0.0,
            thickness=thickness,
            coverage_pct=(100.0 * thickness / float(
                (entry.get('requested') or {}).get('totalThickness')
                or requested_thickness)
                          if requested_thickness else 0.0),
            # Plan 41 GN10. A patch with a stack of its own is held against
            # that stack, not against the list's.
            requested_layers=(
                int((entry.get('requested') or {}).get('layers')
                    or requested_layers)
                if entry.get('selected') and requested_layers else None),
            first_requested=(
                float(first_asked) / max(1, int(
                    asked.get('elementsPerLayer') or 1))
                if entry.get('selected') and first_asked else None),
            first_height=_median(spread) or None,
            first_smallest=spread.get('min'),
            first_largest=spread.get('max')))
        if len(depths) > 1:
            notes.append(
                f'{name}: the stacks are {min(depths)} to {max(depths)} '
                'layers deep; the shallowest is reported.')
        if columns and total_faces and columns < total_faces:
            warnings.append(
                f'{name}: the layer grew on {columns} of {total_faces} faces; '
                'the near-wall spacing jumps where the stack stops.')

    # Plan 50 IP28. A wall that was asked for and left bare while the rest
    # grew (``notGrownByPatch``) is a ``not grown`` row with its request and
    # its reason, never a row that reads as a wall nobody asked for.
    # DP-7885. "All eligible walls" does not ask for a layer where none can
    # stand (``_NO_LAYER_THERE``): such a wall is a note, not a shortfall.
    left = record.get('notGrownByPatch')
    if isinstance(left, dict):
        by_hand = ({_plain(row.get('patch')) for row in
                    (layers_intent or {}).get('stacks') or ()
                    if isinstance(row, dict)}
                   if record.get('scope') == SCOPE_WALLS else None)
        reasons = {name: str((left[name] if isinstance(left[name], dict)
                              else {}).get('reason') or '') for name in left}
        unasked = {name for name, reason in reasons.items()
                   if by_hand is not None and reason in _NO_LAYER_THERE
                   and _plain(name) not in by_hand}
        rows = [row for row in rows if row.patch not in unasked]
        notes += [f'{name}: no boundary layer. {_REMEDIES[reasons[name]]}'
                  for name in sorted(unasked)]
        held = {row.patch: index for index, row in enumerate(rows)}
        for name in sorted(set(left) - unasked):
            entry = left[name] if isinstance(left[name], dict) else {}
            row = PatchLayerCoverage(
                patch=str(name),
                faces=rows[held[name]].faces if name in held else 0,
                layers=0.0, thickness=0.0, coverage_pct=0.0,
                requested_layers=(_layer_count(entry.get('requestedLayers'))
                                  or requested_layers or None),
                remedy=_REMEDIES.get(reasons[name], ''),
                left_out=(by_hand is not None
                          and reasons[name] in _VOLUME_LEFT_OUT
                          and _plain(name) not in by_hand))
            if name in held:
                rows[held[name]] = row
            else:
                rows.append(row)
            if not row.remedy:          # else said once, with the remedy
                sentence = _DROP_REASONS.get(reasons[name]) or (
                    'the boundary layer that was requested was not grown')
                warnings.append(f'{name}: {sentence}.')

    report = LayerReport(rows)
    document = report.to_dict()
    document['notes'] = list(report.notes) + notes
    document['warnings'] = list(report.warnings) + warnings
    return document


#: Plan 50 IP7 (DP-6252). The row a "not grown" coverage document carries
#: when the run could not say which walls the layer had been asked for.
EVERY_WALL = 'every ticked wall'

#: Why a requested layer was not grown, as the runner records it.
_DROP_REASONS = {
    'did_not_fit': (                                             # DP-9246
        'the boundary layer was left out: it does not fit this geometry, '
        'and the mesh was built without it'),
    'dropped_after_landing': (
        'the boundary layer was dropped: the stack this wall carries before '
        'it folds is too thin for the mesh above it to rest on, so the mesh '
        'was built without a layer'),
    'geometry_build_replaced_patches': (
        'the boundary layer was not grown: the geometry build replaced the '
        'walls it was asked for'),
    'geometry_build_one_cell_thick': (
        'the boundary layer was not grown: the geometry build made the mesh '
        'one cell thick and no ticked wall meets those faces'),
    'extruded_along_the_normals': (                              # DP-8513
        'the boundary layer was not grown: Gmsh cannot do it in a model with '
        'a body made by extruding a curved surface along its normals'),
    'pointed_tip': (                                             # DP-8514
        'the boundary layer was not grown: Gmsh cannot mesh the pointed tip '
        'of this wall with layers on it'),
    'no_layer_cells': (
        'the boundary layer was requested but the mesh holds no layer cells'),
    # Plan 50 IP28 (DP-6439, DP-6437): one wall left bare, the others grown.
    'ends_on_curved_patch': (
        'the boundary layer was not grown: it would end on a patch that '
        'grows none and is not flat, and the opening a layer leaves can only '
        'be closed with a flat face'),
    'ends_on_curved_patch_left_bare': (                          # DP-8558
        'the boundary layer was not grown: it would end on a curved patch '
        'that was chosen as well and could not be given one, and the opening '
        'a layer leaves can only be closed with a flat face'),
}

#: DP-7888. For the walls a run left bare for a reason it records: that
#: reason and what gets a layer there. The thickness is not the cause, so the
#: general advice (``NOT_GROWN_REMEDY``) is not given for them.
_REMEDIES = {
    'did_not_fit': (                                             # DP-9246
        'The layers asked for do not fit this geometry. They may fit on '
        'some walls only: choose those walls.'),
    'shared_by_two_layered_volumes': (
        'This wall lies between two volumes that both grow layers, and Gmsh '
        'cannot grow a layer on a wall two layered volumes share. To get one '
        'there, choose the walls of one of the two volumes only.'),
    'interface_side_unknown': (
        'This wall lies between two volumes, and no other chosen wall says '
        'which side its layer is for. Choose a wall that bounds only that '
        'volume as well.'),
    'solid_needs_no_layer': (
        'This wall bounds a solid only, and a solid needs no boundary '
        'layer.'),
    'beside_layered_interface': (
        'This wall bounds a volume that shares a wall with a layered volume, '
        'and Gmsh can grow the layer of that wall into one of the two only. '
        'To get layers here, choose the walls of this volume alone, the '
        'shared wall included.'),
    'touches_two_layered_volumes': (
        'This wall bounds a volume that touches two layered volumes, which '
        'touch each other as well, and Gmsh can grow layers on both sides of '
        'a shared wall for two touching volumes only. To get layers here, '
        'choose the walls of this volume and leave those of one of the other '
        'two out.'),
    'ends_on_curved_patch': (
        'The layer would end on a patch that grows none and is not flat, '
        'and the opening a layer leaves can only be closed with a flat '
        'face. Choose that patch for layers too.'),
    'ends_on_curved_patch_left_bare': (                          # DP-8558
        'The layer would end on a curved patch that is chosen for layers but '
        'cannot have them, and the opening a layer leaves can only be closed '
        'with a flat face. What gets that patch its layers gets them here '
        'too.'),
    'no_such_boundary': (
        'No boundary of the model has this name, so no layer was grown for '
        'it. Choose the walls again on the Layers page.'),
    'geometry_build_replaced_patches': (
        'The geometry build replaced the walls the layers were asked for.'),
    'geometry_build_one_cell_thick': (
        'The geometry build made the mesh one cell thick, and layers grow '
        'there only from a wall that meets its front or back face.'),
    'extruded_along_the_normals': (                              # DP-8513
        'Gmsh cannot grow layers in a model with a body made by extruding a '
        'curved surface along its normals. Make that body in another way to '
        'get layers.'),
    'pointed_tip': (                                             # DP-8514
        'Gmsh cannot mesh the pointed tip of this wall with layers on it. To '
        'get layers, make the tip a small flat end instead, or the cone '
        'wider.'),
}

#: DP-7885. Where no layer can stand, or none is wanted, whatever the numbers.
_NO_LAYER_THERE = ('shared_by_two_layered_volumes', 'interface_side_unknown',
                   'solid_needs_no_layer', 'extruded_along_the_normals',
                   'pointed_tip')

#: DP-8370. The volumes FoamMesh itself leaves without layers where every
#: eligible wall is chosen, because the ones they touch have them. No number
#: changes it, so their walls are "not possible", not "not grown".
_VOLUME_LEFT_OUT = ('touches_two_layered_volumes', 'beside_layered_interface')


def _plain(name) -> str:
    """A patch name as the stacks are matched (:func:`_derive_stacks`)."""
    return ''.join(c for c in str(name or '').lower() if c.isalnum())


def _layer_count(value) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def _with_bare_walls(measured: dict, statistics: dict, intent: dict) -> dict:
    """DP-9246: the walls left without a layer, beside those that grew one."""
    dropped = statistics.get('layersDropped') or {}
    grown = {row['patch'] for row in measured['patches']}
    bare = [name for name in dropped.get('requestedPatches') or ()
            if name not in grown]
    if dropped.get('reason') != 'did_not_fit' or not bare:
        return measured
    return _joined(measured, run_coverage(
        {'layersDropped': {**dropped, 'requestedPatches': bare}}, intent))


def _with_names_not_found(measured: dict, statistics: dict,
                          intent: dict) -> dict:
    """DP-9470: a wall chosen by a name nothing in the model had."""
    names = [name for name in (statistics.get('layersUnmatched') or {}).get(
        'patches') or () if name not in {
            row['patch'] for row in measured['patches']}]
    return _joined(measured, run_coverage({'layersDropped': {
        'reason': 'no_such_boundary', 'requestedPatches': names,
        'requestedLayers': _layer_count((statistics.get('layers') or {}).get(
            'requestedLayers'))}}, intent)) if names else measured


def _joined(measured: dict, rest: dict) -> dict:
    merged = dict(measured)
    for key in ('patches', 'failed_patches', 'warnings'):
        merged[key] = list(measured.get(key) or ()) + list(rest.get(key) or ())
    return merged


def run_coverage(statistics: dict, layers_intent: dict | None = None) -> dict:
    """The coverage document one Gmsh run leaves, or ``{}`` for none.

    Plan 50 IP7 (DP-6252). :func:`achieved_coverage` reads only what the run
    measured, so a run that was asked for a layer and grew none -- the runner
    dropped it after the landing check (DP-81), the geometry build replaced
    or flattened the walls (DP-5716/5717), or the mesh simply holds no layer
    cells -- produced no document, the old file stayed, and the quality
    verdict (DP-664) never heard that the layer was missing. Whenever a layer
    was requested this returns a document; one that was not grown carries a
    ``not grown`` row per requested patch, with the request, so
    ``apply_layer_coverage`` worsens the verdict and names the walls.

    *layers_intent* is the job's ``intent.layers`` (``None`` when the job
    could not be read: then only the run's own records say a layer was
    asked for).
    """
    from foammesh.core.quality.layer_report import (
        LayerReport,
        PatchLayerCoverage,
    )

    statistics = statistics if isinstance(statistics, dict) else {}
    intent = layers_intent if isinstance(layers_intent, dict) else {}
    measured = achieved_coverage(statistics, intent)
    if measured.get('patches'):
        return _with_names_not_found(
            _with_bare_walls(measured, statistics, intent),
            statistics, intent)

    record = statistics.get('layers')
    record = record if isinstance(record, dict) else {}
    landing = record.get('droppedAfterLanding')
    landing = landing if isinstance(landing, dict) else None
    dropped = statistics.get('layersDropped')
    dropped = dropped if isinstance(dropped, dict) else None
    achieved = record.get('achieved')
    no_cells = (isinstance(achieved, dict)
                and not achieved.get('byPatch')
                and not achieved.get('cells'))
    requested = bool(intent.get('enabled') or intent.get('requestedEnabled')
                     or landing or dropped or no_cells)
    if not requested:
        return {}
    if record and not (landing or dropped or no_cells):
        # Grown, and the measurement did not come back: nothing is known
        # about any patch, and "not grown" would be a guess.
        return {'patches': [], 'failed_patches': [], 'frozen_patches': [],
                'notes': [], 'grown': None, 'reason': 'not_measured',
                'warnings': ['the boundary layer this run grew could not be '
                             'measured per patch']}

    if landing is not None:
        reason, source = 'dropped_after_landing', landing
        names = list(landing.get('patches') or ())
    elif dropped is not None:
        reason, source = str(dropped.get('reason') or 'dropped'), dropped
        names = list(dropped.get('requestedPatches')
                     or (dropped.get('patches')
                         if reason == 'geometry_build_replaced_patches'
                         else ()) or ())
    else:
        reason, source = 'no_layer_cells', record
        names = list(record.get('patches') or ())
    if not names and reason != 'did_not_fit':       # DP-9246: every wall
        names = list(intent.get('patches') or ())
        names += [row.get('patch') for row in (intent.get('stacks') or ())
                  if isinstance(row, dict) and row.get('patch')]
    names = sorted({str(name).strip() for name in names
                    if str(name or '').strip()}) or [EVERY_WALL]

    by_patch = source.get('requestedByPatch') or record.get(
        'requestedByPatch') or {}
    default = (_layer_count(source.get('requestedLayers'))
               or _layer_count(record.get('requestedLayers'))
               or _layer_count(intent.get('layerCount')))
    reasons = source.get('reasonByPatch') or {}                  # DP-8514
    rows = []
    for name in names:
        asked = by_patch.get(name) if isinstance(by_patch, dict) else None
        count = (_layer_count((asked or {}).get('layers'))
                 if isinstance(asked, dict) else 0) or default
        rows.append(PatchLayerCoverage(
            patch=name, faces=0, layers=0.0, thickness=0.0,
            coverage_pct=0.0, requested_layers=count or None,
            remedy=_REMEDIES.get(reasons.get(name, reason), '')))

    report = LayerReport(rows)
    document = report.to_dict()
    sentences = {name: _DROP_REASONS.get(reasons.get(name, reason)) or (
        'the boundary layer that was requested was not grown')
        for name in names}
    note = str(source.get('note') or '').strip()
    document['grown'] = False
    document['reason'] = reason
    document['warnings'] = [
        f'{name}: {sentences[name]}.'
        for name in names] + ([note] if note else [])
    return document
