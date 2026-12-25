"""What was set on an entity by its number, after the boundary layers.

DP-8133. Growing layers takes each volume apart into a core and the layer
volumes and rebuilds the patches that grow none, and Gmsh gives a number that
came free to the next new entity. A size field, a node count or a structure
row names its entities by number, so it was left on another body: MEASURED on
Gmsh 4.15.2 with two boxes, a target size on the second one refined the layer
on one face of the first. A field on a patch that was rebuilt ended the
process ("Unknown model entity"). Everything of that kind is put on what
stands for its entity now, and what cannot be is said by name.
"""
from __future__ import annotations

import math

from .common import MeshFailure                          # sets sys.path

import entity_controls_v1
import structure_v1
from quantities import agreeing, names_text
from .threads import draw

#: Field type -> its options that hold entity numbers, and their dimension.
_BOUND = (('PointsList', 0), ('CurvesList', 1), ('SurfacesList', 2),
          ('VolumesList', 3))
ENTITY_LISTS = {
    'Constant': _BOUND, 'Restrict': _BOUND,
    'Distance': _BOUND[:3], 'Attractor': _BOUND[:3],
    'Extend': _BOUND[1:3], 'AttractorAnisoCurve': _BOUND[1:2],
    'BoundaryLayer': (*_BOUND[:2], ('FanPointsList', 0),
                      ('ExcludedSurfacesList', 2)),
}
#: Those that sample the geometry of their entities, once.
SAMPLED = ('Distance', 'Attractor', 'AttractorAnisoCurve')
_WORDS = ('point', 'curve', 'surface', 'volume')


def _words(dim, tags) -> str:
    return (_WORDS[dim] + agreeing(len(tags), '', 's') + ' '
            + names_text(str(tag) for tag in tags))


class CarriedStage:
    """The step after :meth:`LayersStage.apply_boundary_layers`."""

    def carry_over_layers(self) -> None:
        """Put every control set by entity number on what stands for it."""
        self.carry_fields()
        self.carry_entity_controls_over_layers()
        self.carry_groups()
        if self.entities_before_layers:
            self.carry_counts()
            self.carry_structure()
        self.layering = False        # DP-8297: what fails now is not of them

    # -- what stands for an entity ---------------------------------------- #

    def entities_now(self, dim, tags) -> tuple[list, list]:
        """``(now, lost)``: what stands for *tags*, the numbers of the model
        before the layers, and those nothing stands for."""
        before = self.entities_before_layers.get(dim)
        here = {int(tag) for _dim, tag in self.gmsh.model.getEntities(dim)}
        table = (self.layer_point_pieces, self.layer_curve_pieces,
                 self.layer_replacements, self.volume_replacements)[dim]
        now, lost = [], []
        for tag in tags:
            if tag in table and (dim > 1 or tag not in here):
                found = [int(piece) for piece in table[tag]]
                if dim == 2:
                    found += self.layer_shared_faces.get(tag, ())
            else:
                found = [tag] if before is None or tag in before else []
            found = [piece for piece in found if piece in here]
            now += [piece for piece in found if piece not in now]
            if not found:
                lost.append(tag)
        return now, lost

    def groups_as_drawn(self) -> dict:
        """``{(dim, group): (name, its entities)}``."""
        model = self.gmsh.model
        return {(int(dim), int(group)): (
            model.getPhysicalName(dim, group),
            [int(tag) for tag in model.getEntitiesForPhysicalGroup(
                dim, group)]) for dim, group in model.getPhysicalGroups()}

    def carry_groups(self) -> None:
        """The physical groups on the model before the layers."""
        model = self.gmsh.model
        for (dim, group), (name, old) in self.groups_before_layers.items():
            now, lost = self.entities_now(dim, old)
            if now != old:
                model.removePhysicalGroups([(dim, group)])
                if now:
                    model.addPhysicalGroup(dim, now, group, name)
            if lost:
                self.warnings.append(
                    f'physical group {name!r}: {_words(dim, lost)} '
                    f'{agreeing(len(lost), "is", "are")} no longer in the '
                    'model (left out of the mesh, or replaced when the '
                    'boundary layer was grown)')

    def entities_drawn(self, dim, tags) -> list:
        """The numbers *tags* had before the layers: those a person picks."""
        if not self.entities_before_layers:
            return list(tags)
        held, out = set(tags), []
        table = (self.layer_point_pieces, self.layer_curve_pieces,
                 self.layer_replacements, self.volume_replacements)[dim]
        for tag in sorted(self.entities_before_layers[dim]):
            if tag in held or tag in table:
                now, _lost = self.entities_now(dim, [tag])
                if now and held.issuperset(now):
                    out.append(tag)
                    held.difference_update(now)
        return out + sorted(held)

    # -- sizes ------------------------------------------------------------ #

    def carry_fields(self, tags=None) -> None:
        """The entity lists of the fields *tags* (every field of the model).

        Set again even where no number changed: Gmsh adds the boundary of an
        entity to the list once, at the first use, and that boundary may be
        another one now."""
        field = self.gmsh.model.mesh.field
        self.sampled_fields.difference_update(tags or ())    # new ones
        for tag in (field.list() if tags is None else tags):
            if tag in self.sampled_fields:
                continue
            for option, dim in ENTITY_LISTS.get(field.getType(tag), ()):
                old = [int(value) for value in field.getNumbers(tag, option)]
                if not old:
                    continue
                now, lost = self.entities_now(dim, old)
                field.setNumbers(tag, option, [float(item) for item in now])
                self._say_carried(int(tag), dim, old, now, lost)

    def sample_distances(self) -> None:
        """Have the distance fields read their entities as they are drawn.

        They sample them at their first use and keep that. MEASURED (Gmsh
        4.15.2): after the layers they leave out a patch that is gone, and a
        rebuilt one is not where it will be until the layer is meshed. The use
        is a short edge, meshed with the background field and thrown away; the
        option and the visibility are as they were afterwards."""
        gmsh = self.gmsh
        field, geo = gmsh.model.mesh.field, gmsh.model.geo
        found = [int(tag) for tag in field.list()
                 if field.getType(tag) in SAMPLED]
        if not found:
            return
        entities = gmsh.model.getEntities()
        shown = [item for item in entities if gmsh.model.getVisibility(*item)]
        only = gmsh.option.getNumber('Mesh.MeshOnlyVisible')
        box = gmsh.model.getBoundingBox(-1, -1)
        end = (box[0] + 1e-4 * math.dist(box[:3], box[3:]), *box[1:3])
        gmsh.model.setVisibility(entities, 0)
        line = geo.addLine(geo.addPoint(*box[:3]), geo.addPoint(*end))
        try:
            geo.synchronize()
            gmsh.option.setNumber('Mesh.MeshOnlyVisible', 1)
            # DP-8316. MEASURED: made with Packing of parallelograms this one
            # edge left that algorithm's guiding field as the background
            # field, and a box got 6 cells for its 13,364.
            draw(gmsh, 1)
            self.sampled_fields.update(found)
        finally:
            gmsh.model.mesh.clear([(1, line)])
            gmsh.option.setNumber('Mesh.MeshOnlyVisible', only)
            geo.remove([(1, line)], recursive=True)
            geo.synchronize()
            gmsh.model.setVisibility(shown, 1)

    def _say_carried(self, tag, dim, old, now, lost) -> None:
        kind, name = self.field_names.get(tag, ('sizeField', str(tag)))
        if now != old:
            self.ledger.record(
                f'{kind}:{name}/{_WORDS[dim]}s', _words(dim, old),
                _words(dim, now) if now else 'nothing', applied=not lost,
                matched=not lost,
                note='what stands for it in the mesh' if now else
                     'it is not in the mesh')
        if lost:
            what = ('volume control' if kind == 'volumeControl'
                    else 'size field')
            self.warnings.append(
                f'{what} {name!r}: {_words(dim, lost)} '
                f'{agreeing(len(lost), "is", "are")} no longer in the model '
                '(left out of the mesh, or replaced when the boundary layer '
                'was grown), so the size is not used there')

    def name_native_fields(self, built) -> None:
        for name, tag in built['tags'].items():
            self.field_names[int(tag)] = ('nativeField', name)

    # -- node counts and structure ----------------------------------------- #

    def carry_counts(self) -> None:
        """The node counts and structured faces the curve controls set."""
        mesh = self.gmsh.model.mesh
        for old, (new, *_columns) in self.layer_curve_pieces.items():
            row = self.transfinite_curves.pop(old, None)
            if row is not None:
                mesh.setTransfiniteCurve(
                    new, row['nodes'], row['law'],
                    row.get('signed', row['coefficient']))
                self.transfinite_curves[new] = row
        for old in [tag for tag in self.transfinite_surfaces
                    if tag in self.layer_replacements]:
            row = self.transfinite_surfaces.pop(old)
            who = f'curve control {row["control"]!r}'
            faces = self._rebuilt_for(old)
            corners = self._corners_now(row['corners'], faces)
            if len(faces) != 1 or corners is None:
                self._not_structured(who, 2, [old],
                                     f'curveControl:{row["control"]}')
                continue
            mesh.setTransfiniteSurface(
                faces[0], row.get('arrangement', 'Left'), corners)
            self.transfinite_surfaces[faces[0]] = dict(row, corners=corners)
        for old in [tag for tag in self.transfinite_volumes
                    if tag in self.volume_replacements]:
            row = self.transfinite_volumes.pop(old)
            self._not_structured(f'volume control {row["control"]!r}', 3,
                                 [old], f'volumeControl:{row["control"]}')

    def carry_structure(self) -> None:
        """The rows of the Structure page (``structure_v1``)."""
        ops = [op for op in self.intent.get('structure') or ()
               if op.get('enabled', True)]
        again = []
        for op in ops:
            who, dim = f'structure {op["name"]!r}', int(op['dim'])
            key = f'structure:{op["name"]}'
            tags = [int(tag) for tag in op['tags']]
            if dim == 2 and not tags:
                tags = sorted(self.layer_replacements)
            if op['kind'] == 'transfiniteCurve':
                new = [self.layer_curve_pieces[tag][0] for tag in tags
                       if tag in self.layer_curve_pieces]
                if new:
                    again.append(dict(op, tags=new))
                continue
            if dim == 3:
                gone = sorted(set(tags or self.volume_replacements)
                              & set(self.volume_replacements))
                if gone:
                    self._not_structured(who, 3, gone, key)
                continue
            for tag in tags:
                if tag not in self.layer_replacements:
                    continue
                faces = self._rebuilt_for(tag)
                corners = self._corners_now(op.get('corners') or (), faces)
                if len(faces) != 1 or corners is None:
                    self._not_structured(who, 2, [tag], key)
                else:
                    again.append(dict(op, tags=faces, corners=corners))
        if again:
            try:
                done = structure_v1.apply(
                    self.gmsh, again, skip_curves=list(
                        self.transfinite_curves))
            except structure_v1.BuildError as error:
                raise MeshFailure(str(error)) from error
            self.transfinite_curves.update(done.get('curves') or {})

    def structure_now(self, ops) -> list:
        """*ops* with the entities that stand for theirs, to measure the mesh
        by; without the volumes the layers took apart."""
        if not self.entities_before_layers:
            return list(ops)
        out = []
        for op in ops:
            dim, tags = int(op['dim']), [int(tag) for tag in op['tags']]
            if dim == 3:
                tags = [tag for tag in tags or sorted(
                    self.entities_before_layers[3])
                    if tag not in self.volume_replacements]
            elif op['kind'] == 'transfiniteCurve':
                tags = [self.layer_curve_pieces.get(tag, [tag])[0]
                        for tag in tags]
            elif dim == 2:
                tags = [now for tag in tags for now in (
                    self._rebuilt_for(tag)
                    if tag in self.layer_replacements else [tag])]
            if tags:
                out.append(dict(op, tags=tags))
        return out

    def _rebuilt_for(self, tag) -> list:
        return sorted({int(face) for face in self.layer_replacements[tag]}
                      & self.layer_rebuilt_faces)

    def _corners_now(self, corners, faces):
        """The points of the rebuilt face that stand for *corners*; ``None``
        when one has none."""
        if not corners:
            return []
        model = self.gmsh.model
        points = {int(tag) for face in faces for _dim, tag in
                  model.getBoundary([(2, face)], recursive=True)}
        out = []
        for corner in corners:
            corner = int(corner)
            near = {*self.layer_point_pieces.get(corner, ()), corner}
            if not near & points:
                # the far end of the layer column that stands on it
                near = {abs(int(tag))
                        for curve in model.getAdjacencies(0, corner)[0]
                        for _dim, tag in model.getBoundary(
                            [(1, int(curve))], oriented=False)}
            found = sorted(near & points)
            if len(found) != 1:
                return None
            out.append(found[0])
        return out

    def _not_structured(self, who, dim, tags, key) -> None:
        one = len(tags) == 1
        self.ledger.record(f'{key}/afterLayers', _words(dim, tags),
                           'not structured', applied=False,
                           note='boundary layers are grown there')
        self.warnings.append(
            f'{who}: {_words(dim, tags)} {agreeing(len(tags), "is", "are")} '
            'not structured, because '
            + (f'boundary layers are grown in {"it" if one else "them"}, '
               'with tetrahedra between them. Grow no layers on its walls'
               if dim == 3 else
               f'the boundary layer changed {"its" if one else "their"} '
               'outline. Grow no layer on the walls around it')
            + ', or turn this control off')

    # -- the per-entity controls ------------------------------------------ #

    def carry_entity_controls_over_layers(self):
        """DP-7105. The entity controls, after the boundary layer.

        The layer step deletes every patch that grows no layer and closes the
        core with a face rebuilt in its place, so a control set on the patch
        (smoothing, a surface algorithm, recombination, reverse, compound)
        was lost with it and the mesh came out as if the row were not there.
        Those controls are set again on the rebuilt face, and a Reverse or
        Compound on a surface the layer grows from is refused in words.
        """
        ops = [o for o in (self.intent.get('entityControls') or [])
               if o.get('enabled', True)]
        bases = getattr(self, 'layer_bases', None) or ()
        if not ops or not ((self.intent.get('layers') or {}).get('enabled')):
            return
        try:
            result = entity_controls_v1.carry_over_layers(
                self.gmsh, ops, getattr(self, 'layer_replacements', {}),
                getattr(self, 'layer_rebuilt_faces', ()), bases,
                {old: pieces[0] for old, pieces
                 in self.layer_curve_pieces.items()})
        except entity_controls_v1.BuildError as error:
            raise MeshFailure(str(error)) from error
        for name, old, new in result['carried']:
            self.ledger.record(f'entityControl:{name}/afterLayers',
                               old, new,
                               note='set again on what the boundary layer '
                                    'rebuilt in its place')
        for name, lost in result['dropped']:
            self.warnings.append(
                f'entity control {name!r}: surface '
                + names_text(str(t) for t in lost) + ' was replaced when '
                'the boundary layer was grown and no rebuilt face stands for '
                'it, so the control does not act on the mesh')
        stats = self.statistics.setdefault('entityControls', {})
        stats['carriedOverLayers'] = len(result['carried'])
        stats['droppedByLayers'] = len(result['dropped'])
