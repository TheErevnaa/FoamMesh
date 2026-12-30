"""Boundary layers (Plan 48 RR, DP-4009).

Moved out of ``runner_v1.py``; the batch run and the resident session grow
the layer with one function, in one order, from one set of inputs."""
from __future__ import annotations

import math

import os as _os
import shutil as _shutil
import sys as _sys
import tempfile as _tempfile
from itertools import combinations

_HERE = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _HERE not in _sys.path:
    _sys.path.insert(0, _HERE)

from layer_targets import (
    FLOW_CATEGORIES, MODE_ALL_WALLS, boundary_category, eligible_wall_names,
    normalise_mode, side_of_a_shared_wall)
from quantities import agreeing, count_text, names_text
from shell_topology import bounding_box, point_in_shell

from .common import (LayerFold, LayerPlanRefusal, MeshFailure)
from . import flat_faces
from .extruding import extrude_once, with_shared_sides
from .roles import BAFFLE, INTERNAL
from .sharp_tips import words
from .threads import draw, mesh


class LayersStage:
    #: DP-8295, see `share_the_normals`: the shared faces that grow on both
    #: sides, the set of normals of each volume, and the volume that each
    #: layer top and each volume of layer cells on such a face belongs to.
    _both_sides: dict = {}
    _normal_set: dict = {}
    _top_side: dict = {}
    _prism_side: dict = {}
    #: DP-8501. The walls that are no wall of a hole though they face the other
    #: way: another body is behind them, or each body is one shell.
    _no_hole_behind: frozenset = frozenset()
    #: DP-8310, see `sides_of_shared_walls`.
    _wall_sides: dict = {}

    def apply_boundary_layers(self):
        """Grow prism layers, carving them out of the imported volume.

        MEASURED: skipping the carve leaves the original volume intact and
        stacks the prisms on top of it. The tet mesh comes back bit-identical
        to the unlayered one, no cell is inverted, and the total volume is
        8.75% too large.
        """
        if getattr(self, 'geometry_built', False):           # DP-8501
            self.refuse_shared_space()
        layers = self.intent.get('layers') or {}
        if not layers.get('enabled'):
            return
        self.layering = True                                 # DP-8297
        gmsh = self.gmsh
        heights = [float(item) for item in layers['cumulativeHeights']]
        count = int(layers['layerCount'])
        elements = int(layers.get('elementsPerLayer') or 1)

        # DP-6064. A sheet embedded in a volume (an STL internal face or
        # baffle) bounds nothing: no layer grows on it and nothing is rebuilt
        # for it. It is embedded again in the core the carve leaves.
        sheets = self.embedded_sheet_pieces()
        surfaces = [tag for _dim, tag in gmsh.model.getEntities(2)
                    if int(tag) not in sheets]
        volumes = [tag for _dim, tag in gmsh.model.getEntities(3)]
        layers = self.layers_without_sheets(layers, volumes)
        loose = self.loose_surfaces(surfaces, volumes)
        self.layer_patches_replaced = []
        selected, skipped = self.layer_surfaces(surfaces, layers)
        selected, skipped = self.solid_walls_left_bare(
            selected, skipped, volumes, layers)
        # Plan 41 GN10 (M-34). A patch with a stack row of its own grows that
        # stack and nothing else: its row selects it, whatever the list above
        # says, and the list's stack is kept for every other patch.
        stack_rows = [dict(row) for row in (layers.get('stacks') or ())]
        stack_of = {}
        for number, row in enumerate(stack_rows, start=1):
            chosen, _left = self.layer_surfaces(
                surfaces, {**layers, 'patchMode': 'selected',
                           'patches': [row['patch']]})
            for tag in chosen:
                stack_of[int(tag)] = number
        if stack_of:
            held = {int(tag) for tag in selected} | set(stack_of)
            selected = [tag for tag in surfaces if int(tag) in held]
            skipped = [tag for tag in surfaces if int(tag) not in held]
        if loose:
            # DP-7812. A surface that bounds no volume is no wall.
            self.leave_loose_surfaces_bare(loose, selected)
            surfaces, selected, skipped = (
                [tag for tag in tags if int(tag) not in loose]
                for tags in (surfaces, selected, skipped))
        selected, skipped = self.periodic_sides_left_bare(
            selected, skipped, layers, stack_of)
        pointed = {int(tag): list(at) for tag, *at in
                   layers.get('bareTips') or ()}           # DP-8514
        if pointed and self.pointed_walls_left_bare(selected, count, pointed):
            return
        for tag in [tag for tag in selected if int(tag) in pointed]:
            selected, skipped = ([item for item in selected if item != tag],
                                 list(skipped) + [tag])
        if self.leave_out_beside_a_normal_sweep(selected, count):   # DP-8513
            return
        self.refuse_layers_from_one_edge(selected)
        if not selected and getattr(self, 'layer_patches_replaced', None):
            # DP-5716. The walls the layers were asked for are gone: the
            # geometry build replaced them. Said, recorded, and not grown.
            note = self.layers_replaced_note()
            self.warnings.append(note)
            self.ledger.record('gmsh/boundaryLayers/layerCount', count, 0,
                               applied=False, note=note)
            self.statistics['layersDropped'] = {
                'reason': 'geometry_build_replaced_patches',
                'patches': list(self.layer_patches_replaced),
                # Plan 50 IP7 (DP-6252): the walls that go without, and
                # how many layers they were asked for.
                'requestedPatches': list(self.layer_patches_replaced),
                'requestedLayers': count,
                'note': note}
            return
        thin = self.one_cell_thick_build()
        if thin and self.grow_in_plane_layers(selected, thin, layers,
                                              stack_of, stack_rows):
            return
        if thin:
            # DP-5717. A 2D-case or wedge build is one cell thick: a layer
            # there rebuilt the slab as tetrahedra, MEASURED 520 inverted
            # (pipe -> case_2d, layers on face_2..5). Said, not grown --
            # now only where no ticked wall meets the front or back face
            # (DP-5718 grows the rest in the plane).
            note = self.one_cell_layers_note(thin)
            self.warnings.append(note)
            self.ledger.record('gmsh/boundaryLayers/layerCount', count, 0,
                               applied=False, note=note)
            self.statistics['layersDropped'] = {
                'reason': 'geometry_build_one_cell_thick',
                'patches': list(thin), 'note': note,
                # Plan 50 IP7 (DP-6252): `patches` are the faces that make
                # the build one cell thick; these are the ticked walls that
                # go without.
                'requestedPatches': sorted({
                    self.surface_patch_name(tag)[0] for tag in selected}),
                'requestedLayers': count}
            return
        if selected and getattr(self, 'layer_patches_replaced', None):
            self.warnings.append(
                'the geometry build replaced '
                + names_text(self.layer_patches_replaced) + ', so the '
                'boundary layers are grown on the other ticked walls only')
        if not selected:
            # Growing on nothing is not the same as growing on everything, and
            # quietly doing the latter is how a user gets prisms on an inlet.
            #
            # DP-57. This warned and returned, and the run then published as
            # `succeeded` with `statistics.layers: null`. MEASURED across the
            # 66 Gmsh runs this repository has published: 23 asked for layers
            # and grew none, and 20 of those reported success. The page
            # pre-ticks the wall patches, so a selection is nearly always
            # present; where the import carries no patch names of its own,
            # every offered name misses and the whole selection empties. A
            # mesh with no near-wall resolution is not the mesh that was asked
            # for, and a warning on a run marked successful did not stop one
            # of those twenty from being used.
            self.ledger.record('gmsh/boundaryLayers/layerCount', count, 0,
                               applied=False,
                               note='no selected patch matched a surface')
            asked = names_text(
                str(item).strip() for item in (layers.get('patches') or ())
                if str(item).strip())
            offer = names_text(sorted({self.surface_patch_name(tag)[0]
                                      for tag in surfaces})) or 'none'
            if not asked:
                # Plan 33 section 1.1. This case used to mesh, growing layers
                # on every boundary surface including the inlet and the
                # outlet. Silence is not consent to that.
                raise LayerPlanRefusal(
                    'boundary layers are switched on and no surface was '
                    'chosen to grow them, so no layer could be grown and the '
                    'mesh would have had no near-wall resolution at all. The '
                    f'surfaces this run imported are: {offer}. Choose one of '
                    'those, ask for every eligible wall, or turn boundary '
                    'layers off.')
            raise LayerPlanRefusal(
                f'boundary layers were asked for on {asked}, which matched no '
                'imported surface, so no layer could be grown and the mesh '
                'would have had no near-wall resolution at all. The surfaces '
                f'this run imported are: {offer}. Name one of those, or turn '
                'boundary layers off.')
        self.keep_layers_apart([layers, *stack_rows])
        # R118. The carve removes the volume the layer grows into and rebuilds
        # it from the layer's inner surfaces. That can be done on an assembly
        # as long as every base bounds the same volume: the others are left
        # exactly as they were imported, and the interface is the very surface
        # the prisms grew from, so the two sides stay conformal. MEASURED on
        # `annulus_shell.step`, three layers, the two cylindrical walls only
        # and the end caps rebuilt -- solid 21769 tets, interface layer 10716
        # prisms, outer layer 17754 prisms, fluid core 34065 tets, 0 inverted,
        # and 12550829 mm3 against an analytic 12566371, 0.12% low, which is
        # the faceting of the two cylinders. What cannot be done is a
        # selection that spans volumes: only one core is rebuilt.
        carved = list(volumes)
        # DP-6720. A re-plan keeps the walls the first plan left bare.
        self.layer_narrowed = [dict(item) for item in
                               layers.get('_carriedNarrowed') or ()]
        # DP-6739. A solid's own walls, left out above, are said here.
        carried = {item.get('tag') for item in self.layer_narrowed}
        for tag in getattr(self, 'solid_walls_bare', ()) or ():
            if tag not in carried:
                self.narrow(tag, 'solid_needs_no_layer',
                            'it bounds a solid only, and a solid needs no '
                            'boundary layer')
        for tag, at in pointed.items():
            if tag not in carried:
                self.narrow(tag, 'pointed_tip', words(at))
        cores_by_base = {}
        # DP-8295. Filled by `layer_cores`: `{face: volumes}` of the shared
        # faces that grow on both sides, and `{volume: 0 or 1}`, which of
        # Gmsh's two sets of normals each body grows along.
        self._both_sides, self._normal_set = {}, {}
        self._top_side, self._prism_side = {}, {}
        #: DP-8190. Faces that the layer never reaches: they stay as they are.
        left_whole = []
        section = self.section_faces(surfaces, volumes)
        if section:
            # DP-7400. The rest of a sheet's plane is no wall to grow on.
            skipped = list(skipped) + [tag for tag in selected
                                       if int(tag) in section]
            selected = [tag for tag in selected if int(tag) not in section]
        if len(volumes) > 1:
            core, candidates = self.volume_the_layer_grows_into(volumes,
                                                                selected)
            # DP-8310. Which side a shared wall is for goes before what the
            # other ticked walls bound.
            self._wall_sides = self.sides_of_shared_walls(
                volumes, selected, layers, bool(candidates))
            sides = set(self._wall_sides.values())
            if core is None and candidates:
                if len(sides) == 1:
                    core = next(iter(sides))
                elif not sides:
                    raise LayerPlanRefusal(
                        'the boundary layer was asked for on surfaces that '
                        f'bound {len(candidates)} volumes and on nothing '
                        'else, so there is '
                        'no way to tell which side of the interface it belongs'
                        ' on. '
                        'Name a patch that bounds only the volume the layer '
                        'is for as well, or set which of them is a solid on '
                        'the Structure page.')
            elif core is not None and sides - {core}:
                core = None
            if core is None:
                # Plan 50 IP28 (DP-6437). Layers per volume: every volume a
                # base bounds alone is carved and rebuilt.
                carved, selected, cores_by_base = self.layer_cores(
                    volumes, selected)
                surfaces = sorted({int(tag) for volume in carved
                                   for tag in self.volume_surfaces(volume)})
                chosen = set(int(tag) for tag in selected)
                skipped = [tag for tag in surfaces if int(tag) not in chosen]
                # A face shared with a volume that is not carved is grown on,
                # into the carved side, as on a single core (DP-398); one two
                # carved volumes share is rebuilt once, for both.
                owners = self.surface_owners(volumes)
                outside = [tag for tag in skipped
                           if owners.get(int(tag), set()) - set(carved)]
                inside = [tag for tag in skipped if tag not in outside]
                selected, outside = self.keep_shared_surfaces(
                    volumes, selected, outside, inside)
                for tag in selected:
                    if int(tag) not in cores_by_base:
                        cores_by_base[int(tag)] = sorted(
                            owners.get(int(tag), set()) & set(carved))[0]
                skipped = sorted(inside + list(outside))
            else:
                carved = [core]
                surfaces = self.volume_surfaces(core)
                chosen = set(int(tag) for tag in selected)
                skipped = [tag for tag in surfaces if int(tag) not in chosen]
                left_whole = self.shared_faces_out_of_reach(
                    volumes, surfaces, selected, skipped)
                skipped = [tag for tag in skipped if tag not in left_whole]
                selected, skipped = self.keep_shared_surfaces(
                    volumes, selected, skipped)
        many = len(carved) > 1 and len(volumes) > 1
        owners = self.surface_owners(volumes) if len(volumes) > 1 else {}
        self._no_hole_behind = frozenset(
            int(tag) for tag in selected
            if many or len(owners.get(int(tag), ())) > 1)
        # Plan 50 IP28 (DP-6439). A curved patch left bare beside a layer
        # leaves its shell without one, named; the other shells keep theirs.
        before = {int(tag) for tag in selected}
        selected, skipped = self.walls_beside_curved_bare_patches(
            selected, skipped,
            ([sorted(self._core_surfaces[int(volume)]) for volume in carved]
             if many else self.boundary_shells(surfaces)))
        far = self.bare_faces_out_of_reach(selected, skipped)
        left_whole = left_whole + far
        skipped = [tag for tag in skipped if tag not in far]
        every_wall = (normalise_mode(layers.get('patchMode')) == MODE_ALL_WALLS
                      or bool(layers.get('_replannedFrom')))
        if many and selected and {int(tag) for tag in selected} != before \
                and every_wall and not layers.get('_replannedFrom'):
            # DP-6720. "Every eligible wall" is no promise about any one
            # volume: the walls whose layer would end on a curved bare patch
            # go without, said, and the other volumes keep theirs, as if
            # their walls had been named alone -- which is the plan that
            # can be built. A rotor touching the duct walls through a curved
            # sliding interface was refused at Generate with the defaults.
            kept = sorted({self.surface_patch_name(tag)[0]
                           for tag in selected})
            self.intent['layers'] = {
                **layers, 'patchMode': 'selected', 'patches': kept,
                '_wallSides': dict(self._wall_sides),
                '_replannedFrom': sorted({
                    item['patch'] for item in self.layer_narrowed}),
                '_carriedNarrowed': [dict(item)
                                     for item in self.layer_narrowed]}
            try:
                return self.apply_boundary_layers()
            finally:
                self.intent['layers'] = layers
        if many and {int(tag) for tag in selected} != before \
                and not every_wall:
            lost = sorted({self.volume_label(volume) for volume in carved
                           if not any(volume in self._grows_into(
                               tag, cores_by_base) for tag in selected)})
            raise LayerPlanRefusal(
                'boundary layers were asked for in '
                f'{len(carved)} volumes at once, and in '
                + names_text(lost) + ' the layer would end on a curved patch '
                'that grows none (' + names_text(self._curved_ends)
                + '), which can only be closed with a flat face. '
                'Grow the layer on that patch too, or name the patches of '
                'the other volumes alone.')
        if not selected:
            # Every asked-for wall's layer would end on a curved bare patch:
            # the mesh is built without a layer, said and recorded, as a
            # layer the geometry build replaced is (DP-5716).
            names = sorted({item['patch'] for item in self.layer_narrowed})
            note = ('no boundary layer was grown: the layer on '
                    + names_text(sorted({
                        item['patch'] for item in self.layer_narrowed
                        if item['reason'] != 'pointed_tip'}))
                    + ' would end on '
                    + names_text(self._curved_ends) + ', a curved patch that '
                    'grows none, and the opening a layer leaves can only be '
                    'closed with a flat face')
            self.ledger.record('gmsh/boundaryLayers/layerCount', count, 0,
                               applied=False, note=note)
            self.statistics['layersDropped'] = {
                'reason': 'ends_on_curved_patch',
                'patches': sorted({
                    name for item in self.layer_narrowed
                    for name in [item['patch']]}),
                'requestedPatches': names,
                'reasonByPatch': {item['patch']: item['reason']
                                  for item in self.layer_narrowed},
                'requestedLayers': count,
                'note': note}
            return
        # The bounding curves have to be read while the surface still exists;
        # they are what ties the faces that replace it back to its patch name.
        # The boxes are read here for the same reason, and check that what the
        # rebuild closes really is where the un-layered patch was.
        skipped_curves = {tag: self.surface_curves(tag) for tag in skipped}
        # DP-6054. Kept for `apply_periodic`: the edges a periodic side shares
        # with the walls around it, which outlive the side itself.
        self.layer_side_curves = {int(tag): [abs(int(curve)) for curve in curves]
                                  for tag, curves in skipped_curves.items()}
        skipped_boxes = {tag: gmsh.model.getBoundingBox(2, tag)
                         for tag in skipped}
        # DP-55. The sign of `heights` is a direction along the surface
        # normal, and one sign cannot serve two shells. Each shell's normals
        # face away from its own interior, so on the outermost one the fluid
        # lies at -n and on an obstacle inside it the fluid lies at +n. Grown
        # with a single sign the obstacle's layer goes into the solid: MEASURED
        # on `box_with_obstacle_two_files`, 2082 open cells, 2082 wrongly
        # oriented face pyramids, 2082 concave cells, four failed checkMesh
        # checks -- and a volume of 63.156 where the fluid is 63.000, because
        # the shell around the obstacle was covered twice.
        #
        # `void_surfaces` and `surface_winding` answer this where the shell
        # topology ran. It does not run on the CAD route, which arrives here
        # with nothing meshed at all, so the boundary is split into shells and
        # the enclosed ones handed to `layer_height_groups` as well.
        if many:
            # Plan 50 IP28 (DP-6437). Each carved volume is rebuilt from its
            # own layer tops, so each must be bounded by one shell: a volume
            # with a hole in it keeps the single-core path.
            for volume in carved:
                own = self.volume_surfaces(volume)
                if len(self.boundary_shells(own)) > 1:
                    raise LayerPlanRefusal(
                        f'boundary layers were asked for in {len(carved)} '
                        f'volumes at once, and {self.volume_label(volume)} '
                        'has a hole in it (its boundary is more than one '
                        'shell): layers are grown in several volumes at once '
                        'only where each is bounded by one shell. Name the '
                        'patches of that volume alone, or of the others '
                        'alone.')
        shells = (self.boundary_shells(surfaces) if not many
                  else [list(surfaces)])
        internal = self.internal_shells(shells) if not many else []
        # DP-124. A shell of the core the layer never touches needs no
        # rebuild at all. MEASURED on `two_solid_block.stl`, a box inside a
        # box: the farfield is one volume bounded by two disjoint shells, the
        # layer covers the outer one entirely, and so there is no rim
        # anywhere -- every curve of every layer top is shared with another
        # top. The inner shell was handed to the rebuild regardless, which
        # found no rim to stand in for it and refused the run. It is already
        # closed, already meshed and already named; it just has to be handed
        # to `addVolume` as the hole it is.
        kept_shells = (self.shells_kept_whole(shells, selected, internal)
                       if not many else [])
        # DP-127. The mirror of the same reading. On `turbine_cascade` the
        # layer is on the blades and the farfield around them carries none,
        # so the shell the layer never reached is the enclosing one. It needs
        # no rim either; it is the exterior the fluid is bounded by, and the
        # layer tops are the holes in it.
        outer_shell = (self.shell_kept_as_exterior(shells, selected, internal)
                       if not many else ())
        retained = {tag for group in kept_shells for tag in group}
        retained.update(int(tag) for tag in outer_shell)
        if retained:
            skipped = [tag for tag in skipped if int(tag) not in retained]
            skipped_curves = {tag: curves for tag, curves
                              in skipped_curves.items()
                              if int(tag) not in retained}
            skipped_boxes = {tag: box for tag, box in skipped_boxes.items()
                             if int(tag) not in retained}
        if any(not halves <= {int(tag) for tag in carved}
               for halves in section.values()):
            raise LayerPlanRefusal(
                'the walls chosen for the boundary layers all lie on one side '
                f'of the plane of {self.standing_sheet_names()}, which stands '
                'on the walls inside the volume. Layers next to such a surface are grown on both '
                'sides of it or not at all: choose the walls on the other '
                'side as well, move the surface clear of the walls, or turn '
                'boundary layers off.')
        # DP-71. Nesting says a surface bounds a hole; it does not say which
        # way that surface faces, and the flip needs both. `outward_normals`
        # asks the solid directly, while it is still in the model.
        outward_of = {}
        if self.surface_winding:
            # DP-8285. The winding is that of the body a surface was traced
            # to; a layer grown into the other body goes the other way.
            outward = {}
            for tag in selected:
                for volume in self._both_sides.get(int(tag)) or (
                        cores_by_base.get(int(tag), carved[0]),):
                    read = getattr(self, 'shared_normals', {}).get((
                        int(volume), int(tag)))
                    if read is not None:
                        outward[int(tag)] = read[0]
                        outward_of.setdefault(int(volume), {})[
                            int(tag)] = read[0]
            self.refuse_layers_on_triangles_and_built_in(selected, carved)
            # DP-8477. What was built beside the surface mesh has no winding:
            # its solid is asked, as where there is no such mesh.
            built = [tag for tag in selected
                     if getattr(self, 'geometry_built', False)
                     and int(tag) not in self.surface_winding]
            for volume in carved if built else ():
                read = self.outward_normals(
                    [tag for tag in built if not many or volume in
                     self._grows_into(tag, cores_by_base)], [volume])
                outward.update(read)
                outward_of.setdefault(int(volume), {}).update(read)
        elif many:
            # Plan 50 IP28 (DP-6437): each base asked against its own volume,
            # so a base grows into the volume it was chosen for.
            outward = {}
            for volume in carved:
                outward_of[int(volume)] = self.outward_normals(
                    [tag for tag in selected if volume in self._grows_into(
                        tag, cores_by_base)], [volume])
                outward.update(outward_of[int(volume)])
        else:
            outward = self.outward_normals(selected, carved)
        carried = self.sheets_to_carry(carved, surfaces)
        if many and carried:
            raise LayerPlanRefusal(
                'boundary layers were asked for in '
                f'{len(carved)} volumes at once, and an embedded sheet '
                '(a baffle or internal face) lies inside one of them: layers '
                'are grown in several volumes at once only where none holds '
                'a sheet. Name the patches of one volume.')
        held_sheets = self.sheets_inside(carved) if many else {}
        # DP-7815. What is embedded in a carved volume goes with it.
        embedded = self.embedded_before_layers(
            carved, surfaces, selected,
            {int(tag): abs(float((
                stack_rows[stack_of[int(tag)] - 1] if int(tag) in stack_of
                else layers)['cumulativeHeights'][-1])) for tag in selected},
            kept=retained)
        held_sheets = {volume: left for volume, tags in held_sheets.items()
                       for left in [[tag for tag in tags if not any(
                           (item['dim'], item['tag']) == (2, int(tag))
                           for item in embedded)]] if left}
        self.entities_before_layers = {
            dim: {int(tag) for _dim, tag in gmsh.model.getEntities(dim)}
            for dim in range(4)}
        self.groups_before_layers = self.groups_as_drawn()
        self.sample_distances()
        # DP-8910. The planes of the patches left bare, while they are there.
        leaves = self.read_bare_planes(selected, skipped)
        self.remove_entities([(3, tag) for tag in carved])

        # Plan 41 GN10 (M-34). Every stack is its own set of calls: the
        # heights, the elements in each layer and the cell shape are
        # arguments of `extrudeBoundaryLayer`, so patches with different
        # stacks cannot share one. The list's stack is stack 0.
        stacks = {0: {'heights': heights, 'count': count,
                      'elements': elements, 'name': '',
                      'quads': bool(layers.get('quads', True))}}
        for number, row in enumerate(stack_rows, start=1):
            stacks[number] = {
                'heights': [float(item) for item in row['cumulativeHeights']],
                'count': int(row['layerCount']),
                'elements': int(row.get('elementsPerLayer') or 1),
                'quads': bool(row.get('quads', True)), 'name': row['patch']}
        # Plan 50 IP28 (DP-6438). Unlike stacks that share an edge used to be
        # refused: two calls extrude that edge twice. MEASURED on Gmsh 4.15.2
        # (scripts/probe_gmsh_layers_unlike_stacks.py, duct): two calls fail
        # with "Could not find extruded node", with `second` they hang, and
        # ONE call with a scalar view scaling one patch to half the thickness
        # meshes, minSICN equal to the same-stack run's. So stacks that touch
        # go in one call. A call carries one layer count and one spacing:
        # the stated rule is the stack with the most layers gives the count
        # and spacing, and every patch keeps its own total thickness through
        # the view. Stacks that do not touch keep calls of their own.
        rounds = self.rounds_of_layers(selected, cores_by_base, outward,
                                       outward_of)
        lead_of = {}
        local_fit = layers.get('localFit') or {}
        spots = [list(item) for item in (local_fit.get('spots') or ())]
        radius = float(local_fit.get('radius') or 0.0)
        # DP-7617. The same places as a periodic pair carries them across.
        images = [list(item) for item in (local_fit.get('images') or ())]
        calls, inward, refusal = [], [], ''
        for chosen_here, outward_here, again in rounds:
            leads = self.touching_stack_leads(
                self.stacks_that_meet(chosen_here, stack_of, stacks),
                stack_of, stacks)
            lead_of.update(leads)

            def lead(tag, leads=leads):
                number = stack_of.get(int(tag), 0)
                return leads.get(number, number)

            for number in sorted({lead(tag) for tag in chosen_here}):
                members = [tag for tag in chosen_here if lead(tag) == number]
                stack = stacks[number]
                scales = {int(tag): abs(
                    stacks[stack_of.get(int(tag), 0)]['heights'][-1])
                          / abs(stack['heights'][-1])
                          for tag in members}
                groups = self.layer_height_groups(
                    members, stack['heights'], internal=internal,
                    outward=outward_here)
                # DP-91. Two directions that meet on a shared edge extrude
                # that edge twice, and Gmsh says so only part-way through the
                # 3D pass, in a sentence with no patch name in it. Asked here,
                # while the patches still have names and before anything has
                # been built.
                meetings = self.directions_that_meet(groups)
                inward.extend(
                    tag for _signed, tags, flipped in groups if flipped
                    for tag in tags if int(tag) not in self._both_sides
                    and int(tag) not in self._no_hole_behind)
                # DP-404. The refusal below used to stand here, in front of
                # the extrusion. It stands behind it now, because the premise
                # it was written on is only half true: the *height* is signed
                # once per call, the *call* is not limited to one direction. A
                # dim-tag carries a sign of its own and `extrudeBoundaryLayer`
                # reads it.
                if meetings:
                    refusal = refusal or self.opposed_directions_refusal(
                        members, groups, meetings, skipped)
                    groups = self.one_call_for_both_directions(groups)
                calls.extend((stack, signed, tags, scales, again)
                             for signed, tags, _flipped in groups)
        self.layer_scale_views, self.layer_scales_due = [], []
        self.layer_view_walls = {}
        self.layer_scale_fillers = []
        self.layer_calls = []
        try:
            extruded = []
            merged = False
            columns = []
            column_volumes = []
            for stack, signed, tags, scales, again in calls:
                due = len(self.layer_scales_due)
                view = self.layer_scale_view(tags, scales, abs(signed[-1]),
                                             spots + images, radius, leaves)
                arguments = [[(2, tag) for tag in tags],
                             [stack['elements']] * stack['count'], signed,
                             stack['quads']]
                if again or view >= 0:
                    # Plan 50 IP28: the view scales the stack node by node.
                    # DP-8295: the second set of normals.
                    arguments += [again] + ([view] if view >= 0 else [])
                produced, once = extrude_once(gmsh, arguments)
                merged = merged or once
                extruded.extend(produced)
                # DP-74. The inner face of each stack, paired with the wall it
                # grew from. The pairing only holds within one call: the two
                # directions are extruded separately and the returned list
                # runs in the order of the surfaces handed to that call.
                # DP-404. A tag in this list may be negative, which is how
                # the direction is carried when both senses go in one call.
                # What is paired with the stack is the surface, not the sense.
                columns.extend(zip([abs(int(tag)) for tag in tags], [
                    produced[index - 1][1]
                    for index in range(1, len(produced))
                    if produced[index][0] == 3
                    and produced[index - 1][0] == 2]))
                # Plan 50 IP28 (DP-6437): which prism volume stands on which
                # base, so each carved volume is replaced by its own.
                column_volumes.extend(zip([abs(int(tag)) for tag in tags], [
                    produced[index][1]
                    for index in range(1, len(produced))
                    if produced[index][0] == 3
                    and produced[index - 1][0] == 2]))
                if len(self.layer_scales_due) > due:
                    self.layer_calls.append((self.layer_scale_views[-1],
                                             float(signed[-1]),
                                             columns[-len(tags):]))
                for (base, top), (_base, prism) in zip(
                        columns[-len(tags):], column_volumes[-len(tags):]):
                    for volume in self._both_sides.get(int(base), ()):
                        if self._normal_set[volume] == int(again):
                            self._top_side[int(top)] = volume
                            self._prism_side[int(prism)] = volume
            # A surface pass that finds no view at the place stops in Gmsh.
            self.place_layer_views(self.layer_scales_due)
            gmsh.model.geo.synchronize()
            if merged:
                extruded = with_shared_sides(gmsh, extruded)
        except Exception as error:
            # DP-404. Where the two senses were put in one call and the call
            # still would not run, the contact is the thing to say: it is the
            # reading that names patches and offers a selection, and `error`
            # names neither.
            raise MeshFailure(
                refusal or f'the boundary layer could not be extruded: {error}'
            ) from error

        tops = [extruded[index - 1] for index in range(1, len(extruded))
                if extruded[index][0] == 3 and extruded[index - 1][0] == 2]
        if not tops:
            raise MeshFailure(
                'the boundary-layer extrusion produced no inner surfaces, so '
                'the core volume cannot be rebuilt')
        top_tags = [tag for _dim, tag in tops]
        inner = set(top_tags)
        # DP-8368. Gmsh also gives back the wall itself where the normal was
        # turned with the sign of its tag. A wall is no side of the layers:
        # its edges lost their mesh with them, and a volume pass after a
        # surface pass said the edges form no closed loop.
        walls = {base for base, _top in columns}
        laterals = list(dict.fromkeys(
            tag for dim, tag in extruded
            if dim == 2 and tag not in inner
            and abs(int(tag)) not in walls))
        core_planes = {}
        if many:
            rebuilt_loops = self.rebuild_each_core(
                carved, skipped, skipped_boxes, columns, cores_by_base,
                core_planes, section, left_whole)
        elif left_whole:
            rebuilt_loops = self.rebuild_touching_unextruded(
                skipped, top_tags, skipped_boxes, columns,
                kept={curve for tag in left_whole
                      for curve in self._outline(tag)})
            if skipped and not rebuilt_loops:
                raise MeshFailure(self._not_closed_on(skipped) if far else
                    'the boundary layer could not be closed on '
                    + names_text(sorted({self.surface_patch_name(tag)[0]
                                        for tag in skipped}))
                    + ', where another body stands on a part of the same '
                    'face. Turn layers off, or grow them on that face too')
        else:
            rebuilt_loops = (self.rebuild_unextruded(skipped, top_tags,
                                                     skipped_boxes, columns)
                             if skipped else {})
        rebuilt = list(rebuilt_loops)
        # DP-7105. The faces rebuilt in place of the un-layered patches, so
        # the entity controls set on those patches can follow them.
        self.layer_rebuilt_faces = {int(tag) for tag in rebuilt_loops}
        if outer_shell:
            # DP-127. The layer is inside, on bodies the kept shell encloses.
            # The exterior is that shell, whole, and each body's layer tops
            # close around it to make one hole -- so they are grouped by the
            # shell their bases stood on rather than poured into one loop.
            loops = [gmsh.model.geo.addSurfaceLoop(list(outer_shell))]
            loops.extend(gmsh.model.geo.addSurfaceLoop(group)
                         for group in self.layer_tops_by_shell(shells,
                                                               columns))
        elif many:
            loops = []
        else:
            loops = [gmsh.model.geo.addSurfaceLoop(
                top_tags + rebuilt + left_whole)]
        # DP-124. Every kept shell is enclosed by the one the layer grew on --
        # `shells_kept_whole` will not keep one that is not -- so it is a hole
        # in the core, and the geo kernel spells a hole as a surface loop
        # after the first. Same shape the tessellated import builds its voids
        # with, above.
        loops.extend(gmsh.model.geo.addSurfaceLoop(list(group))
                     for group in kept_shells)
        if many:
            core_volumes = {}
            for volume in carved:
                tops_here = [int(top) for base, top in columns
                             if self._top_side.get(
                                 int(top), cores_by_base.get(int(base)))
                             == int(volume)]
                loop = gmsh.model.geo.addSurfaceLoop(
                    tops_here + list(core_planes.get(int(volume), ())))
                core_volumes[int(volume)] = int(
                    gmsh.model.geo.addVolume([loop]))
            core_volume = None
            gmsh.model.geo.synchronize()
            self.embed_held_sheets(held_sheets, core_volumes)
        else:
            core_volume = gmsh.model.geo.addVolume(loops)
            core_volumes = {int(carved[0]): int(core_volume)}
        gmsh.model.geo.synchronize()
        if carried:
            gmsh.model.mesh.embed(2, carried, 3, int(core_volume))
            self.embedded_role_sheets = {
                **{volume: tags for volume, tags
                   in self.embedded_role_sheets.items()
                   if int(volume) not in {int(tag) for tag in carved}},
                int(core_volume): list(carried)}
        if skipped:
            self.name_layer_replacements(skipped_curves, rebuilt_loops,
                                         laterals)
        self.embed_after_layers(embedded, core_volumes,
                                self.layer_rebuilt_faces)

        self.layer_bases = [int(tag) for tag in selected]
        self.layer_columns = [(int(base), int(top)) for base, top in columns]
        self.layer_volumes = [int(tag) for dim, tag in extruded if dim == 3]
        # R118. The carved volume is gone; these are what it became. A
        # region is not renamed by having a layer grown in it -- MEASURED on
        # `annulus_shell` before this: the fluid's own name landed on one of
        # its two layer volumes by tag reuse and its core published as
        # `volume_4`, and on the wrapped single-solid route 17 of the 18
        # volumes published as `volume_N`.
        if many:
            # Plan 50 IP28 (DP-6437): each carved volume became its own
            # core and the prisms standing on its own bases.
            self.volume_replacements = {
                int(tag): [core_volumes[int(tag)]] + [
                    int(volume) for base, volume in column_volumes
                    if self._prism_side.get(
                        int(volume), cores_by_base.get(int(base)))
                    == int(tag)]
                for tag in carved}
        else:
            self.volume_replacements = {
                int(tag): [int(core_volume)] + list(self.layer_volumes)
                for tag in carved}
        self.layer_laterals = [int(tag) for tag in laterals]
        self.statistics['layers'] = {
            'requestedLayers': count,
            'requestedFirstHeight': abs(heights[0]),
            'requestedTotalThickness': abs(heights[-1]),
            'extrudedSurfaces': len(selected),
            'skippedSurfaces': len(skipped),
            'rebuiltSurfaces': len(rebuilt),
            # DP-55. How the boundary divided, and how many bases had to be
            # grown the other way because they bound a hole rather than the
            # outside of the fluid, so a finished mesh can be read back
            # against the decision.
            'shells': len(shells),
            'reversedSurfaces': len(inward),
            # DP-71. How many of the bases had their direction measured
            # against the solid rather than inferred from nesting.
            'measuredSurfaces': len(outward),
            'patches': sorted({self.surface_patch_name(tag)[0]
                               for tag in selected}),
            # Plan 41 GN10 (M-34). What each patch was asked for, so the
            # measured stack can be read against its own request.
            'elementsPerLayer': elements,
            'requestedByPatch': {
                self.surface_patch_name(tag)[0]: {
                    'stack': stack_of.get(int(tag), 0),
                    'layers': stacks[stack_of.get(int(tag), 0)]['count'],
                    'elementsPerLayer':
                        stacks[stack_of.get(int(tag), 0)]['elements'],
                    'firstHeight': abs(
                        stacks[stack_of.get(int(tag), 0)]['heights'][0]),
                    'totalThickness': abs(
                        stacks[stack_of.get(int(tag), 0)]['heights'][-1]),
                    'quads': stacks[stack_of.get(int(tag), 0)]['quads']}
                for tag in selected},
            'stackCount': len(stacks) if stack_of else 1,
            'scope': layers.get('scope', 'all_boundary_surfaces'),
            # R118. Which volume was carved and rebuilt, and which ones were
            # left as they were imported. On a single-solid case this is the
            # only volume there was; on an assembly it says which side of the
            # interface the layer was grown into.
            'coreVolume': int(carved[0]) if len(carved) == 1 else None,
            'volumesLeftInPlace': sorted(
                int(tag) for tag in volumes if int(tag) not in
                {int(item) for item in carved}),
        }
        if self._both_sides:
            self.statistics['layers']['bothSides'] = sorted({
                self.surface_patch_name(tag)[0] for tag in self._both_sides})
        if many:
            self.statistics['layers']['coreVolumes'] = sorted(
                int(tag) for tag in carved)
        self.record_narrowed(stacks, stack_of)
        self.record_stack_groups(selected, stack_of, stacks, lead_of)
        if spots:
            self.record_local_fit(spots, radius)
        note = f'extruded off {count_text(len(selected), "surface")}'
        holes = [tag for tag in inward if int(tag) not in self._built_in_walls]
        if holes:
            note += (f', {len(holes)} of them bounding a hole and grown the '
                     'other way, into the fluid')
        self.ledger.record('gmsh/boundaryLayers/layerCount', count, count,
                           note=note)
        self.ledger.record(
            'gmsh/boundaryLayers/elementsPerLayer', elements, elements,
            note='the cells each layer is divided into, in the first stack')
        if stack_rows:
            grown = sorted({stack_of[tag] for tag in stack_of
                            if int(tag) in {int(item) for item in selected}})
            self.ledger.record(
                'gmsh/boundaryLayers/stacks', len(stack_rows), len(grown),
                applied=len(grown) == len(stack_rows),
                note=f'{count_text(len(grown), "stack")} of its own grown '
                     'on ' + names_text(sorted(
                         stacks[number]['name'] for number in grown)))

    def keep_layers_apart(self, stacks):
        """DP-8479. Gmsh takes two points for one within ``Geometry.Tolerance``
        times the size of the whole model, the outer domain included.

        MEASURED (Gmsh 4.15.2, a box of 2 km in a domain, 63 km across, first
        layer 36 mm): the import tolerance of 1e-6 is 63 mm there, and the
        layers came out flat; at 1e-8 none did. The geometry is read by now,
        so the value set for that has done its work.
        """
        gmsh, thinnest = self.gmsh, []
        for stack in stacks:
            heights = [0., *map(abs, map(
                float, stack.get('cumulativeHeights') or ()))]
            cells = int(stack.get('elementsPerLayer') or 1)
            thinnest += [(high - low) / cells for low, high
                         in zip(heights, heights[1:]) if high > low]
        try:
            box = gmsh.model.getBoundingBox(-1, -1)
            across = math.dist(box[:3], box[3:])
            held = float(gmsh.option.getNumber('Geometry.Tolerance'))
        except Exception:                                # noqa: BLE001
            return              # a kernel that cannot be asked keeps its own
        if not thinnest or not 0. < across < math.inf:
            return
        # A hundredth: a layer is thinned where it does not fit.
        most = self.layer_tolerance = min(thinnest) / across / 100
        if held <= most:
            return
        gmsh.option.setNumber('Geometry.Tolerance', most)
        self.ledger.record(
            'gmsh/healing/importTolerance.layers', held, most, matched=True,
            note=f'after the import, for the layers: at {held:g} of the '
                 f'{across:.4g} m of this model Gmsh would join points '
                 f'{held * across:.3g} m apart, and the thinnest layer is '
                 f'{min(thinnest):.3g} m')

    def clear_layer_mesh(self):
        """Take the mesh off everything the layer extrusion made.

        DP-7621. MEASURED on Gmsh 4.15.2: a second ``generate(2)`` over an
        extruded layer keeps the nodes of the first on the extruded curves,
        and the patches between them are then never finished. The surfaces
        the layers stand on are left alone: an imported one can be its mesh.
        """
        gmsh = self.gmsh
        grown = {int(top) for _base, top in self.layer_columns}
        grown |= {int(tag) for tag in self.layer_laterals or ()}
        grown |= {int(tag) for tag in self.layer_rebuilt_faces or ()}
        curves = {abs(int(curve)) for tag in grown for _dim, curve
                  in gmsh.model.getBoundary([(2, tag)], combined=False,
                                            oriented=False)}
        curves = [curve for curve in curves
                  if grown.issuperset(
                      int(tag) for tag in
                      gmsh.model.getAdjacencies(1, curve)[0])]
        for entities in (gmsh.model.getEntities(3),
                         [(2, tag) for tag in sorted(grown)],
                         [(1, tag) for tag in sorted(curves)]):
            if entities:
                gmsh.model.mesh.clear(entities)

    def read_bare_planes(self, selected, skipped) -> bool:
        self.bare_planes_left = flat_faces.record(self, selected, skipped)
        return self.bare_planes_left

    def refuse_moved_faces(self):
        """DP-8910. No mesh is handed over with a flat patch out of its plane."""
        try:
            flat_faces.check(self)
        except MeshFailure:
            self.clear_layer_mesh()
            raise

    def refuse_crossed_rims(self):
        """Stop a layer too thick to close the patches that grow none.

        DP-7621. Such a patch is meshed inside the rims of the layer tops
        round it, and Gmsh never finishes one whose rims cross each other.
        So the layers are meshed first, without those patches, and their
        outlines are read. The surface pass that follows starts afresh.
        """
        self.fill_layer_scales()
        rebuilt = sorted(getattr(self, 'layer_rebuilt_faces', None) or ())
        if not rebuilt or not self.layer_columns:
            return
        import numpy as np
        from layer_rims import share_that_closes

        gmsh = self.gmsh
        self.clear_layer_mesh()
        self.mesh_surfaces_without(rebuilt)

        def again():
            self.clear_layer_mesh()
            self.mesh_surfaces_without(rebuilt)

        flat_faces.steer(self, again)                        # DP-8910
        tags, places, _params = gmsh.model.mesh.getNodes()
        tags = np.asarray(tags, dtype=np.int64)
        places = np.asarray(places, dtype=float).reshape(-1, 3)
        index = np.zeros(int(tags.max()) + 1, dtype=np.int64)
        index[tags] = np.arange(len(tags))
        # Where each node of a layer top stood on the wall.
        wall = np.arange(len(tags))
        for base, top in self.layer_columns:
            low, high = ([np.asarray(block, dtype=np.int64) for block
                          in gmsh.model.mesh.getElements(2, tag)[2]]
                         for tag in (base, top))
            if [len(block) for block in low] == [len(block) for block in high]:
                for one, other in zip(low, high):
                    wall[index[other]] = index[one]
        worst = None
        for face in rebuilt:
            edges = [np.zeros((0, 2), dtype=np.int64)]
            for _dim, curve in gmsh.model.getBoundary(
                    [(2, face)], combined=False, oriented=False):
                kinds, _tags, nodes = gmsh.model.mesh.getElements(
                    1, abs(int(curve)))
                for kind, block in zip(kinds, nodes):
                    per = gmsh.model.mesh.getElementProperties(kind)[3]
                    edges.append(np.asarray(block, dtype=np.int64)
                                 .reshape(-1, per)[:, :2])
            nodes, edges = np.unique(index[np.concatenate(edges)],
                                     return_inverse=True)
            share = share_that_closes(places[wall[nodes]], places[nodes],
                                      edges.reshape(-1, 2))
            if share is not None and (worst is None or share < worst[0]):
                worst = (share, face, places[nodes].mean(axis=0))
        if worst is not None:
            # A fold in the faces says where the stack is to be thinned; the
            # window's session has no such reading and says the rest.
            measure = getattr(self, 'measure_layer_fit', None)
            if measure is not None:
                measure()
            layers = self.intent.get('layers') or {}
            asked = max(abs(float(row['cumulativeHeights'][-1]))
                        for row in (layers, *(layers.get('stacks') or ()))
                        if row.get('cumulativeHeights'))
            patch = self.surface_patch_name(worst[1])[0]
            carries = worst[0] * asked
            raise LayerFold(
                'the boundary layer does not fit this geometry: beside '
                f'{patch}, which grows none, the layers cross each other '
                f'before they reach the {asked:.6g} m of stack that was '
                f'asked for. The walls carry {carries:.6g} m there. Ask for '
                'a thinner layer, or use a larger cell size.',
                carries=carries, asked=asked, patch=patch,
                at=tuple(round(float(value), 9) for value in worst[2]),
                rims=True)
        self.clear_layer_mesh()

    def periodic_sides_left_bare(self, selected, skipped, layers, stack_of):
        """*selected* and *skipped* with every periodic side moved to skipped.

        DP-6054. A periodic side is no wall: the flow leaves through it and
        comes back through its partner, whose mesh is copied onto it. A layer
        grown on it lands on top of that copy. MEASURED (API pass, duct.step,
        every eligible wall, a translation pair on the two ends): 2,408
        interior faces with both cells on one side, and the publish refused.
        Left bare, the side is rebuilt from the layer's rim like any patch
        without a layer, and ``apply_periodic`` pairs what it became.
        """
        periodic = self.periodic_side_tags()
        dropped = [tag for tag in selected if int(tag) in periodic]
        if not dropped:
            return selected, skipped
        names = sorted({self.surface_patch_name(tag)[0] for tag in dropped})
        note = ('no boundary layer on ' + names_text(names) + ': a side of a '
                'periodic pair is not a wall, its mesh is its partner\'s')
        # The sides left bare, which is what was meant: not a mismatch.
        self.ledger.record('gmsh/boundaryLayers/periodicSidesBare',
                           len(dropped), len(dropped), note=note)
        if (normalise_mode(layers.get('patchMode')) != MODE_ALL_WALLS
                or any(int(tag) in stack_of for tag in dropped)):
            # Asked for by name, so said; "every eligible wall" never meant
            # a periodic side.
            self.warnings.append(note)
        return ([tag for tag in selected if int(tag) not in periodic],
                list(skipped) + dropped)

    def refuse_layers_on_triangles_and_built_in(self, selected, volumes):
        """DP-8477. Layers on an STL and on a built-in kernel solid at once.

        MEASURED (Gmsh 4.15.2): "Could not replace surface 10 in Coherence",
        though either alone is fine. After the layers the kernel looks for
        doubles in one sorted list, and it can not put faces of triangles,
        its own faces and the sides of layers in one order.
        """
        imported = [tag for tag in selected
                    if int(tag) in self.surface_winding]
        made = {int(tag) for volume in self.built_in_volumes(volumes)
                for tag in self.volume_surfaces(volume)
                if int(tag) not in self.surface_winding}
        made = [tag for tag in selected if int(tag) in made]
        if not imported or not made:
            return

        def names(tags):
            return names_text(sorted({
                self.surface_patch_name(tag)[0] for tag in tags}))
        raise LayerPlanRefusal(
            'Gmsh cannot grow boundary layers both on an imported surface '
            f'mesh ({names(imported)}) and on a solid made with the built-in '
            f'kernel ({names(made)}). Make the solid with the OpenCASCADE '
            'kernel, choose the walls of one of the two, or turn boundary '
            'layers off.')

    def layer_height_groups(self, selected, heights, internal=(),
                            outward=None):
        """Split the layer bases by the direction that grows into the fluid.

        DP-55. MEASURED on ``box_with_obstacle.stl``, a 4x4x4 box holed by a
        1x1x1 cube, three layers, every boundary surface selected. All 12
        facets of the inner shell are wound out of the cube, so their normals
        point into the fluid; the outer box's 12 are wound out of the fluid.
        One sign for both put 6258 of 500430 cells inside the obstacle - three
        layers off its 2082 wall faces, plus the twelve tetrahedra that closed
        the corner - 1040 of them at negative volume, and checkMesh named
        every cell that held the inner cap non-closed at an openness of
        exactly 1. A prism's two triangular caps carry all the area in the cap
        direction and cancel; reverse one and the sum equals the sum of the
        magnitudes, which is what openness 1 means. Measured again on the
        two-file form of the same geometry in leg t6-r2 of the Plan 31
        campaign: 2082 open cells, 2082 wrongly oriented face pyramids, 2082
        concave cells, four failed checkMesh checks, and 63.156 m3 of fluid
        where the analytic answer is 63.000.

        *internal* is the CAD route's answer to the same question. The shell
        topology runs on the tessellated route only, so an OCC import arrives
        here with no voids and no windings recorded; the surfaces of every
        shell the outermost one encloses are passed in instead. A nested shell
        can only be a hole by this point, because a multi-volume assembly was
        already refused above.

        DP-71. *internal* alone was never that answer, and reading it as one
        reversed the surfaces it should have left alone. `hole != inverted` is
        two readings and the tessellated route supplies both: a void shell is
        wound out of the solid it cuts, so its normals already point into the
        fluid, and the two readings cancel. `surface_winding` is written by
        the tessellated import and by nothing else, so on the CAD route
        `inverted` was False for every surface in the run and every enclosed
        shell was reversed on the strength of half a test. MEASURED on
        `box_with_cavity.step`: three layers of prisms grown into a spherical
        cavity, 5974 open cells, and 0.0712 m3 of fluid where the analytic
        answer is 0.0568.

        *outward* is the reading that was missing, and it is a measurement
        rather than an inference: for each base, whether the surface's own
        normal -- the direction ``extrudeBoundaryLayer`` follows -- leaves the
        fluid. Where it answers it decides, because it answers the question
        the other two only approach. Probed across the 22 CAD files of the
        catalogue, one of them holed: every surface of every single-solid file
        answers, and every one of them faces out of the fluid.

        The sign the intent carries is kept as the outer shell's direction, so
        a geometry with no holes extrudes exactly as it did before.
        """
        base = list(heights)
        opposite = [-value for value in heights]
        enclosed = {int(tag) for tag in internal}
        measured = dict(outward or {})
        keep, flip = [], []
        for tag in selected:
            if int(tag) in measured:
                (keep if measured[int(tag)] else flip).append(tag)
                continue
            inverted = self.surface_winding.get(int(tag), 1) < 0
            hole = int(tag) in self.void_surfaces or int(tag) in enclosed
            # A void shell and an inverted shell each reverse the normal; both
            # together cancel back to the outer shell's direction.
            (flip if hole != inverted else keep).append(tag)
        groups = []
        if keep:
            groups.append((base, keep, False))
        if flip:
            groups.append((opposite, flip, True))
            # A wall that another body drew bounds no hole.
            drawn_by_other = {
                tag for (_volume, tag), (leaves, hole)
                in getattr(self, 'shared_normals', {}).items()
                if not leaves and not hole}
            both = getattr(self, '_both_sides', None) or ()
            faces_in = self._built_in_walls
            holes = [tag for tag in flip if int(tag) not in both
                     and int(tag) not in faces_in
                     and int(tag) not in self._no_hole_behind
                     and (int(tag) not in measured
                          or int(tag) not in drawn_by_other)]
            if holes:
                self.warnings.append(
                    f'{count_text(len(holes), "boundary layer base")} '
                    f'{agreeing(len(holes), "bounds", "bound")} a hole in the '
                    f'volume and {agreeing(len(holes), "was", "were")} grown '
                    'inwards from it, away from the void')
        return groups

    def stacks_that_meet(self, selected, stack_of, stacks):
        """Which patches with different stacks share an edge.

        Plan 41 GN10. One edge is extruded by one call, and a call carries one
        stack. Patches with unlike stacks that meet on an edge are returned
        as ``(tag, other tag)`` so the failure can name them.
        """
        if len({stack_of.get(int(tag), 0) for tag in selected}) < 2:
            return []
        curves = {int(tag): set(self.surface_curves(tag)) for tag in selected}
        meetings = []
        ordered = [int(tag) for tag in selected]
        for index, tag in enumerate(ordered):
            for mate in ordered[index + 1:]:
                if (stack_of.get(tag, 0) != stack_of.get(mate, 0)
                        and curves[tag] & curves[mate]):
                    meetings.append((tag, mate))
        return meetings

    def volume_label(self, volume):
        """``volume <name>`` or ``volume <tag>`` for a sentence."""
        try:
            name = self.region_name(volume)
        except Exception:                                    # noqa: BLE001
            name = ''
        return f'volume {name}' if name else f'volume {int(volume)}'

    def solid_walls_left_bare(self, selected, skipped, volumes, layers):
        """DP-6739. Under every eligible wall, a solid's own walls grow none.

        A solid needs no boundary layer (the DP-6678 rule the host applies
        to its default). On the FoamCAD ``fc_cht`` the plate's outer walls
        were grown with every eligible wall, so the plate was carved as well
        as the air; the shared interface was left bare and rebuilt twice
        with different rims, and Gmsh refused the overlapping facets.
        MEASURED (Gmsh 4.15.2, side session 2026-12-09): with the plate's
        walls left out, the interface grows into the air (DP-398), 278,046
        cells, 0 inverted. Only where a selected wall bounds a volume that is
        not solid; a person's own selection is kept as they typed it.
        """
        self.solid_walls_bare = []
        if normalise_mode(layers.get('patchMode')) != MODE_ALL_WALLS:
            return selected, skipped
        solid = self.declared_solid_volumes()
        if not solid:
            return selected, skipped
        owners = self.surface_owners(volumes)
        alone = [tag for tag in selected
                 if owners.get(int(tag)) and owners[int(tag)] <= solid]
        if not alone or len(alone) == len(selected):
            return selected, skipped
        dropped = {int(tag) for tag in alone}
        # Narrowed (named with the reason) once the plan's list is started.
        self.solid_walls_bare = sorted(dropped)
        return ([tag for tag in selected if int(tag) not in dropped],
                list(skipped) + list(alone))

    def pointed_walls_left_bare(self, selected, count, pointed) -> bool:
        """DP-8514. Whether none is left when the walls of the tips that Gmsh
        cannot mesh with layers go without; it is said and recorded."""
        if not selected or any(int(tag) not in pointed for tag in selected):
            return False
        names = sorted({self.surface_patch_name(tag)[0] for tag in selected})
        note = (f'no boundary layer was grown on {names_text(names)}: '
                + words(next(iter(pointed.values()))))
        self.warnings.append(note)
        self.ledger.record('gmsh/boundaryLayers/layerCount', count, 0,
                           applied=False, note=note)
        self.statistics['layersDropped'] = {
            'reason': 'pointed_tip', 'patches': names,
            'requestedPatches': names, 'requestedLayers': count, 'note': note}
        return True

    def leave_out_beside_a_normal_sweep(self, selected, count) -> bool:
        """DP-8513. Whether the layers are left out, said and recorded, as a
        body was made with Gmsh's own layer extrusion.

        MEASURED (4.15.2): none grows there, "Could not find extruded node",
        whatever the thickness, the number of layers or the set of normals:
        its faces are made with the layers, not before them. They have no box
        either, which the layers of another body beside it need. (One made
        from flat surfaces is an ordinary extrusion.)
        """
        model = self.gmsh.model
        if not selected or not getattr(self, 'geometry_built', False) \
                or not any('oundary' in str(model.getType(2, tag))
                           for _dim, tag in model.getEntities(2)):
            return False
        note = ('no boundary layer was grown: Gmsh cannot do it in a model '
                'with a body made by extruding a curved surface along its '
                'normals. To get layers, make that body in another way, for '
                'example with Extrude, Revolve or solids')
        names = sorted({self.surface_patch_name(tag)[0] for tag in selected})
        self.warnings.append(note)
        self.ledger.record('gmsh/boundaryLayers/layerCount', count, 0,
                           applied=False, note=note)
        self.statistics['layersDropped'] = {
            'reason': 'extruded_along_the_normals', 'patches': names,
            'requestedPatches': names, 'requestedLayers': count, 'note': note}
        return True

    def narrow(self, tag, reason, note):
        """Leave one asked-for patch without a layer, said and recorded.

        Plan 50 IP28. The narrowest refusal: the patch is named with the
        reason, and every other patch keeps its layer.
        """
        name = self.surface_patch_name(tag)[0]
        self.layer_narrowed.append({'patch': name, 'tag': int(tag),
                                    'reason': reason, 'note': note})
        warning = f'no boundary layer on {name}: {note}'
        # DP-6685: a patch of several surfaces is said once.
        if warning not in self.warnings:
            self.warnings.append(warning)
        self.ledger.record(f'layerPatch:{name}', True, False, applied=False,
                           note=note)

    def standing_sheet_names(self) -> str:
        """The internal faces and baffles of the model, for a sentence."""
        return names_text(sorted(
            repr(str(item.get('name') or '')) for item
            in self.role_surfaces(INTERNAL, BAFFLE)))

    def section_faces(self, surfaces, volumes) -> dict:
        """``{face: the two volumes}`` of the cuts that complete a sheet.

        DP-7400. ``section_rest`` cuts a volume along the rest of a sheet's
        plane. Such a face has no name of its own and lies between two
        volumes of one region; nothing else in a model does.
        """
        if len(volumes) < 2:
            return {}
        owners = self.surface_owners(volumes)
        found = {}
        for tag in surfaces:
            own = {int(volume) for volume in owners.get(int(tag), ())}
            if len(own) != 2 or self.surface_patch_name(tag)[1]:
                continue
            if len({self.region_key(volume) for volume in own}) == 1:
                found[int(tag)] = own
        return found

    def layer_cores(self, volumes, selected):
        """The volumes a selection spanning an assembly grows into.

        Plan 50 IP28 (DP-6437). Every volume a selected patch bounds alone is
        carved. A selected face two volumes share:

        - grows into the one carved volume it bounds, as on a single core
          (DP-398, ``annulus_shell``);
        - grows on neither side when both of its volumes are carved: the
          shared wall is left bare and rebuilt as one plane both cores share.
          MEASURED on Gmsh 4.15.2 (scripts/probe_gmsh_layers_two_volumes.py,
          two pipes end to end): the outer walls of both in one call with
          the shared disc bare meshes conformal (0 open faces, 0 bad cells,
          volume -0.35%), while a shared wall layered on both sides, or on
          one side with the other volume carved too, is "PLC Error: A
          segment and a facet intersect at point" in all four arrangements;
        - is left bare when neither of its volumes is carved: nothing says
          which side it is for.

        A sheet between two parts of one body is no such wall (DP-8061).

        Returns ``(carved volumes, bases kept, {base: volume})``.
        """
        owners = self.surface_owners(volumes)
        cores, by_base = set(), {}
        for tag in selected:
            own = owners.get(int(tag), set())
            if len(own) == 1:
                cores.add(next(iter(own)))
                by_base[int(tag)] = next(iter(own))
        # DP-8310. A volume that only a shared wall names is one as well.
        sided = {}
        for tag, side in sorted(self._wall_sides.items()):
            if side not in cores:
                sided.setdefault(side, int(tag))
                by_base[tag] = side
        cores.update(sided)
        yielded = self.volumes_yielding_a_curved_interface(
            selected, owners, cores)
        for tag, side in sorted(self._wall_sides.items()):
            # It has no other wall for a layer, so on a flat wall as well the
            # volume on the other side goes without.
            for other in owners[tag] & cores - set(sided) - set(yielded):
                if side in sided:
                    yielded[other] = (side, tag)
        cores.difference_update(yielded)
        alone = self.share_the_normals(owners, cores, selected)
        by_base = {base: volume for base, volume in by_base.items()
                   if volume in cores}
        kept = []
        for tag in selected:
            own = owners.get(int(tag), set())
            if len(own) == 1:
                volume = next(iter(own))
                if volume in alone:
                    self.narrow(tag, 'touches_two_layered_volumes', (
                        f'it bounds {self.volume_label(volume)}, which '
                        'touches '
                        + ' and '.join(self.volume_label(other)
                                       for other in alone[volume])
                        + '. These touch each other as well, and layers can '
                        'be grown on both sides of a shared wall for two '
                        f'touching bodies only, so {self.volume_label(volume)}'
                        ' is meshed without a layer'))
                    continue
                if volume in yielded:
                    side, face = yielded[volume]
                    self.narrow(tag, 'beside_layered_interface', (
                        f'it bounds {self.volume_label(volume)}, which meets '
                        f'{self.volume_label(side)} across the '
                        + ('' if side in sided else 'curved ')
                        + f'wall {self.surface_patch_name(face)[0]}; that '
                        f'wall grows its layer into {self.volume_label(side)}'
                        ', and '
                        + ('it can grow one on one side only, so '
                           if side in sided else
                           'a curved wall can neither grow a layer on both '
                           'sides nor be closed with a flat face, so ')
                        + f'{self.volume_label(volume)} is meshed without a '
                        'layer'))
                    continue
                kept.append(tag)
                continue
            inside = sorted(own & cores)
            if len(inside) == 1:
                kept.append(tag)
                by_base[int(tag)] = inside[0]
            elif int(tag) in self._both_sides:
                kept.append(tag)
                by_base[int(tag)] = inside[0]
            elif inside and len({self.region_key(v) for v in inside}) == 1:
                # DP-8061. An internal face or baffle right across one body:
                # its volumes are parts of one region, so it is no wall, and
                # the mesh lacks nothing for having no layer there.
                note = (f'no boundary layer on '
                        f'{self.surface_patch_name(tag)[0]}: it lies inside '
                        f'{self.volume_label(inside[0])}, which grows layers '
                        'on its walls on both sides of it, and is not a wall '
                        'of it')
                if note not in self.warnings:
                    self.warnings.append(note)
                self.ledger.record('gmsh/boundaryLayers/sheetsBare', 1, 1,
                                   note=note)
            elif inside:
                self.narrow(tag, 'shared_by_two_layered_volumes', (
                    'it is the wall between '
                    + ' and '.join(self.volume_label(v) for v in inside)
                    + ', which both grow layers on their other walls; Gmsh '
                    'cannot grow a layer on a wall two layered volumes '
                    'share, so it is rebuilt as one face for both'))
            else:
                self.narrow(tag, 'interface_side_unknown', (
                    'it lies between two volumes and no other ticked wall '
                    'of either says which side the layer is for'))
        extra = sorted(set(self._both_sides) - {int(tag) for tag in kept})
        if extra:
            names = sorted({self.surface_patch_name(tag)[0] for tag in extra})
            self.warnings.append(
                'boundary layers were not asked for on ' + names_text(names)
                + ', where two bodies with layers touch on a part of a wall. '
                'The layers were grown there as well, on both sides, so that '
                'the shared face stays where it is.')
            for tag in extra:
                by_base[tag] = min(self._both_sides[tag])
                self.ledger.record(
                    f'layerPatch:{self.surface_patch_name(tag)[0]}', False,
                    True, note='shared by two bodies with layers: grown on '
                               'both sides, so that it stays where it is')
        self._core_surfaces = {
            int(volume): {int(tag) for tag in self.volume_surfaces(volume)}
            for volume in cores}
        return sorted(cores), kept + extra, by_base

    def share_the_normals(self, owners, cores, selected) -> dict:
        """Which shared faces grow a layer on both sides, and along which
        of Gmsh's two sets of normals each body grows.

        DP-8295. Two bodies touch on a part of a wall of one of them. The
        edge of the shared face belongs to that wall and to a wall of the
        other body, whose layers grow in different directions. Grown
        together, Gmsh takes the mean of the two, and the shared face was
        rebuilt on it: MEASURED on Gmsh 4.15.2, a box of 5 mm on the side of
        one of 10 mm, 0.68 mm of layers: the face lay 0.46 mm inside the big
        one, which had 988.6 of its 1000 mm3 and the small one 136.4 of its
        125. With one set of normals for each body, and the shared face grown
        on from both sides, every body keeps its own volume and nothing ends
        free, also where the small one stands at an edge or a corner of the
        wall (five sizes, six layouts, 0 folded cells).

        There are two sets, so three bodies that all touch each other cannot
        each have one. Under every eligible wall the smallest of them goes
        without layers (taken out of *cores*, and returned with the others);
        a choice of walls is refused.
        """
        self._both_sides, self._normal_set = {}, {}
        alone: dict[int, tuple] = {}
        while True:
            stuck = self._colour_the_bodies(owners, cores, selected)
            if not stuck:
                return alone
            layers = self.intent.get('layers') or {}
            labels = [self.volume_label(volume) for volume in stuck]
            if normalise_mode(layers.get('patchMode')) != MODE_ALL_WALLS \
                    or layers.get('stacks'):
                raise LayerPlanRefusal(
                    'boundary layers were asked for in ' + names_text(labels)
                    + ', which all touch each other. Layers can be grown on '
                    'both sides of a shared wall for two touching bodies '
                    'only: leave the walls of one of them without layers')
            solid = self.declared_solid_volumes()
            last = min(stuck, key=lambda volume: (
                volume not in solid, self._size_of(volume), volume))
            alone[last] = tuple(v for v in stuck if v != last)
            cores.discard(last)

    def _size_of(self, volume) -> float:
        try:
            return float(self.gmsh.model.occ.getMass(3, int(volume)))
        except Exception:                        # noqa: BLE001 - not OCC
            return sum(self.surface_area(tag)
                       for tag in self.volume_surfaces(volume))

    def _colour_the_bodies(self, owners, cores, selected) -> list:
        """Fill ``_both_sides`` and ``_normal_set``, or name the bodies
        that two sets of normals are not enough for."""
        self._both_sides, self._normal_set = {}, {}
        chosen = {int(tag) for tag in selected}
        touching: dict[int, dict] = {}
        moves = set()
        for tag, own in sorted(owners.items()):
            if len(own) != 2 or not own <= cores:
                continue
            one, other = sorted(own)
            try:
                box = self.gmsh.model.getBoundingBox(2, tag)
                self._square_to(tag)
            except Exception:                    # noqa: BLE001 - cannot ask
                continue
            if self.region_key(one) == self.region_key(other):
                # One body in two parts: no wall, and one set for both.
                kind = 'one body'
            elif not self.patch_lies_in_a_plane(tag, box) \
                    or self._level_neighbours(tag, [
                        face for volume in own for face in
                        self.volume_surfaces(volume) if int(face) not in chosen
                        and len(owners.get(int(face), ())) == 1]):
                continue        # curved, or in the plane of a bare patch
            else:
                kind = 'contact'
                if self._layers_move(tag, own, chosen, owners):
                    moves.update(own)
            touching.setdefault(one, {})[int(tag)] = (other, kind)
            touching.setdefault(other, {})[int(tag)] = (one, kind)
        for number, (one, other) in enumerate(
                self._layers_from_one_edge(owners, cores, chosen), start=1):
            moves.update((one, other))
            touching.setdefault(one, {})[-number] = (other, 'edge')
            touching.setdefault(other, {})[-number] = (one, 'edge')
        for start in sorted(moves):
            if start in self._normal_set:
                continue
            self._normal_set[start] = 0
            queue, came = [start], {start: None}
            for volume in queue:
                for tag, (other, kind) in sorted(touching[volume].items()):
                    wanted = self._normal_set[volume] ^ (kind != 'one body')
                    if other not in self._normal_set:
                        self._normal_set[other] = wanted
                        came[other] = volume
                        queue.append(other)
                    elif self._normal_set[other] != wanted:
                        return self._ring(came, volume, other)
                    if kind == 'contact':
                        self._both_sides[tag] = tuple(sorted((volume, other)))
        return []

    def _layers_from_one_edge(self, owners, cores, chosen) -> list:
        """The pairs of bodies with no wall in common whose layers start at
        one edge and go different ways.

        DP-8501. A box stands out of a duct, cut with Fragment: the part of
        it in the duct lies between the two others, which have the rim of the
        opening in common and no face. Where the walls between are ticked too,
        as they are when they have names, the rim had the mean of four
        directions: MEASURED on Gmsh 4.15.2, 365 pairs of faces went through
        each other at any thickness, and no mesh was made.
        """
        joined = {tuple(sorted(own)) for own in owners.values()
                  if len(own) == 2}
        grown_in = {face: next(iter(owners[face] & cores))
                    for face in sorted(chosen)
                    if len(owners.get(face, set()) & cores) == 1}
        if set(combinations(sorted(set(grown_in.values())), 2)) <= joined:
            return []
        beside: dict[int, dict] = {}
        for face, volume in grown_in.items():
            for curve in self._outline(face):
                beside.setdefault(int(curve), {}).setdefault(
                    volume, []).append(face)
        found = set()
        for curve, bodies in sorted(beside.items()):
            for one, other in combinations(sorted(bodies), 2):
                if (one, other) in joined or (one, other) in found:
                    continue
                ways = []
                for volume in (one, other):
                    grown = [self._grows_along(face, volume, curve)
                             for face in bodies[volume]]
                    if None in grown:
                        break
                    way = [sum(part) for part in zip(*grown)]
                    size = math.hypot(*way)
                    ways.append([part / size for part in way]
                                if size > 1e-6 else way)
                if len(ways) == 2 and math.dist(*ways) > self.CONTACT_MOVES:
                    found.add((one, other))
        return sorted(found)

    @staticmethod
    def _ring(came, one, other) -> list:
        """The bodies on the ways from *one* and *other* to where they
        meet."""
        ways = []
        for volume in (one, other):
            way = [volume]
            while came[way[-1]] is not None:
                way.append(came[way[-1]])
            ways.append(way)
        meet = next(volume for volume in ways[0] if volume in ways[1])
        return sorted({*ways[0][:ways[0].index(meet) + 1],
                       *ways[1][:ways[1].index(meet)]})

    #: How far out of its plane, as a part of the thickness, the layers on
    #: the walls around a shared face may take its edge.
    CONTACT_MOVES = 0.05

    def _layers_move(self, tag, own, chosen, owners) -> bool:
        """Whether layers on the walls around a shared face leave its
        plane, at the middle of any of its edges."""
        flat = self._square_to(tag)
        if not flat:
            return False
        sides = [(int(face), int(volume)) for volume in own
                 for face in self.volume_surfaces(volume)
                 if int(face) != int(tag) and int(face) in chosen
                 and len(owners.get(int(face), ())) == 1]
        for curve in self._outline(tag):
            way = [0.0, 0.0, 0.0]
            for face, volume in sides:
                if curve in self._outline(face):
                    grows = self._grows_along(face, volume, curve)
                    if grows is None:
                        return False
                    way = [a + b for a, b in zip(way, grows)]
            length = math.hypot(*way)
            if length > 1e-6 and abs(sum(
                    a * b for a, b in zip(way, flat))) \
                    > self.CONTACT_MOVES * length:
                return True
        return False

    def _grows_along(self, face, volume, curve):
        """The direction into *volume*, square to *face*, at the middle of
        its edge *curve*. ``None`` where the solid cannot be asked."""
        model = self.gmsh.model
        if self.surface_winding:
            # As `layer_height_groups` reads a surface of the import.
            leaves = ((int(face) in self.void_surfaces)
                      == (self.surface_winding.get(int(face), 1) < 0))
            normal = self._square_to(face, curve)
            return normal and [-value if leaves else value
                               for value in normal]
        leaves = self.outward_normals([face], [volume]).get(int(face))
        if leaves is None:
            return None
        low, high = model.getParametrizationBounds(1, int(curve))
        point = model.getValue(1, int(curve), [(low[0] + high[0]) / 2])
        normal = model.getNormal(int(face), model.getParametrization(
            2, int(face), list(point)))
        return [-float(value) if leaves else float(value) for value in normal]

    def _square_to(self, tag, curve=None):
        """The normal of a flat face; of an imported one the mean over its
        triangles, or over those that stand on *curve*."""
        if not self.surface_winding:
            return self.patch_plane(tag)[0]
        mesh = self.gmsh.model.mesh
        rim = None if curve is None else {int(node) for node in mesh.getNodes(
            1, int(curve), includeBoundary=True)[0]}
        total = [0.0, 0.0, 0.0]
        for triple in self._surface_triangles_ordered(int(tag)):
            if rim is not None and len(rim.intersection(triple)) < 2:
                continue
            one, two, three = (mesh.getNode(node)[0] for node in triple)
            u = [b - a for a, b in zip(one, two)]
            v = [b - a for a, b in zip(one, three)]
            total = [total[k] + u[k - 2] * v[k - 1] - u[k - 1] * v[k - 2]
                     for k in range(3)]
        size = math.hypot(*total)
        return [value / size for value in total] if size else None

    def _grows_into(self, tag, by_base) -> tuple:
        """The volumes the layers on *tag* grow into."""
        return self._both_sides.get(int(tag)) or (by_base.get(int(tag)),)

    def rounds_of_layers(self, selected, by_base, outward, outward_of):
        """``(walls, which way each faces, second set)`` for each set of
        normals the layers are grown along (DP-8295)."""
        if not any(self._normal_set.values()):
            return [(list(selected), outward, False)]
        found = []
        for number in (0, 1):
            here, facing = [], {}
            for tag in selected:
                for volume in self._grows_into(tag, by_base):
                    if self._normal_set.get(volume, 0) == number:
                        here.append(tag)
                        side = outward_of.get(int(volume)) or {}
                        if int(tag) in side:
                            facing[int(tag)] = side[int(tag)]
            found.append((here, facing, bool(number)))
        return found

    def volumes_yielding_a_curved_interface(self, selected, owners, cores):
        """``{volume: (side, face)}``: volumes that give up their layer.

        DP-6685. MEASURED on ``multiregion/jacketed_pipe`` (two STL bodies
        sharing the bore), Gmsh 4.15.2, the layer page's default (every
        eligible wall): the fluid core asks for its two end discs and the
        bore, the jacket for its outer wall, its two rings and the bore. The
        bore bounds two layered volumes, so :meth:`layer_cores` left it bare
        to be rebuilt as one plane both share -- but the bore is a tube, no
        plane stands in for it, and both volumes' layers then ended on it
        (DP-6439): the run was refused, "boundary layers asked for in 2
        volumes at once". Growing it on both sides, or on one side with the
        other volume carved as well, is "PLC Error" (DP-6437's probe).

        What does mesh is the bore grown into one volume and the other left
        whole, as on a single core (DP-398; DP-2876 measured 3 layers on the
        fluid side of this model with 0 cells below SICN 0.1). So a selected
        curved face two layered volumes share grows into one of them, and
        the other volume gives up its layer, said per patch. The side kept:

        1. the volume that this wall's layer is for keeps it, where something
           says so (:meth:`sides_of_shared_walls`): a volume declared solid
           (``shellRoles``, the Volumes page) yields to the other;
        2. otherwise the volume this face is the larger part of the boundary
           of keeps it -- a channel or core is bounded mostly by the wall it
           shares with the body around it (jacketed_pipe: the bore is 91% of
           the fluid's boundary, 36% of the jacket's);
        3. ties go to the lower volume tag, so the choice is repeatable.

        A flat shared face keeps the shipped rule (bare, one plane for both).
        """
        yielded = {}
        if len(cores) < 2:
            return yielded
        solid = self.declared_solid_volumes()
        for tag in selected:
            own = owners.get(int(tag), set())
            pair = sorted(set(own) & set(cores) - set(yielded))
            if len(pair) != 2 or len(own) != 2:
                continue
            try:
                box = self.gmsh.model.getBoundingBox(2, int(tag))
            except Exception:                    # noqa: BLE001 - cannot ask
                continue
            if self.patch_lies_in_a_plane(int(tag), box):
                continue
            first, second = pair
            if self._wall_sides.get(int(tag)) in pair:
                side = self._wall_sides[int(tag)]
            elif (first in solid) != (second in solid):
                side = second if first in solid else first
            else:
                face = self.surface_area(int(tag))
                shares = {}
                for volume in pair:
                    total = sum(self.surface_area(int(item))
                                for item in self.volume_surfaces(volume))
                    shares[volume] = face / total if total > 0 else 0.0
                side = max(pair, key=lambda volume: (shares[volume],
                                                     -int(volume)))
            other = first if side == second else second
            yielded[other] = (side, int(tag))
        return yielded

    def declared_solid_volumes(self):
        """Volume tags whose shell the job declared solid (``shellRoles``),
        and (DP-6739) those ``solidVolumes`` names through ``volumeNames``."""
        record = (getattr(self, 'statistics', None) or {}).get(
            'tessellatedImport') or {}
        found = set()
        job = getattr(self, 'job', None) or {}
        solid_names = {str(name) for name in job.get('solidVolumes') or ()}
        if solid_names:
            # DP-8310. As the volumes publish: `volumeNames` counts the
            # volumes of one file, so with two files it called the body the
            # fluid (C31-04).
            names = {**(job.get('volumeNames') or {}), **{
                str(tag): name for tag, name in (getattr(
                    self, 'entity_volume_names', None) or {}).items()}}
            for tag, name in names.items():
                if str(name) in solid_names:
                    try:
                        found.add(int(tag))
                    except (TypeError, ValueError):
                        continue
        for shell in record.get('shells') or ():
            if str(shell.get('role') or '').lower() != 'solid':
                continue
            try:
                found.add(int(shell.get('volume')))
            except (TypeError, ValueError):
                continue
        return found

    def surface_area(self, tag):
        """The area of one surface: its mesh, else the CAD kernel, else 0."""
        gmsh = self.gmsh
        try:
            kinds, _tags, nodes = gmsh.model.mesh.getElements(2, int(tag))
            node_tags, flat, _params = gmsh.model.mesh.getNodes(
                2, int(tag), includeBoundary=True)
        except Exception:                        # noqa: BLE001 - no mesh
            kinds, nodes, node_tags, flat = (), (), (), ()
        points = {int(node): (flat[3 * index], flat[3 * index + 1],
                              flat[3 * index + 2])
                  for index, node in enumerate(node_tags)}
        area = 0.0
        for kind, block in zip(kinds, nodes):
            try:
                facts = gmsh.model.mesh.getElementProperties(kind)
            except Exception:                    # noqa: BLE001
                continue
            shape, per = str(facts[0]), int(facts[3])
            corners = 3 if shape.startswith('Triangle') else (
                4 if shape.startswith('Quadrilateral') else 0)
            if not corners:
                continue
            block = [int(item) for item in block]
            for index in range(0, len(block) - per + 1, per):
                face = [points.get(item) for item in
                        block[index:index + corners]]
                if any(corner is None for corner in face):
                    continue
                for step in range(1, corners - 1):
                    a, b, c = face[0], face[step], face[step + 1]
                    u = [b[i] - a[i] for i in range(3)]
                    v = [c[i] - a[i] for i in range(3)]
                    cross = (u[1] * v[2] - u[2] * v[1],
                             u[2] * v[0] - u[0] * v[2],
                             u[0] * v[1] - u[1] * v[0])
                    area += 0.5 * math.sqrt(sum(x * x for x in cross))
        if area > 0.0:
            return area
        try:
            return float(gmsh.model.occ.getMass(2, int(tag)))
        except Exception:                        # noqa: BLE001 - not OCC
            return 0.0

    def rebuild_each_core(self, carved, skipped, boxes, columns, by_base,
                          planes_out, section=(), whole=()):
        """Close every carved volume across its own un-layered patches.

        Plan 50 IP28 (DP-6437). The rim is read per volume, from that
        volume's own layer tops -- read across all tops, the edge where two
        volumes' layers meet at a shared bare face is owned by two tops and
        is no rim at all. A plane two volumes leave the same rim for is
        built once (``_plane_cache``). Fills *planes_out* with each volume's
        planes and returns ``{plane: curves}`` for the naming pass.
        """
        self._plane_cache = {}
        # DP-6680. What `rebuild_touching_unextruded` builds is shared across
        # the volumes, as the planes are, so a face two of them share is
        # built once, from the same new edges.
        self._touching_shared = {'points': {}, 'edges': {}, 'faces': {}}
        rebuilt = {}
        framed = self._faces_in_a_neighbours_layer(carved, skipped, columns,
                                                   by_base)
        try:
            for volume in carved:
                own = self._core_surfaces.get(int(volume), set())
                inside = framed.get(int(volume), {})
                here = [tag for tag in skipped if int(tag) in own
                        and int(tag) not in inside]
                stay = [tag for tag in whole if int(tag) in own]
                planes_out[int(volume)] = list(stay)
                if not here:
                    continue
                pairs = [(base, top) for base, top in columns
                         if self._top_side.get(
                             int(top), by_base.get(int(base))) == int(volume)]
                tops = [int(top) for _base, top in pairs]
                own_boxes = {tag: boxes[tag] for tag in here}
                if {int(tag) for tag in here} & set(section):
                    # DP-7400. The sheet and the rest of its plane are flat
                    # together, so one plane would close the rim of both: the
                    # sheet kept 9 of its faces (MEASURED, a plate on the
                    # floor of a duct). Each is closed on its own instead.
                    made = self.rebuild_touching_unextruded(
                        here, tops, own_boxes, pairs, remove=False,
                        section=section)
                    if not made:
                        raise MeshFailure(
                            'the boundary layer could not be closed beside '
                            + self.standing_sheet_names() + ', which stands '
                            'on the walls inside the volume. Mesh this '
                            'geometry without boundary layers, or move the '
                            'surface clear of the walls.')
                elif stay and not inside:
                    made = self.rebuild_touching_unextruded(
                        here, tops, own_boxes, pairs, remove=False,
                        kept={curve for face in stay
                              for curve in self._outline(face)})
                    if not made:
                        raise MeshFailure(self._not_closed_on(here))
                elif inside:
                    made = self.rebuild_touching_unextruded(
                        here, tops, own_boxes, pairs, remove=False,
                        kept={curve for face in [*inside, *stay]
                              for curve in self._outline(face)})
                    if not made:
                        raise MeshFailure(
                            'the boundary layer could not be closed on '
                            + names_text(sorted({self.surface_patch_name(tag)[0]
                                                for tag in here}))
                            + ', where another body with layers of its own '
                            'stands on a part of the same face. Turn layers '
                            'off on one of the two bodies')
                else:
                    made = self.rebuild_unextruded(here, tops, own_boxes,
                                                   pairs, remove=False)
                planes_out[int(volume)] += list(made)
                rebuilt.update(made)
            for volume, faces in framed.items():
                for face, over in faces.items():
                    rims = {curve for curve, _lateral in over}
                    closed = [plane for plane, ring in rebuilt.items()
                              if {abs(int(curve)) for curve in ring} == rims]
                    closed += [lateral for _curve, lateral in over]
                    planes_out[volume] += closed
                    self.layer_replacements.setdefault(face, []).extend(
                        int(tag) for tag in closed)
        finally:
            self._plane_cache = None
            shared, self._touching_shared = self._touching_shared, None
        if skipped:
            self.remove_unextruded(skipped)
            self.remove_replaced_bare_edges(shared['edges'], shared['points'])
        return rebuilt

    def _outline(self, tag) -> set:
        return {abs(int(curve)) for curve in self.surface_curves(tag)}

    def _faces_in_a_neighbours_layer(self, carved, skipped, columns,
                                     by_base) -> dict:
        """``{volume: {face: [(rim, lateral)]}}``: the bare faces of a volume
        whose every edge is an edge of layers grown in another volume only.

        DP-8190. A small body stands on a side of a big one, and the rest of
        that side is an inlet. The layers of the small body end on the face
        they share: it is their ends and the plane inside them, on both
        sides. The big body was closed with a face of its own over it, and
        the two lay on each other: "the layer grew into itself".
        """
        walls: dict[int, set] = {}
        for base, top in columns:
            walls.setdefault(self._top_side.get(
                int(top), by_base.get(int(base))), set()).update(
                    self._outline(base))
        found: dict[int, dict] = {}
        for tag in skipped:
            edges = self._outline(tag)
            sides = [int(volume) for volume in carved if int(tag)
                     in self._core_surfaces.get(int(volume), set())]
            if len(sides) != 2 or not edges:
                continue
            for volume, other in (sides, sides[::-1]):
                own, others = (walls.get(side, set()) for side in (volume,
                                                                   other))
                beside = (self._level_neighbours(tag, [
                    face for face in skipped if int(face) != int(tag)
                    and int(face) in self._core_surfaces[volume]
                    and self._outline(face) & (edges - own)])
                    if edges & own and edges <= others else [])
                if beside:
                    # One column of cells stands on a corner, for both
                    # bodies: the ends of their layers would cross here.
                    raise LayerPlanRefusal(
                        'the boundary layer cannot be closed on '
                        + names_text(sorted({self.surface_patch_name(face)[0]
                                            for face in beside}))
                        + ': another body with layers of its own stands on '
                        'that face, up to a wall with layers. Grow layers on '
                        'that face too, or turn them off on the walls of one '
                        'of the two bodies')
                if edges <= walls.get(other, set()) \
                        and not edges & walls.get(volume, set()):
                    tops = [int(top) for base, top in columns
                            if self._top_side.get(
                                int(top), by_base.get(int(base))) == other]
                    over = {base: (curve, lateral) for base, curve, lateral, _
                            in self._laterals_of(tops)}
                    if edges <= set(over):
                        found.setdefault(volume, {})[int(tag)] = [
                            over[edge] for edge in sorted(edges)]
        return found

    def _laterals_of(self, tops):
        """``(base, rim, lateral, sides)`` of every end face of the layers
        under *tops*: the edge of the wall it stands on, the edge over that,
        and its edges but the rim."""
        model = self.gmsh.model

        def ends(curve):
            return {abs(int(point)) for _dim, point in model.getBoundary(
                [(1, int(curve))], oriented=False, combined=False,
                recursive=False)}

        for curve in [int(curve) for curve in self.rim_owners(tops)]:
            upper = ends(curve)
            for lateral in model.getAdjacencies(1, curve)[0]:
                if int(lateral) in tops:
                    continue
                sides = [abs(int(other)) for _dim, other in model.getBoundary(
                    [(2, int(lateral))], oriented=False, recursive=False)
                    if abs(int(other)) != curve]
                bases = [other for other in sides if not ends(other) & upper]
                if len(bases) == 1:
                    yield bases[0], curve, int(lateral), sides

    def walls_beside_curved_bare_patches(self, selected, skipped, shells):
        """Leave bare every wall whose shell has a curved bare patch.

        Plan 50 IP28 (DP-6439). The opening a layer leaves on a patch that
        grows none is closed with a plane, so a curved patch cannot be left
        bare beside a layer. Gmsh 4.15.2 offers no other closure: MEASURED
        (scripts/probe_gmsh_layers_curved_open_patch.py, a plenum with both
        discs layered and the curved side bare) handing the original curved
        side to the core is "PLC Error: A segment and a facet intersect at
        point", and filling the band between the two rims with
        ``geo.addSurfaceFilling`` is "Cannot interpolate ruled surface with
        discrete bounding curves". DP-90 refused the whole run.

        Leaving a neighbouring wall bare does not help: the bare region then
        holds the curved patch and the wall, and its rim is no flatter. What
        can be closed is a shell with no layer at all -- it is kept whole
        (DP-124, DP-127). So every wall of a shell where a layered wall meets
        a curved bare patch is left bare and named, and the walls of every
        other shell keep their layers.
        """
        if not skipped:
            return selected, skipped
        chosen = {int(tag) for tag in selected}
        curved = []
        self._curved_bare, self._curved_ends = curved, []
        for tag in skipped:
            try:
                box = self.gmsh.model.getBoundingBox(2, tag)
            except Exception:                    # noqa: BLE001 - cannot ask
                continue
            if not self.patch_lies_in_a_plane(tag, box):
                curved.append(tag)
        if not curved:
            return selected, skipped
        # DP-8558. The patches that were chosen and go without all the same.
        bare = {item['patch'] for item in getattr(
            self, 'layer_narrowed', ())}
        curves = {}
        for shell in shells:
            for tag in shell:
                curves[int(tag)] = set(abs(int(c))
                                       for c in self.surface_curves(tag))
        dropped = set()
        for shell in shells:
            members = {int(tag) for tag in shell}
            bent = [int(tag) for tag in curved if int(tag) in members]
            if not bent or not members & chosen:
                continue
            # DP-8318. Only a curved patch that a layered wall itself meets
            # is in the way. One behind flat bare patches stays as it is
            # (:meth:`bare_faces_out_of_reach`): the bore of a tube, ticked
            # alone, grew no layer for the outside of the tube. A wall of
            # another volume counts where bare patches lead to this one's.
            walls = set().union(*(curves[tag] for tag in members & chosen))
            reach, before = set(walls), None
            while before != len(reach):
                before = len(reach)
                for tag in members - chosen:
                    if curves[tag] & reach:
                        reach |= curves[tag]
            every = set().union(*(curves.get(tag, set()) for tag in chosen))
            bent = [tag for tag in bent if curves[tag] & walls
                    or curves[tag] & every and curves[tag] & reach
                    or self._shares_a_corner(tag, members & chosen)]
            if not bent:
                continue
            names = sorted({self.surface_patch_name(tag)[0] for tag in bent})
            self._curved_ends = sorted({*self._curved_ends, *names})
            for tag in sorted(members & chosen):
                self.narrow(tag, 'ends_on_curved_patch_left_bare'
                            if bare & set(names) else 'ends_on_curved_patch', (
                    'its layer would end on ' + names_text(names) + ', which '
                    'grows no layer and is not flat; the opening a layer '
                    'leaves can only be closed with a flat face, so the '
                    'walls of that boundary are meshed without a layer'))
                dropped.add(tag)
        if not dropped:
            return selected, skipped
        return ([tag for tag in selected if int(tag) not in dropped],
                list(skipped) + [tag for tag in selected
                                 if int(tag) in dropped])

    def _shares_a_corner(self, tag, walls) -> bool:
        corners = self._corners(tag)
        return any(corners & self._corners(wall) for wall in walls)

    def _not_closed_on(self, faces) -> str:
        return ('the boundary layer could not be closed on ' + names_text(
            sorted({self.surface_patch_name(tag)[0] for tag in faces}))
            + '. Grow layers on every wall of that volume, or turn layers off')

    def bare_faces_out_of_reach(self, selected, skipped) -> list:
        """The bare faces that no layered wall meets, where one of them is
        curved and a flat bare face lies between it and the layer (DP-8318).

        They stay as they are, and the flat faces beside them are closed from
        the rim of the layer to the edges that stay. A boundary without any
        layer is no matter of this rule: it is kept whole as it was.
        """
        skipped = [int(tag) for tag in skipped]
        curved = {int(tag) for tag in getattr(self, '_curved_bare', ())
                  } & set(skipped)
        if not curved or not selected:
            return []
        walls = set().union(*(self._outline(tag) for tag in selected))
        bare = {tag: self._outline(tag) for tag in skipped}
        found, met = set(), [tag for tag in bare if bare[tag] & walls]
        while met:
            edges = bare[met.pop()]
            for tag in bare:
                if tag not in found and bare[tag] & edges \
                        and not bare[tag] & walls:
                    found.add(tag)
                    met.append(tag)
        if not found & curved:
            return []
        return sorted(tag for tag in found
                      if not self._shares_a_corner(tag, selected))

    def record_narrowed(self, stacks, stack_of):
        """Publish the patches asked for and left without a layer.

        Plan 50 IP28. Adds ``statistics.layers.notGrownByPatch``:
        ``{patch: {reason, requestedLayers, note}}``. The coverage document
        turns each into a ``not grown`` row.
        """
        if not self.layer_narrowed:
            return
        self.statistics['layers']['notGrownByPatch'] = {
            item['patch']: {
                'reason': item['reason'],
                'requestedLayers': stacks[stack_of.get(item['tag'], 0)][
                    'count'],
                'note': item['note']}
            for item in self.layer_narrowed}

    def touching_stack_leads(self, meetings, stack_of, stacks):
        """For every stack that touches another, the stack its call follows.

        Plan 50 IP28 (DP-6438). Stacks joined by a shared edge, directly or
        through a third, are one group and one call. The group's lead -- whose
        layer count, spacing, elements per layer and cell shape the call
        carries -- is the stack with the most layers, then the most elements
        per layer, then the lowest number (the list's stack is 0). Returns
        ``{stack number: lead number}`` for grouped stacks only.
        """
        parent = {}

        def root(number):
            while parent.get(number, number) != number:
                number = parent[number]
            return number
        for tag, mate in meetings:
            one = root(stack_of.get(int(tag), 0))
            other = root(stack_of.get(int(mate), 0))
            if one != other:
                parent[max(one, other)] = min(one, other)
        groups = {}
        for number in {stack_of.get(int(tag), 0)
                       for pair in meetings for tag in pair}:
            groups.setdefault(root(number), set()).add(number)
        leads = {}
        for members in groups.values():
            chosen = min(members, key=lambda number: (
                -stacks[number]['count'], -stacks[number]['elements'], number))
            for number in members:
                leads[number] = chosen
        return leads

    def layer_scale_view(self, tags, scales, total, spots, radius,
                         later=False):
        """A scalar view that scales one call's stack node by node, or -1.

        Plan 50 IP28. *scales* is each base's total thickness over the
        call's; *spots* are ``[x, y, z, thickness, patch]`` places where an
        earlier attempt folded and the stack is cut to *thickness*. MEASURED
        (scripts/probe_gmsh_layers_local_thickness.py): the view must cover
        every base node, so it is an octree over the whole model.

        DP-7725. A view that tells walls apart is made here and filled by
        :meth:`fill_layer_scales`: it is read off the nodes of the walls, and
        nothing is meshed yet. It used to be left out for want of nodes, so
        every wall got the thickness of the leading stack.

        DP-8910. *later* is a call whose directions `flat_faces.steer` may
        have to give: it has a view, and nothing but 1 in it until then.
        """
        uniform = all(abs(scales.get(abs(int(tag)), 1.0) - 1.0) < 1e-12
                      for tag in tags)
        if uniform and not spots and not later:
            return -1
        gmsh = self.gmsh
        caps = [(float(spot[0]), float(spot[1]), float(spot[2]),
                 min(1.0, float(spot[3]) / total)) for spot in spots]
        if caps and radius <= 0.0:
            radius = 3.0 * total
        view = gmsh.view.add('foammesh-layer-scale')
        self.layer_scale_views.append(view)
        self.layer_view_walls = {
            **getattr(self, 'layer_view_walls', {}), view: len(tags)}
        index = int(gmsh.view.getIndex(view))
        if uniform and not later and not self.layer_scales_due:
            self.write_layer_scale(view, (), caps, radius)
        else:
            # Room before it for the views a session may gain meanwhile. A
            # view after one that is made again is made again with it.
            index += self.LAYER_VIEW_ROOM
            self.layer_scales_due.append(
                (view, index, {} if uniform else {
                    abs(int(tag)): scales.get(abs(int(tag)), 1.0)
                    for tag in tags}, caps, radius))
        return index

    #: Places kept free in Gmsh's list of views before a view of the layers.
    LAYER_VIEW_ROOM = 20

    def write_layer_scale(self, view, samples, caps, radius):
        """The field of :mod:`layer_scale` as the list data of *view*."""
        from layer_scale import fitted_leaves, list_data
        field, leaves = fitted_leaves(
            samples, caps, radius, self.gmsh.model.getBoundingBox(-1, -1),
            getattr(self, 'layer_view_walls', {}).get(view, 1))
        self.gmsh.view.addListData(view, 'SH', *list_data(leaves))
        if caps and field.radius > radius:
            wider = (
                'the model has so many small surfaces that the boundary layer '
                f'is thin up to {field.radius:.4g} m around each place where '
                f'it folded, not {radius:.4g} m: Gmsh would need too much '
                'memory for less')
            if wider not in self.warnings:
                self.warnings.append(wider)
        return field

    def fill_layer_scales(self):
        """Give every wall of a shared extrusion its own thickness.

        DP-7725. Gmsh reads the view when it meshes the surfaces, at the
        nodes of the walls the layers stand on. So those walls alone are
        meshed first, the view is written from their nodes, and the surface
        pass that follows starts afresh.
        """
        due = getattr(self, 'layer_scales_due', None) or ()
        if not due:
            return
        gmsh = self.gmsh
        walls = {tag for _view, _index, scales, _caps, _radius in due
                 for tag in scales}
        if walls:
            self.place_layer_views(due)
            self.clear_layer_mesh()
            self.mesh_surfaces_without(
                [tag for _dim, tag in gmsh.model.getEntities(2)
                 if int(tag) not in walls])
        missed = 0
        self.place_layer_views(due)
        for view, _index, scales, caps, radius in due:
            nodes, middles = {}, []
            for tag, value in scales.items():
                tags, places, _params = gmsh.model.mesh.getNodes(
                    2, tag, includeBoundary=True)
                place = {int(node): places[3 * index:3 * index + 3]
                         for index, node in enumerate(tags)}
                for node, here in place.items():
                    # An edge two walls share is extruded once: the thinner.
                    known = nodes.get(node)
                    if known is None or value < known[3]:
                        nodes[node] = (*here, value)
                # The middles of the faces too: the wall is meshed again, and
                # not node for node where several threads mesh it.
                for kind, _tags, corners in zip(
                        *gmsh.model.mesh.getElements(2, tag)):
                    per = gmsh.model.mesh.getElementProperties(kind)[3]
                    for index in range(0, len(corners), per):
                        face = [place[int(node)] for node
                                in corners[index:index + per]]
                        middles.append((*(sum(axis) / per
                                          for axis in zip(*face)), value))
            if scales and not nodes:
                raise MeshFailure(
                    'the walls with a layer stack of their own could not be '
                    'meshed before the others, so their layers could not be '
                    'given the thickness asked for')
            missed += self.write_layer_scale(
                view, [*nodes.values(), *middles], caps, radius).missed
        if missed:
            self.warnings.append(
                f'{count_text(missed, "node")} where walls with different '
                'layer stacks meet got the thickness of the wall beside it')
        self.clear_layer_mesh()

    def place_layer_views(self, due):
        """Make each view of *due* afresh, at its place in Gmsh's list.

        The extrusion names its view by that place, and views come and go in a
        session: a size field built again, a plugin result. Empty views fill
        the places before it. MEASURED (4.15.2): a view Gmsh has read once and
        that is then written again is read as if it held nothing, so it is
        made new for every pass.
        """
        if not due:
            return
        views = self.gmsh.view
        own = {*self.layer_scale_fillers, *(view for view, *_rest in due)}
        for tag in [int(tag) for tag in views.getTags()]:
            if tag in own:
                views.remove(tag)
        self.layer_scale_fillers = []
        for view, index, *_rest in due:
            while len(views.getTags()) < index:
                # Never the tag of a view still to come.
                tag = 1 + max([*own, *(int(t) for t in views.getTags())])
                own.add(tag)
                self.layer_scale_fillers.append(
                    views.add('foammesh-layer-scale', tag))
            views.add('foammesh-layer-scale', view)
            if int(views.getIndex(view)) != index:
                raise MeshFailure(
                    'the session holds too many plugin results for the walls '
                    'to be given the layer thickness they ask for; remove '
                    'the plugin results and mesh the case again')

    def mesh_surfaces_without(self, hidden):
        """One surface pass that leaves the *hidden* surfaces empty."""
        gmsh = self.gmsh
        # A patch the person has hidden stays hidden.
        shown = [(2, tag) for tag in hidden
                 if gmsh.model.getVisibility(2, tag)]
        only = gmsh.option.getNumber('Mesh.MeshOnlyVisible')
        gmsh.model.setVisibility(shown, 0)
        gmsh.option.setNumber('Mesh.MeshOnlyVisible', 1)
        try:
            mesh(gmsh, 2)
        finally:
            gmsh.option.setNumber('Mesh.MeshOnlyVisible', only)
            gmsh.model.setVisibility(shown, 1)

    def record_stack_groups(self, selected, stack_of, stacks, leads):
        """Say what each patch was grown with where stacks shared a call.

        Plan 50 IP28 (DP-6438). Adds ``grownByPatch`` (the layer count,
        elements per layer, first height and total thickness each patch was
        grown with) and ``stackGroups`` (the stacks that shared a call, their
        patches and the lead whose count and spacing the call carried).
        ``requestedByPatch`` keeps what was asked.
        """
        record = self.statistics['layers']
        grown = {}
        for tag in selected:
            own = stacks[stack_of.get(int(tag), 0)]
            number = stack_of.get(int(tag), 0)
            led = stacks[leads.get(number, number)]
            scale = abs(own['heights'][-1]) / abs(led['heights'][-1])
            grown[self.surface_patch_name(tag)[0]] = {
                'stack': leads.get(number, number),
                'layers': led['count'],
                'elementsPerLayer': led['elements'],
                'firstHeight': abs(led['heights'][0]) * scale,
                'totalThickness': abs(own['heights'][-1]),
                'quads': led['quads']}
        record['grownByPatch'] = grown
        groups = {}
        for number, chosen in leads.items():
            groups.setdefault(chosen, set()).add(number)
        record['stackGroups'] = [
            {'lead': chosen, 'stacks': sorted(members),
             'layers': stacks[chosen]['count'],
             'rule': 'most_layers',
             'patches': sorted({self.surface_patch_name(tag)[0]
                                for tag in selected
                                if stack_of.get(int(tag), 0) in members})}
            for chosen, members in sorted(groups.items())]
        for group in record['stackGroups']:
            changed = sorted(
                name for name in group['patches']
                if record['requestedByPatch'].get(name, {}).get('layers')
                != grown[name]['layers']
                or record['requestedByPatch'].get(name, {}).get(
                    'elementsPerLayer') != grown[name]['elementsPerLayer'])
            note = ('the layer stacks on ' + names_text(group['patches'])
                    + ' share an edge and were grown in one extrusion, each '
                    'to its own total thickness')
            if changed:
                note += (f', with the {group["layers"]}-layer count and '
                         'spacing of the stack with the most layers; '
                         + names_text(changed) + ' therefore '
                         + agreeing(len(changed), 'carries', 'carry')
                         + f' {group["layers"]} layers rather than the count '
                         'asked for')
            # DP-7725. One extrusion has one spacing: said with its numbers.
            first = [f'{grown[name]["firstHeight"]:.4g} m on {name} (asked '
                     f'{asked:.4g} m)' for name in group['patches']
                     for asked in [record['requestedByPatch'].get(
                         name, {}).get('firstHeight')]
                     if asked and abs(grown[name]['firstHeight'] - asked)
                     > 0.02 * asked]
            if first:
                note += '; the first layer is ' + ', '.join(first)
            self.warnings.append(note)

    def record_local_fit(self, spots, radius):
        """Say where the stack was thinned to fit, patch by patch.

        Plan 50 IP28 (DP-6436). Adds ``localFit``: the places thinned, the
        blend radius and, per patch, the thinnest stack it carries.
        """
        thinnest = {}
        for spot in spots:
            patch = str(spot[4]) if len(spot) > 4 else ''
            thinnest[patch] = min(thinnest.get(patch, float('inf')),
                                  float(spot[3]))
        self.statistics['layers']['localFit'] = {
            'spots': len(spots), 'radius': radius,
            'thinnestByPatch': thinnest}

    def stack_contact_refusal(self, meetings):
        names = sorted({self.surface_patch_name(tag)[0]
                        for pair in meetings for tag in pair})
        return ('layer stacks that differ were asked for on patches that '
                f'share an edge ({names_text(names)}): an edge is extruded '
                'once, by one stack, so the stacks cannot differ across it. '
                'Give the neighbouring patches the same stack, or put a '
                'patch without layers between them.')

    def directions_that_meet(self, groups):
        """Which layer bases grow opposite ways and share an edge.

        DP-91. ``extrudeBoundaryLayer`` takes one signed height per call, so
        bases that grow towards each other are extruded in two calls -- and a
        curve on the boundary between them is then extruded twice, once in
        each direction. Gmsh does not notice while the geometry is built; it
        notices during the 3D pass, when the second call looks for a node the
        first one moved somewhere else.

        MEASURED on `annulus_shell.step` with layers on every wall of the
        fluid annulus. The interface with the bore is wound out of the bore,
        so its normal points into the fluid and it is grown the other way;
        the outer cylinder and the two end caps are grown along -n. The
        interface shares curve 3 with one cap and curve 2 with the other, and
        the run failed 12 s in with `Could not find extruded node
        (0.06016981, 1.1304e-08, -0.00017653) in surface 63` -- a point on the
        bore radius, one layer height off the cap. Nothing in that names a
        patch, and the same selection is what the Boundary Layers page
        proposes for this geometry.

        Returns the pairs that touch, as ``(tag, other tag)``.
        """
        if len(groups) < 2:
            return []
        curves = {}
        for _signed, tags, _flipped in groups:
            for tag in tags:
                curves[int(tag)] = set(self.surface_curves(tag))
        meetings = set()
        for index in range(len(groups)):
            for other in range(index + 1, len(groups)):
                for tag in groups[index][1]:
                    for mate in groups[other][1]:
                        if curves[int(tag)] & curves[int(mate)]:
                            meetings.add((int(tag), int(mate)))
        return sorted(meetings)

    def one_call_for_both_directions(self, groups):
        """Both senses in one group, the sense carried on each tag.

        DP-404. `directions_that_meet` finds bases that grow opposite ways
        along their own normals and share a curve, and DP-91 refused them,
        because two senses meant two calls to `extrudeBoundaryLayer` and a
        curve handed to both is extruded twice. The height is indeed signed
        once per call. The call is not: a dim-tag carries a sign of its own.

        MEASURED on Gmsh 4.15.2, one unit square, one layer, reading back
        where the nodes landed:

            tag +1  height +0.1  ->  nodes span z 0.0 .. 0.1
            tag +1  height -0.1  ->  nodes span z -0.1 .. 0.0
            tag -1  height +0.1  ->  nodes span z -0.1 .. 0.0
            tag -1  height -0.1  ->  nodes span z 0.0 .. 0.1

        Negating the tag is exactly negating the height, so `(2, -tag)` at the
        base heights grows where `(2, tag)` at the opposite heights grows, and
        one call can hold both.

        MEASURED again on the contact itself -- two unit boxes fragmented into
        a shared face, the core taken as the volume that face_s normal enters,
        layers of 3 on its five outer walls and on its half of the partition,
        which share the partition_s whole rim:

            two calls, one signed height each
                FAILED  Could not find extruded node
                        (1.051477373670381, 0.2, 1.051477373670381)
                        in surface 152
            one call, the sense carried on each tag
                MESHED  1,200 prisms

        The first line is DP-91_s failure, in DP-91_s words. The second is the
        same geometry, the same heights and the same selection.

        This is reached only where the two-call arrangement is measured not to
        work -- a contact was found -- so every selection that extrudes today
        extrudes exactly as it did.
        """
        base = next((list(signed) for signed, _tags, flipped in groups
                     if not flipped), None)
        if base is None:
            # Every group flipped: there is no contact to resolve, but the
            # sense the tags will carry has to be read against something.
            base = [-value for value in groups[0][0]] if groups else []
        tags = []
        for _signed, group, flipped in groups:
            tags.extend((-abs(int(tag)) if flipped else abs(int(tag)))
                        for tag in group)
        return [(base, tags, False)]

    def opposed_directions_refusal(self, selected, groups, meetings, skipped):
        """What to say when the contact cannot be extruded at all.

        DP-91 wrote this, and DP-404 moved it: it is the sentence the run
        makes when a contact was found *and* the one call that holds both
        senses would not run either. Every fact in it is read before anything
        is built, which is why it can still name patches -- the Gmsh failure
        it stands in for arrives part-way through the 3D pass and names a
        coordinate.
        """
        gmsh = self.gmsh
        boxes = {int(tag): gmsh.model.getBoundingBox(2, int(tag))
                 for tag in list(selected) + list(skipped)}
        touching = sorted({self.surface_patch_name(tag)[0]
                           for pair in meetings for tag in pair})
        workable = self.selection_that_would_mesh(
            selected, groups, meetings, skipped, boxes)
        advice = ('Grow layers on a set of patches that all face the same '
                  'way, mesh one volume per job, or turn boundary layers '
                  'off.')
        if workable:
            names = sorted({self.surface_patch_name(tag)[0]
                            for tag in workable})
            advice = ('Layers on ' + names_text(names) + ' would mesh: '
                      'what is left over is flat, and a flat opening is '
                      'one the rebuild can close. Or mesh one volume per '
                      'job, or turn boundary layers off.')
        return ('boundary layers were asked for on both sides of an edge '
                f'shared by {names_text(touching)}, and those patches are '
                'wound opposite ways: one layer grows along its surface '
                'normal and the other against it. A shared edge cannot be '
                'extruded in two directions at once. ' + advice)

    def selection_that_would_mesh(self, selected, groups, meetings,
                                  skipped, boxes):
        """A subset of this selection whose bases no longer meet head-on.

        DP-91. The refusal above is a dead end unless it says what to do
        instead, and the run holds every fact the answer needs. Dropping the
        patches on one side of the contact removes it; which side to drop is
        decided by :meth:`patch_lies_in_a_plane`, because whatever is dropped
        joins what :meth:`rebuild_unextruded` has to close with a flat face,
        and DP-90 refuses a curved opening.

        MEASURED on `annulus_shell.step` with layers on the whole fluid
        annulus: dropping the interface leaves the outer cylinder uncovered
        and curved, which DP-90 refuses; dropping the two end caps leaves the
        interface and the outer cylinder, which meshes -- 302474 cells and
        0.01256056 m3 against an analytic 0.01256637. Returns the surviving
        tags, the largest surviving selection first, or an empty list where
        neither side can be dropped.
        """
        chosen = {int(tag) for tag in selected}
        touching = {int(tag) for pair in meetings for tag in pair}
        left_out = [int(tag) for tag in skipped]
        curves = {tag: set(self.surface_curves(tag)) for tag in chosen}
        candidates = []
        for index, (_signed, tags, _flipped) in enumerate(groups):
            dropped = sorted(touching & {int(tag) for tag in tags})
            kept = sorted(chosen - set(dropped))
            if not dropped or not kept:
                continue
            # Dropping one side has to leave the other side clear of every
            # contact, not only of the ones this side was in.
            if any(curves[one] & curves[other] for one in kept
                   for other in kept if one < other
                   and self.grow_the_same_way(groups, one, other) is False):
                continue
            if all(self.patch_lies_in_a_plane(tag, boxes[tag])
                   for tag in dropped + left_out if tag in boxes):
                candidates.append((len(kept), index, kept))
        if not candidates:
            return []
        candidates.sort(key=lambda item: (-item[0], item[1]))
        return candidates[0][2]

    @staticmethod
    def grow_the_same_way(groups, one, other):
        """Are these two bases extruded in the same call, and so the same way?"""
        homes = {}
        for index, (_signed, tags, _flipped) in enumerate(groups):
            for tag in tags:
                homes[int(tag)] = index
        if one not in homes or other not in homes:
            return None
        return homes[one] == homes[other]

    #: Where on a surface to sample it, as fractions of its parametric range.
    NORMAL_SAMPLES = (0.25, 0.5, 0.75)

    def outward_normals(self, selected, volumes):
        """Which of these surfaces have their own normal leaving the fluid.

        DP-71. ``extrudeBoundaryLayer`` walks each stack along the surface's
        own normal, so the only thing the direction decision needs to know is
        where that normal points -- and on the CAD route the solid it points
        out of, or into, is still in the model when the layers are grown.
        Nothing is meshed yet, which is why the nesting reading was reached
        for; a solid can be asked about a point without meshing it.

        Returns the surfaces it could answer for and leaves the rest to the
        readings that were here before.
        """
        gmsh = self.gmsh
        if not volumes:
            return {}
        try:
            box = gmsh.model.getBoundingBox(-1, -1)
            span = max(box[axis + 3] - box[axis] for axis in range(3))
        except Exception:
            return {}
        if not span:
            return {}
        # DP-8085. A point within the import tolerance of the solid counts as
        # inside it, so a shorter step reads both sides as fluid. MEASURED on
        # a 3 mm solid with a hole (step 3e-7, tolerance 1e-6): 4 of 12 walls
        # answered, and the walls of the hole grew their layers into the hole.
        step = max(span * 1e-4, 4 * self.import_tolerance())
        answers = {}
        for tag in selected:
            verdict = self.normal_leaves_the_fluid(
                int(tag), volumes, step, span * 1e-6)
            if verdict is not None:
                answers[int(tag)] = verdict
        built_in = self.built_in_volumes(volumes)
        if built_in:
            facets = self.facets_of_built_in_model()
            for tag in selected:
                if int(tag) in answers:
                    continue
                verdict = self.normal_leaves_the_facets(
                    int(tag), built_in, facets)
                if verdict is not None:
                    answers[int(tag)] = verdict
                    # its normal follows the order its lines were given in
                    self._built_in_walls = {int(tag), *self._built_in_walls}
        return answers

    def built_in_volumes(self, volumes) -> list:
        """DP-8368. Those of *volumes* made with the built-in kernel.

        Gmsh cannot say whether a point lies in one: MEASURED on 4.15.2,
        ``isInside`` answers 0 for the middle of a cube, and a wall whose
        normal points into the solid grew its layers out of it. The signs of
        ``getBoundary`` are of no use either: those of a surface loop a
        person made are the ones that were given.
        """
        model = self.gmsh.model
        try:
            shapes = {int(tag) for _dim, tag in model.occ.getEntities(3)}
            return [int(volume) for volume in volumes
                    if int(volume) not in shapes
                    and 'discrete' not in model.getType(
                        3, int(volume)).lower()]
        except Exception:                                    # noqa: BLE001
            return []

    #: DP-8368. What a coarse mesh of the walls is made with, whatever sizes
    #: the person chose. Not by curvature: MEASURED, Gmsh 4.15.2 does not come
    #: back from the round side of a built-in cylinder with that on.
    FACET_OPTIONS = {
        'Mesh.MeshSizeFactor': 1, 'Mesh.MeshSizeMin': 0,
        'Mesh.MeshSizeFromPoints': 0, 'Mesh.MeshSizeFromCurvature': 0,
        'Mesh.MeshSizeExtendFromBoundary': 0, 'Mesh.Algorithm': 6,
        'Mesh.ElementOrder': 1, 'Mesh.RecombineAll': 0,
        'Mesh.SubdivisionAlgorithm': 0}

    #: How the model is meshed, and its groups: not part of its shape.
    #: The volumes neither (DP-8477): the walls alone are read, and one volume
    #: whose faces are those of an STL, which are in no script, stopped it.
    NOT_THE_SHAPE = ('Transfinite', 'Recombine', 'Compound', 'Physical',
                     'Periodic', 'MeshAlgorithm', 'MeshSize',
                     'Surface Loop', 'Volume')

    _facets_read = None
    #: Walls whose direction was read on those facets.
    _built_in_walls = frozenset()

    def facets_of_built_in_model(self) -> tuple:
        """``({surface: [three nodes, ...]}, {node: place})``: a coarse mesh
        of the walls in a box of size 1, made on a copy so that the model
        keeps its own mesh."""
        gmsh = self.gmsh
        model = gmsh.model
        state = tuple(tuple(item) for item in model.getEntities())
        if self._facets_read is not None and self._facets_read[0] == state:
            return self._facets_read[1]
        current, saved, names, made = model.getCurrent(), {}, set(), False
        found = {}, {}
        folder = _tempfile.mkdtemp(prefix='foammesh-walls-')
        path = _os.path.join(folder, 'walls.geo_unrolled')
        try:
            low_high = model.getBoundingBox(-1, -1)
            names = set(gmsh.parser.getNames())
            gmsh.write(path)
            with open(path, encoding='utf-8') as handle:
                lines = [line for line in handle
                         if not line.startswith(self.NOT_THE_SHAPE)]
            with open(path, 'w', encoding='utf-8') as handle:
                handle.writelines(lines)
            model.add('foammesh_walls')
            made = True
            gmsh.merge(path)
            for name, value in (*self.FACET_OPTIONS.items(), (
                    'Mesh.MeshSizeMax',
                    math.dist(low_high[:3], low_high[3:]) / 10)):
                saved[name] = gmsh.option.getNumber(name)
                gmsh.option.setNumber(name, value)
            draw(gmsh, 2)
            tags, places, _params = model.mesh.getNodes()
            size = math.dist(low_high[:3], low_high[3:])
            places = {int(tag): tuple(
                (float(places[3 * at + axis]) - low_high[axis]) / size
                for axis in range(3)) for at, tag in enumerate(tags)}
            facets = {}
            for _dim, tag in model.getEntities(2):
                nodes = [int(node) for node in
                         model.mesh.getElementsByType(2, tag)[1]]
                facets[int(tag)] = [tuple(nodes[at:at + 3])
                                    for at in range(0, len(nodes), 3)]
            found = facets, places
        except Exception:                                    # noqa: BLE001
            pass                     # the readings that were here before
        finally:
            for name, value in saved.items():
                gmsh.option.setNumber(name, value)
            if made:
                model.remove()
                model.setCurrent(current)
            try:
                for name in set(gmsh.parser.getNames()) - names:
                    gmsh.parser.clear(name)
            except Exception:                                # noqa: BLE001
                pass
            _shutil.rmtree(folder, ignore_errors=True)
        self._facets_read = state, found
        return found

    def normal_leaves_the_facets(self, tag, volumes, facets):
        """As :meth:`normal_leaves_the_fluid`, read on the facets of the
        walls: from the middle of a facet a step to each side of it."""
        triangles, places = facets
        own = triangles.get(int(tag)) or []
        closed = []
        for volume in volumes:
            around = [face for wall in self.gmsh.model.getAdjacencies(
                3, int(volume))[1] for face in triangles.get(int(wall)) or ()]
            if around:
                closed.append((around, bounding_box(around, places)))
        votes = []
        for face in own[::max(1, len(own) // self.FACETS_ASKED)]:
            one, two, three = (places[node] for node in face)
            u = [b - a for a, b in zip(one, two)]
            v = [b - a for a, b in zip(one, three)]
            normal = [u[k - 2] * v[k - 1] - u[k - 1] * v[k - 2]
                      for k in range(3)]
            size = math.hypot(*normal)
            if not size:
                continue
            step = 1e-3 * math.sqrt(size)
            sides = []
            for way in (1, -1):
                point = [sum(values) / 3 + way * step * along / size
                         for values, along in zip(
                             zip(one, two, three), normal)]
                inside = [point_in_shell(point, around, places, box=box)
                          for around, box in closed]
                sides.append(True if True in inside else
                             None if None in inside else False)
            if None not in sides and sides[0] != sides[1]:
                votes.append(sides[1])
        leaves = votes.count(True)
        return (None if 2 * leaves == len(votes)
                else 2 * leaves > len(votes))

    #: DP-8368. How many facets of a wall are asked, about.
    FACETS_ASKED = 8

    def import_tolerance(self):
        try:
            return float(self.gmsh.option.getNumber('Geometry.Tolerance'))
        except Exception:                                    # noqa: BLE001
            return 0.0

    def normal_leaves_the_fluid(self, tag, volumes, step, slack):
        """True, False, or None where the samples do not agree on one.

        DP-71. Sample the surface, step off the point along its normal by
        *step*, and ask the solid which side each step landed on. Leaving the
        fluid forwards and entering it backwards is a normal that faces out;
        the reverse is a normal that faces in; anything else is not an answer.

        Parametric bounds are a rectangle and a trimmed face is not, so a
        sample is dropped on its coordinates rather than trusted: a point
        outside the surface's own bounding box is not on the surface. MEASURED
        across the CAD catalogue -- every surface of every single-solid file
        answers, and the two that do not belong to the one file holding two
        solids, which cannot grow layers at all.

        ``getBoundary(..., oriented=True)`` was tried for this first and
        cannot serve: probed live on Gmsh 4.15.2 its signs are mixed within a
        single shell, and on ``box_with_cavity.step`` three of the box's six
        faces carry the sign opposite to the other three while all six face
        the same way.
        """
        gmsh = self.gmsh
        try:
            low, high = gmsh.model.getParametrizationBounds(2, tag)
            corners = gmsh.model.getBoundingBox(2, tag)
        except Exception:
            return None
        votes = []
        for first in self.NORMAL_SAMPLES:
            for second in self.NORMAL_SAMPLES:
                params = [low[0] + (high[0] - low[0]) * first,
                          low[1] + (high[1] - low[1]) * second]
                try:
                    point = gmsh.model.getValue(2, tag, params)
                    normal = gmsh.model.getNormal(tag, params)
                    if any(not corners[axis] - slack <= point[axis]
                           <= corners[axis + 3] + slack for axis in range(3)):
                        continue
                    ahead = [point[axis] + normal[axis] * step
                             for axis in range(3)]
                    behind = [point[axis] - normal[axis] * step
                              for axis in range(3)]
                    forward = any(gmsh.model.isInside(3, volume, ahead)
                                  for volume in volumes)
                    backward = any(gmsh.model.isInside(3, volume, behind)
                                   for volume in volumes)
                except Exception:
                    return None
                if bool(forward) == bool(backward):
                    continue
                votes.append(not forward)
        if not votes or len(set(votes)) != 1:
            return None
        return votes[0]

    def sheets_inside(self, carved) -> dict:
        """``{volume: [surface, ...]}``: the sheets embedded in each carved
        volume and clear of its boundary.

        DP-6709. A CAD sheet (an internal face, a fan or a porous sheet)
        reaches this stage adjacent to no volume (MEASURED: the fan and the
        screen of ``duct_cht`` had no volume above them before the carve),
        and the volume it lies in is the one carved volume whose box holds
        its box. Layers grown in several volumes at once rebuild each core
        from its own layer tops alone, so the sheet was left standing in no
        volume. MEASURED on FoamCAD's ``duct_cht``: the fan
        and the screen came out of the run with no volume above them, and
        the publisher refused "fan is an internal face and none of its 378
        mesh faces lies inside the mesh". A sheet that shares a curve with
        the volume's boundary (one standing on a wall) is not held: the
        rebuilt core has nothing for its edge to stand on.
        """
        carved = {int(tag) for tag in carved}
        boundary = {volume: set(self.volume_surfaces(volume))
                    for volume in carved}
        edges = {volume: {curve for face in faces
                          for curve in self.surface_curves(face)}
                 for volume, faces in boundary.items()}
        boxes = {}
        for volume in carved:
            try:
                boxes[volume] = self.gmsh.model.getBoundingBox(3, volume)
            except Exception:                                # noqa: BLE001
                continue
        held: dict = {}
        for _dim, tag in self.gmsh.model.getEntities(2):
            try:
                upward, _down = self.gmsh.model.getAdjacencies(2, int(tag))
                box = self.gmsh.model.getBoundingBox(2, int(tag))
            except Exception:                                # noqa: BLE001
                continue
            if len(upward):
                continue
            reach = 1e-9 * max(1.0, max(abs(value) for value in box))
            owners = [volume for volume, outer in boxes.items()
                      if all(outer[axis] - reach <= box[axis]
                             and box[axis + 3] <= outer[axis + 3] + reach
                             for axis in range(3))]
            if len(owners) != 1:
                continue
            volume = owners[0]
            if self.surface_curves(int(tag)) & edges[volume]:
                continue
            held.setdefault(volume, []).append(int(tag))
        return held

    def embed_held_sheets(self, held, core_volumes) -> None:
        """Embed each sheet :meth:`sheets_inside` held in its new core."""
        for volume, tags in sorted((held or {}).items()):
            core = core_volumes.get(int(volume))
            if core is None or not tags:
                continue
            self.gmsh.model.mesh.embed(2, list(tags), 3, int(core))
            self.embedded_role_sheets = {
                **{key: value for key, value
                   in self.embedded_role_sheets.items()
                   if int(key) != int(volume)},
                int(core): list(tags)}

    def volume_surfaces(self, volume):
        """The surfaces bounding one volume, unsigned.

        The sign `getBoundary` returns is not read anywhere: probed live on
        Gmsh 4.15.2 it is mixed within a single shell, which is why
        `normal_leaves_the_fluid` exists.
        """
        return [abs(int(tag)) for _dim, tag in
                self.gmsh.model.getBoundary([(3, int(volume))],
                                            oriented=False)]

    def surface_owners(self, volumes):
        """Which volumes each surface bounds, as ``{surface: {volume, ...}}``.

        One notion of adjacency for the two questions that need it: which
        single volume every layer base bounds, and which surfaces bound more
        than one. `getBoundary` is the source for both, so the second cannot
        answer differently from the first.
        """
        owners: dict[int, set] = {}
        for volume in volumes:
            for tag in self.volume_surfaces(volume):
                owners.setdefault(int(tag), set()).add(int(volume))
        return owners

    def volume_the_layer_grows_into(self, volumes, selected):
        """Which volume every selected base bounds, if there is just one.

        R118. A face shared by two volumes bounds both, so the answer is the
        intersection and not the union: on `annulus_shell.step` the fluid
        annulus is named by its outer wall alone, while the interface it
        shares with the solid bore names both and settles nothing.

        Returns ``(volume, None)`` when one volume carries every base,
        ``(None, candidates)`` when more than one still could -- a selection
        made entirely of shared faces -- and ``(None, [])`` when the bases
        span volumes and no single core can be rebuilt.
        """
        owners = self.surface_owners(volumes)
        common = {int(volume) for volume in volumes}
        for tag in selected:
            common &= owners.get(int(tag), set())
        if len(common) == 1:
            return next(iter(common)), None
        return None, sorted(common)

    def sides_of_shared_walls(self, volumes, selected, layers,
                              shared_only=False) -> dict:
        """``{wall: volume}``: the side that a ticked wall two volumes share
        is for, where the model says so.

        DP-8310. MEASURED (Gmsh 4.15.2): a pipe with an inlet and an outlet
        in a body round it. Neither is ticked, so the pipe has no wall of
        its own and was no candidate at all: under every eligible wall the
        layer of the pipe wall grew into the body, 9,150 prisms, and the
        flow had none; the pipe wall alone was refused, with the types set
        or not. :func:`side_of_a_shared_wall` is the rule. The inlet and the
        outlet decide under every eligible wall, where the shared wall was
        ticked by its name in both bodies, and where nothing else is ticked;
        else the other ticked walls say the side, as they did.
        """
        kept = layers.get('_wallSides')
        if kept is not None:
            return {tag: side for tag, side in kept.items()
                    if tag in {int(item) for item in selected}}
        owners = self.surface_owners(volumes)
        solid = self.declared_solid_volumes()
        flow = {next(iter(own)) for tag, own in owners.items()
                if len(own) == 1 and getattr(self, 'job', None)
                and boundary_category(*self.with_categories(
                    [self.surface_patch_name(tag)[0]])[0]) in FLOW_CATEGORIES}
        mode = normalise_mode(layers.get('patchMode'))
        every = mode == MODE_ALL_WALLS or not (mode or layers.get('patches'))
        found = {}
        for tag in selected:
            own = owners.get(int(tag), set())
            if len(own) != 2:
                continue
            named = self.volumes_named_by(int(tag), own, layers, every)
            side = side_of_a_shared_wall(
                own, solid, named,
                flow if every or shared_only or len(named) > 1 else ())
            if side is not None and len({
                    self.region_key(volume) for volume in own}) == 2:
                found[int(tag)] = side
        return found

    def volumes_named_by(self, tag, own, layers, every) -> set:
        """The volumes of *own* whose own wall on *tag* was ticked.

        Two files that touch give the shared wall a name each. So do two
        bodies of one file that touch on a part of a wall (DP-8318): which
        body the import found each face on is in ``surfaceVolumes``. Nothing
        is known of a model built on.
        """
        entities = getattr(self, 'entity_tags', None) or {}
        names = ((getattr(self, 'job', None) or {}).get('entityNames')
                 or {}).get('surfaces') or {}
        body_of = (getattr(self, 'job', None) or {}).get(
            'surfaceVolumes') or {}
        if getattr(self, 'geometry_built', False):
            return set()
        wanted = {self._fold_patch_name(name) for name in [
            *(layers.get('patches') or ()),
            *(row['patch'] for row in layers.get('stacks') or ())]}
        found = set()
        for identity, record in entities.items():
            if record.get('kind') != 'surface' or tag not in record['tags']:
                continue
            name = str(names.get(identity) or '')
            if not name or not (
                    eligible_wall_names(self.with_categories([name]))
                    if every else self._fold_patch_name(name) in wanted):
                continue
            source = str(identity).rpartition(':')[0].rpartition(':')[0]
            bodies = [entry['tags'] for known, entry in entities.items()
                      if (known == body_of[identity] if identity in body_of
                          else known.startswith(f'{source}:volume:'))]
            if len(bodies) == 1:
                found.update(set(own) & {int(item) for item in bodies[0]})
        return found

    def keep_shared_surfaces(self, volumes, selected, skipped, bare=()):
        """Move a surface two volumes share out of ``skipped`` and into it.

        DP-398. `rebuild_unextruded` deletes every skipped surface and builds
        a plane across the rim in its place, because the layer's laterals lie
        in the neighbouring patch's plane and reusing the patch would cover it
        twice. On the outside of a volume that is right. On a surface two
        volumes share it is not: only the volume the layer is carved out of is
        rebuilt, so the carved side gets the new plane and the other side
        keeps the original, and an interface that was one face becomes two
        triangulations that meet nowhere.

        MEASURED on the four multiregion STEP fixtures. `shell_and_tube` and
        `coaxial_ducts` name their interface as a layer base -- `wall1` in
        both -- and publish, with the interface internal and every boundary
        face named. `tee_with_plug` names `wall4`..`wall7` and not its
        interface `wall3`; `baffled_chamber` names `wall7`..`wall12` and
        `wall14`, the copy the fusion had already deleted. Both refuse, with
        884 and 4,200 unnamed boundary faces covering 0.0020289 m2 and
        0.0159999 m2 -- twice 0.0010179 and twice 0.008, their two interface
        areas, present once from each side.

        A base survives the carve: the prisms stand on it and it goes on
        bounding both volumes. So a shared surface is made a base. The cost is
        a layer grown on the interface, which is what the two fixtures that
        already work already do, and what a conjugate interface wants.

        This is called once the core volume is known and `skipped` has been
        recomputed from that core's surfaces, so every tag it can reach bounds
        the core already; what it tests is whether the tag bounds something
        else as well.
        """
        # DP-57's refusal stands: growing on nothing is an answer, and this
        # is not the place to turn it into something. The caller has returned
        # on an empty selection long before here; the guard is kept so that
        # staying true of this method does not depend on the caller.
        if not selected:
            return selected, skipped
        owners = self.surface_owners(volumes)
        shared = [tag for tag in skipped if len(owners.get(int(tag), ())) > 1]
        if not shared:
            return selected, skipped
        names = sorted({self.surface_patch_name(tag)[0] for tag in shared})
        rest = [tag for tag in skipped if tag not in shared]
        # DP-8296. In one plane with a bare face the layer ends free: MEASURED
        # on two boxes, 12 of 1000 mm3 missing and inlet faces 0.4 mm inside.
        level = {tag: self._level_neighbours(tag, rest + list(bare))
                 for tag in shared}
        beside = sorted({self.surface_patch_name(face)[0]
                         for faces in level.values() for face in faces})
        if beside:
            ends = [tag for tag in shared if level[tag]]
            own = {self.volume_label(volume) for tag in ends
                   for face in level[tag]
                   for volume in owners.get(int(face), ())}
            met = {self.volume_label(volume) for tag in ends
                   for volume in owners[int(tag)]}
            others = sorted(met - own or met)
            points = {point for tag in ends for point in self._corners(tag)}
            walls = sorted({self.surface_patch_name(tag)[0]
                            for tag in selected
                            if points & self._corners(tag)})
            raise LayerPlanRefusal(
                'boundary layers cannot be closed on ' + names_text(beside)
                + ': it grows no layer, and at its edge it meets '
                + names_text(others) + ', where the layers of '
                + names_text(walls) + ' have to end. The mesh would have a '
                'step there and miss a part of the volume. Grow layers on '
                + names_text(beside) + ' as well, or turn layers off.')
        self.warnings.append(
            'boundary layers were not asked for on ' + names_text(names)
            + ', and each of those is shared by two regions. A patch left out '
            'of the layer is rebuilt for the region the layer is carved out '
            'of alone, which would leave the two regions meeting across two '
            'separate surfaces instead of one, so the layer was grown on '
            'them as well to keep the interface conformal.')
        for tag in shared:
            self.ledger.record(
                f'layerPatch:{self.surface_patch_name(tag)[0]}',
                False, True,
                note='shared by two regions: not asked for, grown anyway to '
                     'keep the interface one surface')
        keep = {int(tag) for tag in shared}
        return (list(selected) + list(shared),
                [tag for tag in skipped if int(tag) not in keep])

    def _level_neighbours(self, tag, faces) -> list:
        """The *faces* that carry on the plane of *tag* across an edge."""
        edges = self._outline(tag)
        beside = [face for face in faces if edges & self._outline(face)]
        if not beside:
            return []
        flat = self.patch_plane(tag)[0]
        return [face for face in beside if abs(sum(
            a * b for a, b in zip(flat, self.patch_plane(face)[0]))) > 0.999]

    def _corners(self, tag) -> set:
        return {abs(int(point)) for _dim, point
                in self.gmsh.model.getBoundary(
                    [(2, int(tag))], combined=False, oriented=False,
                    recursive=True)}

    def shared_faces_out_of_reach(self, volumes, surfaces, selected,
                                  skipped) -> list:
        """The bare faces two volumes share that no layer comes near.

        DP-8190. A small body stands on the middle of an inlet of a big one,
        and only the big one grows layers. The layer was grown on the face
        they share as well (:meth:`keep_shared_surfaces`), free in the plane
        of the inlet: MEASURED on two boxes, 14 of 1000 mm3 were missing, and
        the inlet had faces 0.4 mm inside. The layer ends on the outline of
        the inlet, so the shared face can stay as it is. Only where all faces
        around it are flat and bare, which is where that can be closed.
        """
        owners = self.surface_owners(volumes)
        corners = self._corners
        shared = [tag for tag in skipped if len(owners.get(int(tag), ())) > 1]
        if not shared:
            return []
        found = []
        for tag in shared:
            around = [face for face in surfaces if face != tag
                      and self._outline(face) & self._outline(tag)]
            if around and all(
                    face in skipped and face not in shared
                    and self.patch_lies_in_a_plane(
                        face, self.gmsh.model.getBoundingBox(2, face))
                    for face in around) and not any(
                        corners(tag) & corners(wall) for wall in selected):
                found.append(tag)
        return found

    def layer_surfaces(self, surfaces, layers):
        """Split the boundary into the surfaces that grow layers and the rest.

        R118. MEASURED on venturi.stl: with no selection every boundary surface
        is extruded, and the worst elements of the finished mesh sat on the
        inlet plane (z=0.004999) and the outlet plane (z=0.5937 / 0.5967) --
        the very stack that failed the quality gate of R113. Prism layers on an
        inlet and an outlet are wrong for every flow case, so the plan may name
        the patches that get them.

        Plan 33 section 1.1 retired the rest of that rule. An empty selection
        used to mean every boundary surface, which is the defect above with
        the user's own silence for a cause, and no reader of the page could
        tell the two apart. The plan now carries the choice as well as the
        list: ``selected`` is the list and nothing else, empty included, and
        ``all_eligible_walls`` reads the walls off the surfaces this run
        actually imported, through the same rule the page ticks its rows
        with.
        """
        mode = normalise_mode(layers.get('patchMode'))
        wanted = {str(item).strip() for item in (layers.get('patches') or ())
                  if str(item).strip()}
        if not mode:
            # A job written before the choice existed. Read it the way the
            # saved case it came from is read, so one plan cannot mean two
            # things depending on which side of the seam is looking.
            mode = MODE_ALL_WALLS if not wanted else 'selected'
        if mode == MODE_ALL_WALLS:
            # DP-867. Judged by the category each patch publishes with,
            # which the job carries; a name alone (`face0`) says nothing.
            wanted = set(eligible_wall_names(self.with_categories(
                self.surface_patch_name(tag)[0] for tag in surfaces)))
            if not wanted and not getattr(self, 'geometry_built', False):
                self.warnings.append(
                    'every eligible wall was asked for and this import names '
                    'no boundary as a wall, so no layer could be grown. Name '
                    'the surfaces that are walls, or choose them here by '
                    'hand.')
                return [], list(surfaces)
        elif not wanted:
            # Growing on nothing is an answer. It is refused above this, in
            # `apply_boundary_layers`, rather than turned into everything.
            return [], list(surfaces)
        if getattr(self, 'geometry_built', False):
            # DP-5716. A geometry build replaced surfaces: a ticked wall it
            # took away is dropped, never re-bound to a new surface that has
            # its tag.
            asked = {str(item).strip() for item in (layers.get('patches')
                                                    or ()) if str(item).strip()}
            present = {self.surface_patch_name(tag)[0] for tag in surfaces}
            wanted = self.replaced_layer_patches(
                wanted, asked, mode == MODE_ALL_WALLS, present)
            if not wanted:
                return [], list(surfaces)
        # Plan 30 WP12, F-26. The comparison was exact, and on a tessellated
        # import the surfaces are called `face_3` while the page offers the
        # prepared patch names, so a selection matched nothing and the run
        # said only "matched no imported surface" -- with no way to learn what
        # the surfaces were called instead. Matching is now case- and
        # separator-insensitive, the generated `face_N` spelling is accepted
        # as well as the prepared name, and a miss says what was on offer.
        #
        # DP-8143. Only for a name no surface has: beside the imported
        # `face1` a built `face_1` is another surface, and the one was
        # reported missing for the other.
        carried = {name for tag in surfaces for name in (
            self.surface_patch_name(tag)[0],
            *self.merged_surface_names.get(int(tag), ()))}
        exact = wanted & carried
        folded = {self._fold_patch_name(item): item
                  for item in wanted - exact}
        # DP-500. The generated spelling is a Gmsh tag, numbered from 1, and
        # a prepared CAD import names its faces `face0`, `face1`, ... from 0.
        # Folded, `face_2` (the tag of prepared `face1`) *is* `face2`, so a
        # selection of face2-face5 also grew prisms off the unselected outlet
        # face1. MEASURED on G4 `duct.step`: five surfaces extruded for four
        # selected, 37 prism columns standing on the outlet plane. A generated
        # alias that spells a name the prepared geometry declared belongs to
        # that name's surface, never to this one.
        declared = {self._fold_patch_name(item)
                    for item in self.declared_surface_names()}
        selected, skipped, present, matched = [], [], {}, set()
        for tag in surfaces:
            name, known = self.surface_patch_name(tag)
            present[name] = present.get(name, 0) + 1
            own = self._fold_patch_name(name)
            alias = self._fold_patch_name(
                f'face_{self.surface_origin.get(tag, tag)}')
            keys = {own}
            # DP-8143. Nor to a surface of a model that was built on: it is
            # numbered anew, and an outlet with the number 9 is no `face_9`.
            if alias == own or (alias not in declared and not getattr(
                    self, 'geometry_built', False)):
                keys.add(alias)
            # DP-410. Ditto: the face the fusion kept answers to both names.
            keys.update(self._fold_patch_name(alias) for alias
                        in self.merged_surface_names.get(int(tag), ()))
            hit = {folded[key] for key in keys & set(folded)} | exact & {
                name, *self.merged_surface_names.get(int(tag), ())}
            if hit:
                matched.update(hit)
                selected.append(tag)
            else:
                skipped.append(tag)
            if not known and hit:
                # The name matched the fallback, not a prepared patch. Worth
                # recording: the same job on renamed geometry would not match.
                self.ledger.record(
                    f'layerPatch:{name}', name, name,
                    note='matched a generated surface name, not a prepared '
                         'patch name')
        missing = sorted(wanted - matched)
        if missing:
            # DP-399. Two unlike things arrive here. A name the prepared
            # geometry never declared is a selection pointing at nothing, and
            # the list of what was imported answers it. A name the prepared
            # geometry *did* declare, whose surface this import no longer
            # has, is the run losing work the user did: the wall publishes
            # bare, and the layer summary -- which counts the patches it grew
            # on against the patches it found -- reports full coverage over
            # the ones that remain. Nothing in the finished case records that
            # a wall was ever asked for, which is why this one is a refusal.
            lost = [name for name in missing
                    if name in self.names_without_surface]
            offer = names_text(sorted(present)) or 'none'
            if lost:
                fused = (
                    f' Import fused '
                    f'{count_text(self.duplicate_faces_fused, "face")} as '
                    'duplicates, which is what takes a prepared name away; '
                    'turn off "remove duplicate faces" if these surfaces are '
                    'meant to stay separate.'
                    if self.duplicate_faces_fused else '')
                raise MeshFailure(
                    'boundary layers were asked for on ' + names_text(lost)
                    + ', which the prepared geometry names but no surface in '
                    'this model carries, so the layers cannot be grown and '
                    f'the patch would publish bare.{fused} The surfaces this '
                    f'run imported are: {offer}.')
            reason = (
                'boundary layers were asked for on ' + names_text(missing)
                + f', which matched no imported surface. The surfaces this '
                f'run imported are: {offer}.')
            if self.tessellated and not any(
                    self.surface_patch_name(tag)[1] for tag in surfaces):
                reason += (' A tessellated import carries no patch names of '
                           'its own, so the surfaces are numbered rather than '
                           'named; prepare the geometry with named groups, or '
                           'name the numbered faces above.')
            self.warnings.append(reason)
            # DP-9470. For the table of the layers, the verdict and the
            # answer of the run.
            before = self.statistics.get('layersUnmatched') or {}
            self.statistics['layersUnmatched'] = {
                'patches': sorted({*(before.get('patches') or ()), *missing}),
                'note': ' '.join(dict.fromkeys(filter(
                    None, (before.get('note'), reason))))}
        return selected, skipped

    @staticmethod
    def _fold_patch_name(name) -> str:
        """``Inlet-Top`` and ``inlet_top`` are the same patch to a user."""
        return ''.join(character for character in str(name).strip().lower()
                       if character.isalnum())

    def remove_entities(self, dim_tags):
        """Delete entities, whichever kernel is holding them.

        MEASURED (R118) on a discrete import: ``model.removeEntities`` alone
        leaves a classified surface in place while the geo kernel still names
        it in the surface loop of a volume, and the next ``geo.synchronize()``
        puts the surface back complete with its triangles. The z=0 plane then
        carried 0.02 m2 of facets for a 0.01 m2 face and the mesher refused the
        domain with "PLC Error: a segment and a facet intersect". The owning
        kernel has to forget the entity too.
        """
        dim_tags = list(dim_tags)
        if not dim_tags:
            return
        for kernel in (self.gmsh.model.geo, self.gmsh.model.occ):
            try:
                kernel.remove(dim_tags, recursive=False)
                kernel.synchronize()
            except Exception:                    # noqa: BLE001 - other kernel
                pass
        try:
            self.gmsh.model.removeEntities(dim_tags, False)
        except Exception:                        # noqa: BLE001 - already gone
            pass

    # -- DP-5718: layers in the plane of a one-cell-thick build ------------ #

    def grow_in_plane_layers(self, selected, thin, layers, stack_of,
                             stack_rows) -> bool:
        """Grow the layer of a 2D-case or wedge build in its own plane.

        DP-5718. The 3D layer extrudes off a wall into the volume, and a
        volume one cell thick has no room for that (DP-5717 measured 520
        inverted cells). The layer such a case needs lies in the plane: rows
        of quadrilaterals along the wall's edges on the front face, which the
        build's one-cell extrusion carries to the back face as hexahedra.
        That is a 2D ``BoundaryLayer`` field on the edges each ticked wall
        shares with the front or back face, with every other face excluded
        (Gmsh 4.15.2 refuses a 2D layer on an edge two meshed faces share:
        "Only 2D Boundary Layers are supported"). MEASURED on a 0.4 x 0.1 m
        slab, 5 layers on the two long walls, the field on the front edges or
        on the front and back edges alike: 400 hexahedra and 754 prisms,
        front and back identical, checkMesh "Mesh OK".

        True when the layer was set up; False when no ticked wall meets the
        front or back face, which leaves the caller to say so.
        """
        gmsh = self.gmsh
        names = set(thin)
        faces = [int(tag) for _dim, tag in gmsh.model.getEntities(2)
                 if self.surface_patch_name(int(tag))[0] in names]
        if not faces:
            return False
        face_curves = set()
        for tag in faces:
            face_curves |= self.surface_curves(tag)
        walls, flat = {}, []
        for tag in selected:
            tag = int(tag)
            if tag in faces:
                flat.append(self.surface_patch_name(tag)[0])
                continue
            shared = sorted(self.surface_curves(tag) & face_curves)
            if shared:
                walls[tag] = shared
        if not walls:
            return False
        stacks = self.in_plane_stacks(layers, stack_rows)
        excluded = [int(tag) for _dim, tag in gmsh.model.getEntities(2)
                    if int(tag) not in faces]
        ends = self.in_plane_layer_ends(
            face_curves, {c for shared in walls.values() for c in shared})
        fields = []
        for number in sorted({stack_of.get(tag, 0) for tag in walls}):
            stack = stacks[number]
            curves = sorted({curve for tag, shared in walls.items()
                             if stack_of.get(tag, 0) == number
                             for curve in shared})
            field = gmsh.model.mesh.field.add('BoundaryLayer')
            gmsh.model.mesh.field.setNumbers(field, 'CurvesList', curves)
            gmsh.model.mesh.field.setNumbers(field, 'ExcludedSurfacesList',
                                             excluded)
            gmsh.model.mesh.field.setNumber(field, 'Size', stack['first'])
            gmsh.model.mesh.field.setNumber(field, 'Ratio', stack['ratio'])
            gmsh.model.mesh.field.setNumber(field, 'NbLayers', stack['cells'])
            gmsh.model.mesh.field.setNumber(field, 'Thickness',
                                            stack['cap'])
            gmsh.model.mesh.field.setNumber(field, 'Quads',
                                            1 if stack['quads'] else 0)
            mine = sorted(point for point, curve in ends.items()
                          if curve in curves)
            if mine:                                        # DP-5726
                gmsh.model.mesh.field.setNumbers(field, 'PointsList', mine)
            gmsh.model.mesh.field.setAsBoundaryLayer(field)
            fields.append(field)
        if flat:
            self.warnings.append(
                'no boundary layer was grown on ' + names_text(sorted(set(
                    flat))) + ': on a one-cell-thick case that is the front '
                'or back face the layer lies in, not a wall it grows off')
        self.layers_in_plane = {
            'faces': faces, 'walls': walls, 'fields': fields,
            'stack_of': {tag: stack_of.get(tag, 0) for tag in walls}}
        self.layer_bases = sorted(walls)
        main = stacks[0]

        def asked(tag):
            stack = stacks[stack_of.get(tag, 0)]
            return {'stack': stack_of.get(tag, 0), 'layers': stack['count'],
                    'elementsPerLayer': stack['elements'],
                    'firstHeight': stack['height'],
                    'totalThickness': stack['thickness'],
                    'quads': stack['quads']}

        self.statistics['layers'] = {
            'requestedLayers': main['count'],
            'requestedFirstHeight': main['height'],
            'requestedTotalThickness': main['thickness'],
            'inPlane': True,
            'planeFaces': sorted(names),
            'extrudedSurfaces': len(walls),
            'skippedSurfaces': len(selected) - len(walls),
            'patches': sorted({self.surface_patch_name(tag)[0]
                               for tag in walls}),
            'elementsPerLayer': main['elements'],
            'requestedByPatch': {self.surface_patch_name(tag)[0]: asked(tag)
                                 for tag in walls},
            'stackCount': len(fields),
            'scope': layers.get('scope', 'all_boundary_surfaces'),
        }
        self.ledger.record(
            'gmsh/boundaryLayers/layerCount', main['count'], main['count'],
            note='grown in the plane of the one-cell-thick case off '
                 + count_text(len(walls), 'wall') + ', on '
                 + names_text(sorted(names)))
        self.ledger.record(
            'gmsh/boundaryLayers/elementsPerLayer', main['elements'],
            main['elements'],
            note='the cells each layer is divided into, in the first stack')
        return True

    def in_plane_layer_ends(self, plane_curves, layer_curves) -> dict:
        """``{point: layer curve}`` for each end of the in-plane layer: a
        point a layer curve shares with a plane curve that grows no layer
        (an outlet, a symmetry side, the axis of a wedge).

        DP-5726. Without the point in the field's ``PointsList`` the 2D
        ``BoundaryLayer`` field stops short of it: the last column has no
        rows and the side it meets keeps its bulk spacing. MEASURED on a
        0.4 x 0.1 m section, walls on three sides, 3 layers from 0.308 mm at
        1.3, the fourth side not a wall: the side's first gaps were 7.7 mm,
        the worst triangle gamma 0.042 and the end columns' quadrilaterals
        minSICN 0.015 (the wedge walk refused 11 prisms there); with the two
        end points listed the side is graded 0.31, 0.40, 0.52 mm, the worst
        triangle gamma 0.61, and every quadrilateral is a row cell."""
        layer_curves = {int(c) for c in layer_curves}
        quiet = set()
        for curve in plane_curves:
            if int(curve) not in layer_curves:
                quiet |= self.curve_points(curve)
        ends = {}
        for curve in sorted(layer_curves):
            for point in self.curve_points(curve):
                if point in quiet:
                    ends.setdefault(point, curve)
        return ends

    def curve_points(self, curve) -> set:
        try:
            return {int(tag) for _dim, tag in self.gmsh.model.getBoundary(
                [(1, int(curve))], oriented=False)}
        except Exception:                                # noqa: BLE001
            return set()

    def in_plane_stacks(self, layers, stack_rows) -> dict:
        """``{number: {...}}`` for the 2D layer field of each stack: the
        first cell, the growth ratio and the cell count, from the cumulative
        heights the page writes (a layer split into *elements* cells grows by
        the *elements*-th root of its ratio)."""
        rows = {0: layers}
        rows.update({number: row for number, row in
                     enumerate(stack_rows, start=1)})
        stacks = {}
        for number, row in rows.items():
            heights = [abs(float(item)) for item in row['cumulativeHeights']]
            count = int(row['layerCount'])
            elements = max(1, int(row.get('elementsPerLayer') or 1))
            ratio = ((heights[1] - heights[0]) / heights[0]
                     if len(heights) > 1 and heights[0] > 0 else 1.0)
            ratio = ratio if ratio > 0 else 1.0
            cell = ratio ** (1.0 / elements)
            first = (heights[0] * (cell - 1.0) / (cell ** elements - 1.0)
                     if abs(cell - 1.0) > 1e-12 else heights[0] / elements)
            stacks[number] = {
                'count': count, 'elements': elements, 'height': heights[0],
                'thickness': heights[-1], 'first': first, 'ratio': cell,
                'cells': count * elements,
                # Gmsh's 2D layer stops at Thickness, not at NbLayers, and
                # one set at the stack's own top loses the last layer to
                # rounding: MEASURED 3 asked, 162 quadrilaterals (2 rows)
                # with the exact top, 240 (3 rows) with the cap half-way into
                # the layer after it; no cap grew 704 (9 rows).
                'cap': heights[-1] + 0.5 * first * cell ** (count * elements),
                'quads': bool(row.get('quads', True))}
        return stacks

    def in_plane_quads(self):
        """The quadrilaterals on the front and back faces of a DP-5718
        layer, as corner-node lists, and ``{edge: [quad index]}``."""
        gmsh = self.gmsh
        quads, by_edge = [], {}
        for face in self.layers_in_plane['faces']:
            types, _tags, nodes = gmsh.model.mesh.getElements(2, face)
            for etype, group in zip(types, nodes):
                shape, _d, _o, per, *_rest = \
                    gmsh.model.mesh.getElementProperties(etype)
                if not shape.startswith('Quadrilateral'):
                    continue
                flat = [int(item) for item in group]
                for index in range(0, len(flat), per):
                    quad = flat[index:index + 4]
                    number = len(quads)
                    quads.append(quad)
                    for k in range(4):
                        edge = frozenset((quad[k], quad[(k + 1) % 4]))
                        by_edge.setdefault(edge, []).append(number)
        return quads, by_edge

    def in_plane_layer_cells(self) -> frozenset:
        """DP-5718. The volume cells of an in-plane layer, by element tag:
        the cells the one-cell extrusion made of the quadrilateral rows that
        stand on the ticked walls' edges. Provenance, as for the 3D layer
        (DP-76): the rows are walked off the wall, so a quadrilateral the
        mesher made anywhere else is not counted."""
        gmsh = self.gmsh
        quads, by_edge = self.in_plane_quads()
        rows = set()
        for curves in self.layers_in_plane['walls'].values():
            for curve in curves:
                types, _tags, nodes = gmsh.model.mesh.getElements(1, curve)
                for etype, group in zip(types, nodes):
                    per = gmsh.model.mesh.getElementProperties(etype)[3]
                    flat = [int(item) for item in group]
                    for index in range(0, len(flat), per):
                        edge = frozenset(flat[index:index + 2])
                        while True:
                            ahead = [q for q in by_edge.get(edge, ())
                                     if q not in rows]
                            if not ahead:
                                break
                            rows.add(ahead[0])
                            quad = quads[ahead[0]]
                            k = next(i for i in range(4) if frozenset(
                                (quad[i], quad[(i + 1) % 4])) == edge)
                            edge = frozenset((quad[(k + 2) % 4],
                                              quad[(k + 3) % 4]))
        if not rows:
            return frozenset()
        feet = {frozenset(quads[number]) for number in rows}
        found = set()
        types, tags, nodes = gmsh.model.mesh.getElements(3)
        for etype, group, flat in zip(types, tags, nodes):
            shape, _d, _o, per, *_rest = \
                gmsh.model.mesh.getElementProperties(etype)
            if not shape.startswith('Hexahedron'):
                continue
            flat = [int(item) for item in flat]
            for number, tag in enumerate(group):
                corners = flat[number * per:number * per + 8]
                if (frozenset(corners[:4]) in feet
                        or frozenset(corners[4:8]) in feet):
                    found.add(int(tag))
        return frozenset(found)

    def measure_in_plane_layers(self) -> None:
        """Read a DP-5718 layer back off the front and back faces.

        Each wall edge segment stands at the foot of a row of quadrilaterals
        running into the face; the row is walked from the wall until the next
        cell is not a quadrilateral. Recorded in the shape the 3D reading
        uses (``achieved.byPatch``): one column per wall segment and face.
        """
        gmsh = self.gmsh
        plane = self.layers_in_plane
        record = self.statistics['layers']
        cache = {}

        def point(tag):
            if tag not in cache:
                cache[tag] = gmsh.model.mesh.getNode(tag)[0]
            return cache[tag]

        quads, by_edge = self.in_plane_quads()

        def row(base):
            """The steps of the row standing on *base*, and its last edge."""
            steps, edge, seen = [], base, set()
            while True:
                ahead = [q for q in by_edge.get(edge, ()) if q not in seen]
                if not ahead:
                    return steps, edge
                quad = quads[ahead[0]]
                seen.add(ahead[0])
                k = next(i for i in range(4) if frozenset(
                    (quad[i], quad[(i + 1) % 4])) == edge)
                steps.append((math.dist(point(quad[(k + 1) % 4]),
                                        point(quad[(k + 2) % 4]))
                              + math.dist(point(quad[k]),
                                          point(quad[(k + 3) % 4]))) / 2.0)
                edge = frozenset((quad[(k + 2) % 4], quad[(k + 3) % 4]))

        def reach(foot, head):
            """How far the row's last edge lies from the wall, across it."""
            a, b = (point(tag) for tag in foot)
            axis = [q - p for p, q in zip(a, b)]
            length = math.sqrt(sum(c * c for c in axis)) or 1.0
            axis = [c / length for c in axis]
            c, d = (point(tag) for tag in head)
            away = [(c[i] + d[i] - a[i] - b[i]) / 2.0 for i in range(3)]
            along = sum(x * y for x, y in zip(away, axis))
            return math.sqrt(max(0.0, sum(x * x for x in away)
                                 - along * along))

        by_patch = {}
        for wall, curves in plane['walls'].items():
            name = self.surface_patch_name(wall)[0]
            entry = by_patch.setdefault(name, {
                'columns': 0, 'segments': 0, 'layers': set(), 'first': [],
                'reach': []})
            for curve in curves:
                types, _tags, nodes = gmsh.model.mesh.getElements(1, curve)
                for etype, group in zip(types, nodes):
                    per = gmsh.model.mesh.getElementProperties(etype)[3]
                    flat = [int(item) for item in group]
                    for index in range(0, len(flat), per):
                        # the two end nodes; a quadrilateral's corners
                        base = frozenset(flat[index:index + 2])
                        entry['segments'] += 1
                        steps, head = row(base)
                        if not steps:
                            continue
                        entry['columns'] += 1
                        entry['layers'].add(len(steps))
                        entry['first'].append(steps[0])
                        entry['reach'].append(reach(sorted(base), sorted(head)))
        wanted = set(record.get('patches') or ())
        result, first_all, reach_all, depths = {}, [], [], set()
        for name, entry in sorted(by_patch.items()):
            asked = (record.get('requestedByPatch') or {}).get(name) or {}
            split = int(asked.get('elementsPerLayer') or 1)
            total = entry['segments']
            result[name] = {
                'selected': name in wanted, 'faces': total,
                'columns': entry['columns'],
                'coverage': entry['columns'] / total if total else None,
                'layersPerColumn': sorted(
                    {n // split if n % split == 0 else n
                     for n in entry['layers']}),
                'cellsPerColumn': sorted(entry['layers']),
                'requested': asked or None,
                'firstHeight': self.spread(entry['first']),
                'travelled': self.spread(entry['reach']),
                'reach': self.spread(entry['reach'])}
            first_all += entry['first']
            reach_all += entry['reach']
            depths |= entry['layers']
        record['achieved'] = {
            'inPlane': True, 'prisms': 0,
            'columns': sum(item['columns'] for item in result.values()),
            'layersPerColumn': sorted(depths),
            'firstHeight': self.spread(first_all),
            'travelled': self.spread(reach_all),
            'reach': self.spread(reach_all),
            'unattributed': 0, 'byPatch': result}
        short = [f'{name} ({item["columns"]} of {item["faces"]} edges)'
                 for name, item in result.items()
                 if item['coverage'] is not None
                 and item['coverage'] < 1 - 1e-9]
        if short:
            self.warnings.append(
                'the boundary layer covers only part of ' + names_text(short)
                + ': the near-wall spacing jumps where the rows stop')
        self.ledger.record(
            'gmsh/boundaryLayers/quads', True,
            'Quadrilateral rows' if first_all else None,
            applied=bool(first_all), matched=bool(first_all),
            note='rows of quadrilaterals in the plane of the case, carried '
                 'through the one cell as hexahedra')

    def surface_curves(self, tag):
        """The curves bounding one surface, unsigned."""
        return {abs(curve) for _dim, curve in self.gmsh.model.getBoundary(
            [(2, tag)], oriented=False, recursive=False)}

    def boundary_shells(self, surfaces):
        """The boundary split into connected shells, by shared curves.

        DP-55. Two surfaces that share a bounding curve are two faces of the
        same closed surface, so the transitive closure of that relation is a
        shell. A box with an obstacle inside it is two of them, and they want
        their layers grown in opposite directions.
        """
        parent = {tag: tag for tag in surfaces}

        def find(tag):
            while parent[tag] != tag:
                parent[tag] = parent[parent[tag]]
                tag = parent[tag]
            return tag

        owners: dict[int, int] = {}
        for tag in surfaces:
            for curve in self.surface_curves(tag):
                other = owners.setdefault(curve, tag)
                left, right = find(tag), find(other)
                if left != right:
                    parent[left] = right
        shells: dict[int, list[int]] = {}
        for tag in surfaces:
            shells.setdefault(find(tag), []).append(tag)
        return [sorted(group) for group in shells.values()]

    def internal_shells(self, shells):
        """The surfaces of every shell the outermost one encloses.

        DP-55. Bounding-box containment, because it answers from geometry the
        model already has. Where the tessellated route ran, the shell topology
        has already said which shells are voids and which way each is wound,
        and that reading is the better one; this is the CAD route's answer,
        where nothing is meshed until after the layers are grown. The sign of
        each shell's own volume read off its surface mesh would also serve
        (+64 for a 4 m box, +1.0 for the 1 m cube cut out of it, measured
        live), and there is no surface mesh here to read it from.

        A nested shell can only be a hole, because a multi-volume assembly is
        refused before this point.

        Empty where there is one shell, or where no single shell encloses all
        the others: then every surface keeps the direction the plan asked for,
        which is what this did before it could tell them apart.
        """
        if len(shells) < 2:
            return set()
        boxes = []
        for group in shells:
            corners = [self.gmsh.model.getBoundingBox(2, tag) for tag in group]
            boxes.append(tuple(
                [min(corner[axis] for corner in corners) for axis in range(3)]
                + [max(corner[axis] for corner in corners)
                   for axis in range(3, 6)]))
        slack = max(box[axis + 3] - box[axis]
                    for box in boxes for axis in range(3)) * 1e-9

        def encloses(outer, inner):
            return (all(outer[axis] <= inner[axis] + slack
                        for axis in range(3))
                    and all(outer[axis] >= inner[axis] - slack
                            for axis in range(3, 6)))

        enclosing = [index for index, box in enumerate(boxes)
                     if all(encloses(box, other)
                            for position, other in enumerate(boxes)
                            if position != index)]
        if len(enclosing) != 1:
            return set()
        return {tag for index, group in enumerate(shells)
                if index != enclosing[0] for tag in group}

    def shells_kept_whole(self, shells, selected, internal):
        """The core's shells that close it without being rebuilt.

        DP-124. :meth:`rebuild_unextruded` replaces every un-layered surface
        with a flat face stitched into the rim the layer stopped at, because
        the layer's own lateral faces lie in the plane of the surface it grew
        beside and the two would overlap. That reasoning is about a surface
        the layer *reaches*. A shell it never touches is not in the way of
        anything: it is still closed, still meshed and still named, and
        rebuilding it is neither possible nor wanted.

        MEASURED on `two_solid_block.stl`, one wrapped file holding a box
        inside a box. The farfield is a single volume bounded by two disjoint
        shells; with layers on the outer one every curve of every layer top is
        shared with another top, so `rim_loops` returns nothing at all and the
        rebuild refused with "the boundary layer left no rim to rebuild the
        un-layered patches from". Kept whole instead, the inner shell goes to
        `addVolume` as the hole it always was.

        Only a shell the layered one encloses is kept. The geo kernel reads
        the first surface loop of a volume as its exterior and the rest as
        holes, so an un-layered shell *outside* the layer -- an obstacle given
        layers inside a box that was not -- cannot be a loop after the first.
        That one is left in `skipped` and refused by the rebuild as before,
        rather than built into a volume turned inside out.
        """
        chosen = {int(tag) for tag in selected}
        inside = {int(tag) for tag in internal}
        kept = []
        for group in shells:
            tags = sorted(int(tag) for tag in group)
            if any(tag in chosen for tag in tags):
                continue
            if tags and all(tag in inside for tag in tags):
                kept.append(tags)
        return kept

    def shell_kept_as_exterior(self, shells, selected, internal):
        """The un-layered shell the core is bounded by from outside.

        DP-127. :meth:`shells_kept_whole` reads the same fact -- a shell the
        layer never reached needs no rebuild -- and only acts on it where the
        shell is a hole. MEASURED on `turbine_cascade`, two files and one
        fluid volume: the layer is on the blades (`99 boundary layer base(s)
        bound a hole in the volume and were grown inwards from it`) and the
        farfield around them carries none. So the untouched shell is the
        enclosing one, DP-124 declined it, the rebuild was handed it, and a
        layer that wraps a blade leaves no rim for a flat face to stitch into:
        the run died on "the boundary layer left no rim to rebuild the
        un-layered patches from".

        That volume is not ill-defined. It is bounded outside by the farfield
        and inside by the layer tops, and `addVolume` spells exactly that --
        the kept shell first, one loop of tops per body after it.

        Kept only where the split is clean: one shell that encloses all the
        others and carries no layer, and every enclosed shell layered whole.
        A shell the layer reached in part has its own faces in the way of the
        layer's laterals, which is what the rebuild exists for, so a mixture
        goes there as before rather than into a volume that covers a plane
        twice.
        """
        if len(shells) < 2 or not internal:
            return []
        chosen = {int(tag) for tag in selected}
        inside = {int(tag) for tag in internal}
        outside, enclosed = [], []
        for group in shells:
            tags = sorted(int(tag) for tag in group)
            (enclosed if tags and all(tag in inside for tag in tags)
             else outside).append(tags)
        if len(outside) != 1 or not enclosed:
            return []
        if any(tag in chosen for tag in outside[0]):
            return []
        if not all(all(tag in chosen for tag in group) for group in enclosed):
            return []
        return outside[0]

    def layer_tops_by_shell(self, shells, columns):
        """Each shell's layer tops, grouped so they can close one hole.

        DP-127. `addVolume` takes one surface loop per hole, and a cascade
        has a hole per blade. The grouping is read off the columns rather
        than the model: the top of a column stands on its base, so the tops
        of a shell's bases close around that shell and nothing else.
        """
        top_of = {int(base): int(top) for base, top in columns}
        groups = []
        for group in shells:
            tops = [top_of[int(tag)] for tag in group if int(tag) in top_of]
            if tops:
                groups.append(tops)
        return groups

    def rim_owners(self, tops):
        """Which layer top each rim curve belongs to.

        Where two extruded surfaces meet, their tops share a curve. A curve
        owned by a single top is on the rim where the layer stops.
        """
        seen: dict[int, list] = {}
        for tag in tops:
            for curve in self.surface_curves(tag):
                seen.setdefault(curve, []).append(int(tag))
        return {curve: tags[0] for curve, tags in seen.items()
                if len(tags) == 1}

    def rim_loops(self, tops):
        """Closed loops of the curves that bound exactly one layer top.

        Where two extruded surfaces meet, their tops share a curve. A curve
        owned by a single top is therefore on the rim where the layer stops --
        the outline of the hole the un-extruded surface has to fill.
        """
        rim = list(self.rim_owners(tops))
        parent = {curve: curve for curve in rim}

        def find(curve):
            while parent[curve] != curve:
                parent[curve] = parent[parent[curve]]
                curve = parent[curve]
            return curve

        by_point: dict[int, list[int]] = {}
        for curve in rim:
            for _dim, point in self.gmsh.model.getBoundary(
                    [(1, curve)], oriented=False, recursive=False):
                by_point.setdefault(abs(point), []).append(curve)
        for shared in by_point.values():
            for other in shared[1:]:
                parent[find(other)] = find(shared[0])
        loops: dict[int, list[int]] = {}
        for curve in rim:
            loops.setdefault(find(curve), []).append(curve)
        return list(loops.values())

    def facets_lie_in_a_plane(self, tag):
        """:meth:`patch_lies_in_a_plane` read off the triangles.

        DP-8285. A surface import whose own triangles are kept has no
        parameters to ask, and the bore of a tube was called flat. True where
        there are no triangles either.
        """
        try:
            nodes, flat, _parameters = self.gmsh.model.mesh.getNodes(
                2, int(tag), True, False)
            _elements, corners = self.gmsh.model.mesh.getElementsByType(
                2, int(tag))
        except Exception:                    # noqa: BLE001 - nothing to read
            return True
        places = {int(node): [float(value) for value
                              in flat[3 * index:3 * index + 3]]
                  for index, node in enumerate(nodes)}
        corners = [places.get(int(node)) for node in corners]
        area, whole = 0.0, [0.0, 0.0, 0.0]
        for start in range(0, len(corners) - 2, 3):
            a, b, c = corners[start:start + 3]
            if a is None or b is None or c is None:
                return True
            one = [b[axis] - a[axis] for axis in range(3)]
            two = [c[axis] - a[axis] for axis in range(3)]
            normal = [one[1] * two[2] - one[2] * two[1],
                      one[2] * two[0] - one[0] * two[2],
                      one[0] * two[1] - one[1] * two[0]]
            area += math.sqrt(sum(value * value for value in normal))
            whole = [whole[axis] + normal[axis] for axis in range(3)]
        length = math.sqrt(sum(value * value for value in whole))
        if not area:
            return True
        if length < 0.5 * area:
            return False
        used = [place for place in corners if place is not None]
        heights = [sum(place[axis] * whole[axis] for axis in range(3))
                   / length for place in used]
        span = max(max(place[axis] for place in used)
                   - min(place[axis] for place in used) for axis in range(3))
        return max(heights) - min(heights) <= 2e-3 * span

    def patch_lies_in_a_plane(self, tag, box):
        """Is this patch flat enough to be stood in for by a plane face?

        DP-90. :meth:`rebuild_unextruded` closes the opening a layer leaves
        with ``addPlaneSurface``, and every guard it had reads the *rim*
        rather than the patch. MEASURED on `annulus_shell.step`, layers on
        `wall4`, `wall5` and `wall6` -- the three faces of the fluid annulus
        that are not its interface with the bore. Each rim of that interface
        is a single closed circle, so it bounds exactly one point:
        `_box_holding` attributes it freely and `_out_of_plane` reports 0.0
        over fewer than four points. Both guards passed vacuously and the two
        rims, 0.4 m apart, were welded into one plane surface as outline and
        hole. The core came out open on 124 edges and the 3D pass spun on it
        for over 45 minutes emitting nothing -- `generate` has no heartbeat,
        so the GUI showed a run at 35% that never moved and had to be killed.

        The same blindness is worse where it finishes. With layers on `wall4`
        alone the interface is left with no rim at all, dropped, and the core
        closed as though the bore were not there: 0.01707852 m3 of cells
        against an analytic 0.01256637, the bore's 0.00452 m3 meshed twice
        and the two regions overlapping -- and the run published `succeeded`.

        The normal of a plane is the same everywhere on it. Sampled the way
        :meth:`normal_leaves_the_fluid` samples, that answers for a slanted
        face as well as an axis-aligned one, which a bounding box does not.
        A patch that cannot be asked is called flat: an unanswerable one
        keeps the shipped behaviour rather than refusing a run that worked.
        """
        gmsh = self.gmsh
        kept = (self.statistics.get('classification') or {}).get(
            'keptTessellation') if hasattr(self, 'statistics') else False
        try:
            if kept:
                return self.facets_lie_in_a_plane(tag)
            low, high = gmsh.model.getParametrizationBounds(2, tag)
        except Exception:                    # noqa: BLE001 - discrete surface
            return self.facets_lie_in_a_plane(tag)
        span = max(box[axis + 3] - box[axis] for axis in range(3))
        slack = max(span * 1e-6, 1e-9)
        normals = []
        for first in self.NORMAL_SAMPLES:
            for second in self.NORMAL_SAMPLES:
                params = [low[0] + (high[0] - low[0]) * first,
                          low[1] + (high[1] - low[1]) * second]
                try:
                    point = gmsh.model.getValue(2, tag, params)
                    normal = gmsh.model.getNormal(tag, params)
                except Exception:            # noqa: BLE001 - not parametrised
                    return True
                # Parametric bounds are a rectangle and a trimmed face is
                # not, so a sample off the patch says nothing about it.
                if any(not box[axis] - slack <= point[axis]
                       <= box[axis + 3] + slack for axis in range(3)):
                    continue
                length = math.sqrt(sum(value * value for value in normal))
                if length <= 0.0:
                    continue
                normals.append([value / length for value in normal])
        if len(normals) < 2:
            return True
        first = normals[0]
        # Unsigned: a parametrisation may flip the normal across the patch
        # without the patch bending at all.
        return all(abs(sum(first[axis] * other[axis] for axis in range(3)))
                   >= 1.0 - 1e-4 for other in normals[1:])

    def rebuild_unextruded(self, skipped, tops, boxes, columns, remove=True):
        """Close the core volume across the surfaces that grew no layer.

        R118. The core is rebuilt from the extrusion's *top* surfaces, and with
        only some surfaces extruded that loop is open. The un-extruded surface
        cannot simply join it: the layer's own lateral faces lie in the same
        plane, so the two overlap. MEASURED on a 0.1 x 0.1 x 0.6 m duct, layers
        on the four walls only -- reusing the caps gave "PLC Error: a segment
        and a facet intersect", adding the laterals gave "Invalid boundary mesh
        (overlapping facets)", and the z=0 plane was covered twice over,
        0.02 m2 of facets for a 0.01 m2 face. Rebuilding each un-extruded
        surface from the rim the extrusion left, and deleting the original,
        closes it: 14,199 tets + 16,712 prisms, 0.005999988 m3 against an
        analytic 0.006, and not one prism rooted on either cap (against 388 on
        the same duct with every surface extruded).
        """
        gmsh = self.gmsh
        rebuilt = {}
        # R118. Every geometric read below -- the rim's points,
        # its plane, its span -- goes through `gmsh.model`, and
        # the extrusion built its rims in the `geo` kernel.
        # MEASURED on `annulus_shell` without this call: all four
        # rim curves answer `Empty bounding box`, parametrise as
        # (0, 1) with `getValue` returning the origin, and bound
        # no points at all -- so every guard here passed
        # vacuously, all four rims were attributed to one cap and
        # the plane surface built across them held two concentric
        # circles in one loop. Gmsh then spun on `8 intersections
        # in the 1D mesh (curves 10 10 12 12 33 33 35 35)` for
        # over thirty minutes without growing by a byte.
        gmsh.model.geo.synchronize()
        owners = self.rim_owners(tops)
        bases = {int(top): int(base) for base, top in columns}
        names = sorted({self.surface_patch_name(tag)[0] for tag in skipped})
        # DP-90. The closure built below is a plane, so a patch that is not
        # one cannot be stood in for. Refused here, where the patch still has
        # a name, rather than left to a 3D pass that does not return.
        curved = [tag for tag in skipped
                  if not self.patch_lies_in_a_plane(tag, boxes[tag])]
        if curved:
            bent = sorted({self.surface_patch_name(tag)[0] for tag in curved})
            raise MeshFailure(
                'the patches left without a boundary layer — '
                + names_text(bent) + ' — are not flat, and the opening a '
                'layer leaves can only be closed with a flat face. A curved '
                'patch cannot be left uncovered: the core would be rebuilt as '
                'though the curve were not there. Name a set of patches that '
                'leaves only flat ones uncovered, or turn layers off.')
        if self._bare_patches_meet(skipped):
            # DP-7847. An edge two un-layered patches share has no rim: a flat
            # face drawn from the rims alone leaves the patch's own outline
            # out. MEASURED on a wing between the end planes of an outer
            # domain, layers on the wing: each end plane was rebuilt as a disc
            # across the wing's section, and the core lay over the layer.
            closed = self.rebuild_touching_unextruded(
                skipped, tops, boxes, columns, remove)
            if closed:
                return closed
        rings = []
        for curves in self.rim_loops(tops):
            # MEASURED: the rim only outlines the un-layered patch when the
            # layer surrounds it. Asking for layers on the inlet of the duct
            # and *not* on its walls leaves a rim that loops round the tube
            # instead, and the plane surface built across it cuts through the
            # domain -- the run died four stages later on "Invalid boundary
            # mesh (overlapping facets) on surface 63 surface 64". A rim that
            # does not sit inside the patch it is standing in for, or that is
            # not flat, is refused here where the cause can still be named.
            points = self._loop_points(curves)
            owner = self._box_holding(boxes, points)
            if owner is None:
                # DP-6680. The patches without a layer touch one another, so
                # the rim crosses from one of them into the next and no single
                # flat face can close it. Each of them is closed on its own.
                closed = self.rebuild_touching_unextruded(
                    skipped, tops, boxes, columns, remove)
                if closed:
                    return closed
            if owner is None:
                raise MeshFailure(
                    'the boundary layer leaves an opening that does not lie '
                    'on any of the patches without one (' + names_text(names)
                    + '), so it cannot be closed: the layer has to surround '
                    'them. Grow the layer on the patches around them too, or '
                    'turn layers off.')
            deviation, extent = self._out_of_plane(points)
            if deviation > max(extent * 1e-4, 1e-12):
                raise MeshFailure(
                    'the patches left without a boundary layer — '
                    + names_text(names) + f' — span {deviation:.4g} m out of '
                    'any one plane, and the opening the layer leaves can only '
                    'be closed with a flat face. Grow the layer on them too, '
                    'or turn layers off.')
            rings.append((owner, curves))
        grouped: dict[int, list[list[int]]] = {}
        for owner, curves in rings:
            grouped.setdefault(owner, []).append(curves)
        for owner, members in grouped.items():
            # An annular opening leaves two rims in one plane, and one plane
            # surface per rim lays a disc across the bore. MEASURED on
            # `annulus_shell`: the fluid is the space between two cylinders,
            # so each end cap is bounded by the inner layer's rim and the
            # outer layer's rim together. The widest rim is the outline and
            # every other one is a hole in it.
            flat = self._flat_axis(boxes[owner])
            members.sort(reverse=True, key=lambda ring: self._rim_rank(
                ring, owners, bases, flat))
            # Plan 50 IP28 (DP-6437). Rebuilt one carved volume at a time, a
            # face two of them share leaves the same rim in both, and one
            # plane serves both: the interface stays one surface.
            cache = getattr(self, '_plane_cache', None)
            key = frozenset(abs(int(curve)) for ring in members
                            for curve in ring)
            if cache is not None and key in cache:
                rebuilt[cache[key]] = [curve for ring in members
                                       for curve in ring]
                continue
            try:
                loops = [gmsh.model.geo.addCurveLoop(ring, reorient=True)
                         for ring in members]
                surface = gmsh.model.geo.addPlaneSurface(loops)
                if cache is not None:
                    cache[key] = surface
            except Exception as error:
                raise MeshFailure(
                    'the patches left without a boundary layer could not be '
                    f'rebuilt to close the core volume: {error}. Grow the '
                    'layer on every patch, or turn layers off.') from error
            rebuilt[surface] = [curve for ring in members for curve in ring]
        if not rebuilt:
            raise MeshFailure(
                'the boundary layer left no rim to rebuild the un-layered '
                'patches from, so the core volume cannot be closed')
        gmsh.model.geo.synchronize()
        if remove:
            self.remove_unextruded(skipped)
        return rebuilt

    def _bare_patches_meet(self, skipped) -> bool:
        """Do two of the *skipped* patches share an edge?"""
        seen: set[int] = set()
        for tag in {int(tag) for tag in skipped}:
            curves = {int(curve) for curve in self.surface_curves(tag)}
            if curves & seen:
                return True
            seen |= curves
        return False

    @staticmethod
    def _in_one_plane(points, tolerance) -> bool:
        """Whether *points* lie in one plane, to *tolerance* (DP-7400)."""
        origin = points[0]
        arms = [[b - a for a, b in zip(origin, point)] for point in points[1:]]
        first = max(arms, key=lambda arm: math.hypot(*arm))
        normal = max(([first[1] * arm[2] - first[2] * arm[1],
                       first[2] * arm[0] - first[0] * arm[2],
                       first[0] * arm[1] - first[1] * arm[0]]
                      for arm in arms), key=lambda n: math.hypot(*n))
        length = math.hypot(*normal)
        return length > 0.0 and all(
            abs(sum(n * a for n, a in zip(normal, arm))) <= tolerance * length
            for arm in arms)

    def rebuild_touching_unextruded(self, skipped, tops, boxes, columns,
                                    remove=True, section=(), kept=()):
        """Close the core when the patches without a layer touch each other.

        DP-6680. Where the un-layered patches meet edge to edge -- the inlet,
        outlet and two cut faces of a sector, the inlet, outlet and interface
        of a two-body model -- the rim the layer leaves runs from one of them
        into the next, and :meth:`rebuild_unextruded`'s one flat face per rim
        cannot stand in for it. MEASURED on the FoamCAD `sector` model, the
        Layers page's default (the shroud alone): one rim of four curves on
        four planes, and Generate refused.

        Each un-layered patch is closed on its own instead, by a flat face
        whose outline is

        * the rim curve standing over each edge it shared with a layered
          wall (the far edge of that edge's lateral face), and
        * a new straight edge for each edge it shared with another
          un-layered patch, from the top of the layer's column where an end
          stood on a wall, else from a new point where the old one was.

        Two flat patches meet in a straight line, and a layer column stands
        along that line when the wall it grew from crosses both patches
        square, so the shortened edge holds the column's top. A column that
        leaves that line, an edge that is not straight, or a closed outline
        that will not form leaves this method answering ``{}``, and the
        caller refuses the run as before. Every new edge is built once and
        shared by the two faces either side of it, so they meet edge to edge.

        DP-7400. *section* names the faces that carry the plane of a sheet on
        across the volume. Where that plane crosses the walls at a slant the
        columns leave it, and the edge between such a face and its neighbour
        may follow them, as long as both faces still come out flat.

        DP-8190. *kept* are the edges that stay as they are: the layers of
        another volume stand on them.
        """
        gmsh = self.gmsh
        tops = {int(tag) for tag in tops}
        walls = {int(base) for base, _top in columns}

        def ends(curve):
            return {abs(int(point)) for _dim, point in gmsh.model.getBoundary(
                [(1, int(curve))], oriented=False, combined=False,
                recursive=False)}

        def at(point):
            return list(gmsh.model.getValue(0, int(point), []))

        # The lateral standing on a wall's edge is bounded by that edge (the
        # base), the rim over it, and one column per end; the column joins a
        # base point to the top of the layer above it.
        rim_over: dict[int, int] = {}
        top_of: dict[int, int] = {}
        column_to: dict[int, int] = {}
        for base, curve, _lateral, sides in self._laterals_of(tops):
            upper = ends(curve)
            rim_over[base] = curve
            for column in sides:
                joined = ends(column)
                if column == base or not joined & upper:
                    continue
                below = joined - upper
                if len(below) == 1:
                    top = (joined & upper).pop()
                    top_of[below.pop()], column_to[top] = top, column
        if not rim_over:
            return {}
        self._columns_on_a_neighbours_point(skipped, boxes, top_of, ends, at)

        # One volume of several (`rebuild_each_core`): the edges, points and
        # faces built for the volumes before this one are reused.
        shared = getattr(self, '_touching_shared', None) or {
            'points': {}, 'edges': {}, 'faces': {}}
        new_point: dict[int, int] = shared['points']
        new_edge: dict[int, int] = shared['edges']
        built: dict[int, tuple] = shared['faces']
        rebuilt = {}
        owners = {}
        together = {int(tag) for tag in section}
        beside: dict[int, set] = {}
        for tag in skipped if together else ():
            for curve in self.surface_curves(tag):
                beside.setdefault(abs(int(curve)), set()).add(int(tag))
        slanted = set()
        # DP-8318. A point of an edge that stays is no point to draw anew.
        stays = {point for curve in kept for point in ends(curve)}

        def point_for(point):
            if point in top_of:
                return top_of[point]
            if point in stays:
                return point
            if point not in new_point:
                x, y, z = at(point)
                # with the size that was set on the old one, 0 for none
                new_point[point] = gmsh.model.geo.addPoint(
                    x, y, z, float(gmsh.model.mesh.getSizes([(0, point)])[0]))
                self.layer_point_pieces[point] = [new_point[point]]
            return new_point[point]

        for tag in skipped:
            curves = self.surface_curves(tag)
            normal, origin = self.patch_plane(tag)
            extent = math.dist(boxes[tag][:3], boxes[tag][3:]) or 1.0
            ring = []
            for curve in sorted(curves):
                curve = abs(int(curve))
                # Kept goes first: a face closed for the volume before this
                # one joins the rim to an edge that stays (DP-8318).
                if curve in kept:
                    ring.append(curve)
                    continue
                if curve in rim_over:
                    ring.append(rim_over[curve])
                    continue
                if curve in new_edge:
                    ring.append(new_edge[curve])
                    continue
                joined = sorted(ends(curve))
                if len(joined) != 2 or not self._curve_is_straight(curve):
                    return {}
                for point in joined:
                    if point in top_of and not self._column_runs_along(
                            point, curve, walls,
                            flat_faces.lean_allowed(self, curve)):
                        if not beside.get(curve, set()) & together:
                            return {}
                        slanted |= beside[curve]
                for point in joined:
                    if point not in top_of and abs(sum(
                            n * (p - o) for n, p, o
                            in zip(normal, at(point), origin))) > extent * 1e-4:
                        return {}
                # The way the old edge ran: a graded node count (DP-8133) is
                # finer at its start.
                low, _high = gmsh.model.getParametrizationBounds(1, curve)
                start = gmsh.model.getValue(1, curve, [low[0]])
                joined.sort(key=lambda point: math.dist(at(point), start))
                new_edge[curve] = gmsh.model.geo.addLine(
                    point_for(joined[0]), point_for(joined[1]))
                self.layer_curve_pieces[curve] = [new_edge[curve], *(
                    column_to[top_of[point]] for point in joined
                    if point in top_of)]
                ring.append(new_edge[curve])
            if int(tag) in built:
                # A face this volume shares with one closed before it stands
                # for both only if both see the same outline.
                surface, before = built[int(tag)]
                if set(before) != set(ring):
                    return {}
                rebuilt[surface] = ring
                continue
            try:
                # The new edges are read back below; the model holds them
                # only once the geo kernel is synchronised.
                gmsh.model.geo.synchronize()
                if int(tag) in slanted and not self._in_one_plane(
                        [at(point) for curve in ring
                         for point in sorted(ends(curve))], extent * 1e-4):
                    return {}
                # DP-8901. The volume on the other side may have been closed
                # by `rebuild_unextruded`, or is about to be: one face over
                # one rim, not two that lie on each other.
                cache = getattr(self, '_plane_cache', None)
                key = frozenset(abs(int(curve)) for curve in ring)
                surface = (cache or {}).get(key)
                if surface is None:
                    loops = [gmsh.model.geo.addCurveLoop(group, reorient=True)
                             for group in self._rings_widest_first(ring)]
                    surface = gmsh.model.geo.addPlaneSurface(loops)
                    if cache is not None:
                        cache[key] = surface
            except Exception:                    # noqa: BLE001 - refused above
                return {}
            rebuilt[surface] = ring
            owners[surface] = tag
            built[int(tag)] = (surface, list(ring))
        gmsh.model.geo.synchronize()
        # DP-6054 pairs the edges a periodic side shares with the walls, so
        # both layers are extruded off the same nodes. An edge rebuilt here
        # lies between two bare patches and touches no wall: it is left to
        # `copy_periodic_surfaces` with the rest of the rebuilt face. Paired
        # as an edge, Gmsh refused it at the volume pass -- MEASURED on the
        # FoamCAD sector (Gmsh 4.15.2), "Can't find periodic counterpart of
        # mesh edge 8-3093 on curve 28": its end is a column top, which the
        # layer moves along the averaged wall normal, 7e-5 off the plane.
        side = getattr(self, 'layer_side_curves', None)
        if side:
            for tag in list(side):
                side[tag] = [int(curve) for curve in side[tag]
                             if int(curve) not in new_edge]
        if remove:
            self.remove_unextruded(skipped)
            self.remove_replaced_bare_edges(new_edge, new_point)
        for surface, tag in owners.items():
            # A patch with no edge on a wall has no lateral to be traced back
            # through; it is named here, as the face that stands in for it.
            if not any(curve in rim_over.values() for curve in rebuilt[surface]):
                self.layer_replacements.setdefault(tag, []).append(surface)
        return rebuilt

    def _columns_on_a_neighbours_point(self, skipped, boxes, top_of, ends,
                                       at):
        """Read a column that stands on a neighbour's point as this body's.

        DP-6709. Two bodies kept apart (a non-conformal interface) each have
        a point at every corner where they touch, and Gmsh hangs the layer's
        column on the one with the lower tag. MEASURED on the FoamCAD
        `duct_cht` model, a duct under a block with a fan and a screen
        embedded in it, the duct's points renumbered by the sheets (22-29
        against the block's 9-16): the four columns at the interface stood
        on the block's points 10, 12, 14 and 16, the duct's own corners had
        no column, the new edges of the inlet were drawn from new points and
        "Curve loop 1 is wrong" refused the run. A point of a bare patch with
        no column takes the column of the one point that lies on it.
        """
        own = {point for tag in skipped
               for curve in self.surface_curves(tag)
               for point in ends(abs(int(curve)))}
        stray = {point: at(point) for point in top_of if point not in own}
        if not stray:
            return
        reach = max((math.dist(boxes[tag][:3], boxes[tag][3:])
                     for tag in skipped), default=1.0) * 1e-7
        for point in sorted(own - set(top_of)):
            here = at(point)
            found = [other for other, there in stray.items()
                     if math.dist(here, there) <= reach]
            if len(found) == 1:
                top_of[point] = top_of[found[0]]

    def remove_replaced_bare_edges(self, new_edge, new_point):
        """Remove the edges and points `rebuild_touching_unextruded` replaced.

        They belonged to the removed patches alone: left behind they would
        mesh on their own. Called once the patches are gone.
        """
        gmsh = self.gmsh
        for dim, tags in ((1, sorted(new_edge)), (0, sorted(new_point))):
            # DP-6727. Gmsh answers numpy arrays: ``not`` of one with two
            # or more items raised ValueError (FoamCAD fc_cht, 9 Dec 2026).
            loose = [(dim, tag) for tag in tags
                     if len(gmsh.model.getAdjacencies(dim, tag)[0]) == 0]
            self.remove_entities(loose)

    def patch_plane(self, tag):
        """(normal, point) of a flat patch, read at the middle of its range."""
        low, high = self.gmsh.model.getParametrizationBounds(2, int(tag))
        middle = [(a + b) / 2 for a, b in zip(low, high)]
        normal = list(self.gmsh.model.getNormal(int(tag), middle))
        point = list(self.gmsh.model.getValue(2, int(tag), middle))
        return normal, point

    def _curve_is_straight(self, curve):
        """Does every sampled point of the curve lie on its chord?"""
        gmsh = self.gmsh
        low, high = gmsh.model.getParametrizationBounds(1, int(curve))
        steps = [low[0] + (high[0] - low[0]) * k / 8 for k in range(9)]
        points = gmsh.model.getValue(1, int(curve), steps)
        points = [points[i:i + 3] for i in range(0, len(points), 3)]
        first, last = points[0], points[-1]
        chord = [b - a for a, b in zip(first, last)]
        length = math.sqrt(sum(c * c for c in chord))
        if length <= 0.0:
            return False
        for point in points[1:-1]:
            off = [p - a for p, a in zip(point, first)]
            along = sum(o * c for o, c in zip(off, chord)) / length
            gap = math.sqrt(max(sum(o * o for o in off) - along * along, 0.0))
            if gap > length * 1e-6:
                return False
        return True

    def _column_runs_along(self, point, curve, bases, least=1.0 - 1e-3):
        """Does the layer column at ``point`` grow along ``curve``?

        The column follows the mean normal of the layered walls at the
        point. The edge it shortens is the meeting line of two flat patches,
        so the column's top lies on it only when that normal runs along it,
        or is laid along it (DP-8955, *least* is the cosine that may be).
        """
        gmsh = self.gmsh
        joined = [abs(int(p)) for _d, p in gmsh.model.getBoundary(
            [(1, int(curve))], oriented=False, combined=False, recursive=False)]
        other = next((p for p in joined if p != int(point)), None)
        if other is None:
            return False
        here = gmsh.model.getValue(0, int(point), [])
        there = gmsh.model.getValue(0, int(other), [])
        direction = [b - a for a, b in zip(here, there)]
        length = math.sqrt(sum(d * d for d in direction)) or 1.0
        direction = [d / length for d in direction]
        normals = []
        edges, _down = gmsh.model.getAdjacencies(0, int(point))
        walls = set()
        for edge in edges:
            upward, _ = gmsh.model.getAdjacencies(1, int(edge))
            walls.update(int(tag) for tag in upward if int(tag) in bases)
        for wall in walls:
            try:
                uv = gmsh.model.getParametrization(2, wall, list(here))
                normals.append(list(gmsh.model.getNormal(wall, list(uv))))
            except Exception:                    # noqa: BLE001 - kernel gap
                continue
        if not normals:
            return False
        mean = [sum(n[i] for n in normals) for i in range(3)]
        size = math.sqrt(sum(m * m for m in mean)) or 1.0
        return abs(sum(m / size * d for m, d in zip(mean, direction))) >= least

    def _rings_widest_first(self, curves):
        """Split a patch's outline into closed rings, the widest one first."""
        gmsh = self.gmsh
        parent = {curve: curve for curve in curves}

        def find(curve):
            while parent[curve] != curve:
                parent[curve] = parent[parent[curve]]
                curve = parent[curve]
            return curve

        by_point: dict[int, list[int]] = {}
        for curve in curves:
            for _dim, point in gmsh.model.getBoundary(
                    [(1, curve)], oriented=False, recursive=False):
                by_point.setdefault(abs(point), []).append(curve)
        for shared in by_point.values():
            for other in shared[1:]:
                parent[find(other)] = find(shared[0])
        rings: dict[int, list[int]] = {}
        for curve in curves:
            rings.setdefault(find(curve), []).append(curve)

        def span(ring):
            points = self._loop_points(ring)
            if len(points) < 2:
                return 0.0
            return max(math.dist(a, b) for a in points for b in points)

        return sorted(rings.values(), key=span, reverse=True)

    def remove_unextruded(self, skipped):
        """Delete the patches the rebuild stood in for."""
        # The originals still carry their triangles; clearing the mesh first is
        # what keeps them out of the z=0 plane when the kernel is discrete.
        self.gmsh.model.mesh.clear([(2, tag) for tag in skipped])
        self.remove_entities([(2, tag) for tag in skipped])
        for tag in skipped:
            self.layer_replacements.setdefault(tag, [])

    def _loop_points(self, curves):
        """Coordinates of the points bounding a set of curves.

        R118. `combined` defaults to true, and a closed curve begins and
        ends at one point: combining cancels the two occurrences against
        each other and the curve is reported as bounding nothing at all.
        MEASURED on `annulus_shell`, whose four rims are full circles --
        every one of them returned no points, `_box_holding` then held
        them all to be inside the first cap it looked at, and the plane
        surface built across them carried two concentric circles in one
        loop. Gmsh spun on `8 intersections in the 1D mesh` for over
        thirty minutes.
        """
        seen, points = set(), []
        for curve in curves:
            for _dim, point in self.gmsh.model.getBoundary(
                    [(1, curve)], oriented=False, combined=False,
                    recursive=False):
                tag = abs(point)
                if tag not in seen:
                    seen.add(tag)
                    points.append(list(self.gmsh.model.getValue(0, tag, [])))
        return points

    def _flat_axis(self, box):
        """The axis an un-layered patch has no thickness in."""
        extents = [box[axis + 3] - box[axis] for axis in range(3)]
        return extents.index(min(extents))

    def _rim_rank(self, curves, owners, bases, flat):
        """How wide the layer this rim belongs to started out, in the cap.

        R118. The rim itself cannot be measured: it is a `geo` curve the
        extrusion made, and MEASURED on `annulus_shell` those answer `Empty
        bounding box`, parametrise as (0, 1) and evaluate to the origin. The
        surface the layer grew from is the imported one, and that has real
        coordinates -- so the rims of one cap are ranked by the bases behind
        them, measured across the cap rather than along it.

        This is exact for the shape that needs it, nested shells, where the
        rim is its base offset by the layer thickness. It would not be for a
        base that narrows away from the cap, and no such case is meshed here:
        a cap with a single rim never asks the question.
        """
        spans = []
        for curve in curves:
            base = bases.get(owners.get(int(curve)))
            if base is None:
                continue
            try:
                box = self.gmsh.model.getBoundingBox(2, int(base))
            except Exception:                                # noqa: BLE001
                continue
            spans.append(max(box[axis + 3] - box[axis]
                             for axis in range(3) if axis != flat))
        return max(spans) if spans else 0.0

    @staticmethod
    def _box_holding(boxes, points):
        """Which un-layered surface's box holds all of these points.

        `_within_any` answered whether any of them did. The rebuild now has
        to group the rims by the patch each one stands in, because a patch
        can be left with more than one -- so the answer has to say which.
        """
        # An empty set of points is held by every box: `all` over nothing
        # is true. MEASURED, that is not a hypothetical -- a rim made of
        # full circles bounds no points at all, and the first box in the
        # dictionary then claimed all four of them.
        if not points:
            return None
        for tag, box in boxes.items():
            span = max(box[index + 3] - box[index] for index in range(3))
            slack = max(span * 1e-6, 1e-9)
            if all(box[index] - slack <= point[index] <= box[index + 3] + slack
                   for point in points for index in range(3)):
                return tag
        return None

    @staticmethod
    def _within_any(boxes, points):
        """Do all these points sit inside one un-layered surface's box?

        The rebuilt face stands in for a patch, so it has to be where that
        patch was. Its own bounding box cannot be asked for -- a geo surface
        that has not been meshed yet answers +-DBL_MAX -- but the points of
        its rim have real coordinates.
        """
        # An empty set of points is held by every box: `all` over nothing
        # is true. MEASURED, that is not a hypothetical -- a rim made of
        # full circles bounds no points at all, and the first box in the
        # dictionary then claimed all four of them.
        if not points:
            return False
        for box in boxes.values():
            span = max(box[index + 3] - box[index] for index in range(3))
            slack = max(span * 1e-6, 1e-9)
            if all(box[index] - slack <= point[index] <= box[index + 3] + slack
                   for point in points for index in range(3)):
                return True
        return False

    @staticmethod
    def _out_of_plane(points):
        """``(worst distance from the best plane, size of the rim)``, metres.

        Three points always lie in a plane, so a rim of three or fewer is flat
        by definition and reports zero.
        """
        if len(points) < 4:
            return 0.0, 0.0
        origin = points[0]

        def offset(point):
            return [point[index] - origin[index] for index in range(3)]

        def norm(vector):
            return math.sqrt(sum(value * value for value in vector))

        extent = max(norm(offset(point)) for point in points)
        first = max(points, key=lambda point: norm(offset(point)))
        base = offset(first)

        def cross(left, right):
            return [left[1] * right[2] - left[2] * right[1],
                    left[2] * right[0] - left[0] * right[2],
                    left[0] * right[1] - left[1] * right[0]]

        normal = max((cross(base, offset(point)) for point in points),
                     key=norm)
        length = norm(normal)
        if length <= 0.0:
            return 0.0, extent           # every point on one line: still flat
        unit = [value / length for value in normal]
        deviation = max(abs(sum(unit[index] * offset(point)[index]
                                for index in range(3)))
                        for point in points)
        return deviation, extent

    def _owners_on_its_side(self, lateral, owners) -> set:
        """The bare patches of the body that this side of a layer is in.

        DP-8295. An edge of a shared face with layers on both sides can bound
        a bare patch of each body, as where both end at one symmetry plane.
        """
        rim = self._outline(lateral)
        volumes = {volume for top, volume in self._top_side.items()
                   if rim & self._outline(top)}
        return {owner for owner in owners
                if any(int(owner) in self._core_surfaces.get(volume, ())
                       for volume in volumes)} or owners

    def name_layer_replacements(self, skipped_curves, rebuilt_loops, laterals):
        """Hand each new face the patch name of the surface it replaced.

        An un-layered inlet ends up covered by the extrusion's own lateral
        faces -- the frame the layer leaves in that plane -- plus the rebuilt
        inner face. Both are real boundary faces and both must carry the patch
        name, or publication refuses the mesh for boundary faces no physical
        group names.

        MEASURED (R118): geometry cannot do this attribution. Asked right after
        the rebuild, ``getBoundingBox`` returns +-DBL_MAX for a freshly added
        plane surface and raises "Empty bounding box" for every extruded
        lateral, so the two caps of the live duct came back unnamed and the
        mesh published with no inlet and no outlet at all. Topology answers:
        a lateral was extruded along a curve that bounded the surface it now
        stands in for, and the rebuilt face is stitched to the far edge of
        those same laterals.
        """
        gmsh = self.gmsh
        owner_of_curve: dict[int, list[int]] = {}
        for tag, curves in skipped_curves.items():
            for curve in curves:
                owner_of_curve.setdefault(curve, []).append(tag)
        lateral_owner: dict[int, int] = {}
        for tag in laterals:
            owners = {owner for curve in self.surface_curves(tag)
                      for owner in owner_of_curve.get(curve, ())}
            if len(owners) > 1:
                owners = self._owners_on_its_side(tag, owners)
            if len(owners) == 1:
                owner = owners.pop()
                lateral_owner[tag] = owner
                self.layer_replacements[owner].append(tag)
        for surface, curves in rebuilt_loops.items():
            votes: dict[int, int] = {}
            for curve in curves:
                upward, _down = gmsh.model.getAdjacencies(1, curve)
                for neighbour in upward:
                    owner = lateral_owner.get(int(neighbour))
                    if owner is not None:
                        votes[owner] = votes.get(owner, 0) + 1
            if not votes:
                continue
            owner = max(votes, key=lambda tag: (votes[tag], -tag))
            names = sorted({self.surface_patch_name(tag)[0] for tag in votes})
            if len(names) > 1:
                # Two un-layered patches meeting edge to edge share one hole,
                # and one rebuilt face cannot belong to both.
                flat_faces.refuse_one_face_for(self, votes, names)
                self.warnings.append(
                    'patches ' + names_text(names) + ' grew no boundary layer '
                    'and meet across the same opening; the face rebuilt to '
                    f'close it publishes as {self.surface_patch_name(owner)[0]}')
            self.layer_replacements[owner].append(surface)
            for other in votes:
                if other != owner:
                    self.layer_shared_faces.setdefault(other, []).append(
                        int(surface))
        for tag, members in self.layer_replacements.items():
            members[:] = dict.fromkeys(members)
            if not members:
                name, _known = self.surface_patch_name(tag)
                self.warnings.append(
                    f'patch {name!r} grew no boundary layer and no rebuilt '
                    'face could be traced back to it, so it may publish with '
                    'fewer faces than it had')
