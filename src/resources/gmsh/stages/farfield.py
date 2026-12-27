"""The generated farfield (Plan 48 RR, DP-4009).

Moved out of ``runner_v1.py``; the batch run and the resident session wrap
the bodies in a box, sphere or cylinder with these functions."""
from __future__ import annotations

import math

import os as _os
import sys as _sys

_HERE = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _HERE not in _sys.path:
    _sys.path.insert(0, _HERE)

from quantities import agreeing, count_text, names_text
import farfield_primitives

from .common import (MeshFailure, _successors_of, _cavities)
from . import face_history


#: DP-8364. A run asked for an outer domain never ends as a mesh without one.
NO_OUTER_DOMAIN = (
    'the mesh is not the outer domain that was asked for: it has no far-field '
    'boundary round the model. Open Outer domain... on the Geometry step, '
    'check it and run again, or turn it off to mesh the inside of the model.')

OTHER_KERNEL = (
    'no outer domain was made: it is cut round the model by OpenCASCADE, and '
    'Build solid made this model with the built-in kernel. Build it with '
    'OpenCASCADE, or turn the outer domain off.')


def note_cavity_surfaces(warnings, at, names) -> None:
    """DP-9313: add the surfaces of the discarded cavity to its warning."""
    if not names or len(warnings) <= at:
        return
    shown = ', '.join(names[:6])
    if len(names) > 6:
        shown += f' and {len(names) - 6} more'
    warnings[at] += (f'. Its surfaces ({shown}) get no patch for that reason; '
                     'set Sealed cavities to Keep to mesh it')


class FarfieldStage:
    def build_farfield(self):
        """Wrap the imported solids in a box, sphere or cylinder; cut them out.

        Plan 30 WP12, section 4.1. The assembly fixtures ship a
        ``_farfield.stl`` beside every model because nothing in the product
        could make one, so an external-flow case needed a file authored
        elsewhere. This builds the same thing from the geometry that is
        already loaded: a box ``padding`` bounding-box diagonals larger on
        every side, with the bodies subtracted, leaving one fluid volume whose
        inner boundary is the bodies.

        Returns True when the model changed, because every tag the caller is
        holding is then stale.

        Two things have to survive the cut. The body faces come back with new
        tags, so each is matched to the face it replaced by centre of mass and
        area and recorded in ``surface_origin`` -- the same mechanism a
        classified STL import uses, which is why the scopes and the patch
        names still resolve afterwards. The six new faces are named here,
        because nothing prepared them: ``far_field_xMin`` and its five
        siblings, spelled so the publisher's category rule reads them as a far
        field rather than defaulting them to walls.

        Plan 37 UF13. The primitive may also be a sphere or a cylinder, from
        the shared farfield specification (``farfield_primitives``). It is
        resolved against the bounds the CAD kernel reports and refused --
        before anything is added to the model -- when it does not contain
        every body with clearance. Its faces are named by where they are: a
        boolean renumbers every face, so the sphere's one face is
        ``far_field`` and the cylinder's are ``far_field_side``,
        ``far_field_inlet`` and ``far_field_outlet``, the caps ordered along
        the axis. The box is built, classified and named exactly as before.
        """
        farfield = self.intent.get('farfield') or {}
        if not farfield.get('enabled'):
            return False
        gmsh = self.gmsh
        padding = float(farfield.get('padding', 2.0) or 0.0)
        shape = str(farfield.get('shape') or farfield_primitives.BOX
                    ).strip().lower()
        if self.tessellated:
            reason = (f'a farfield {shape} is cut out of the imported solids '
                      'by the CAD kernel, and a tessellated import has no '
                      'solid to cut; supply the geometry as STEP, or supply '
                      'the farfield as a surface of its own')
            self.warnings.append(f'no farfield {shape} was built: {reason}')
            self.ledger.record('gmsh/farfield/enabled', True, False,
                               applied=False, note=reason)
            return False

        bodies = gmsh.model.getEntities(3)
        before = gmsh.model.getBoundingBox(-1, -1)
        diagonal = math.dist(before[0:3], before[3:6])
        if farfield_primitives.each_side(farfield):
            # DP-9111. A side at distance 0 lies on the bodies, not beside.
            before = farfield_primitives.on_the_model(before, [
                gmsh.model.getValue(0, tag, [])
                for _dim, tag in gmsh.model.getEntities(0)])
        try:
            primitive = farfield_primitives.resolve(farfield, before)
        except farfield_primitives.FarfieldError as error:
            # Refused before the model is touched: nothing was added, and
            # the imported solids are exactly as they were read.
            raise MeshFailure(f'no farfield {shape} was built: {error}'
                              ) from error
        sides = primitive.get('sides') or {}
        taken = sorted({row['name'] for row in sides.values()}
                       & {self.surface_patch_name(tag)[0]
                          for _dim, tag in gmsh.model.getEntities(2)})
        if taken:
            raise MeshFailure(
                f'the outer domain has a side called {names_text(taken)}, '
                'and so has the model; give the side another name')
        self.stand_on_sides(primitive, bodies)
        signatures = {tag: self.surface_signature(tag)
                      for _dim, tag in gmsh.model.getEntities(2)}
        # DP-9313. Read before the cut moves the tags.
        names_before = {tag: self.surface_patch_name(tag)
                        for tag in signatures}

        tool = self.add_farfield_primitive(primitive)
        # Plan 50 IP29 (DP-6324). The body faces' children, read from the
        # kernel's map; ``None`` when the plain cut was used.
        mapped, history_note = None, ''
        if face_history.FACE_HISTORY_BOOLEANS:
            mapped, history_note = self.cut_with_face_history(
                tool, bodies, shape)
        if mapped is None:
            try:
                gmsh.model.occ.cut([(3, tool)], list(bodies),
                                   removeObject=True, removeTool=True)
                gmsh.model.occ.synchronize()
            except Exception as error:
                raise MeshFailure(
                    f'the farfield {shape} could not be cut against the '
                    f'geometry: {error}') from error
        volumes = gmsh.model.getEntities(3)
        if not volumes:
            raise MeshFailure(
                f'cutting the farfield {shape} against '
                f'{count_text(len(bodies), "solid")} left no volume at all; '
                f'the {shape} was consumed by the cut, '
                'which happens when a solid is larger than the farfield '
                'allows for')
        if shape == farfield_primitives.BOX:
            origin, span = primitive['origin'], primitive['span']
            domain, sealed = self.classify_cut_volumes(
                volumes, origin, span, diagonal, sides)
        else:
            domain, sealed = self.classify_cut_volumes_by(
                volumes,
                lambda face: self.primitive_face_name(primitive, face)
                is not None)
        if not domain:
            side, remedy = (('a side', 'increase the padding')
                            if shape == farfield_primitives.BOX
                            else ('a face', f'enlarge the {shape}'))
            raise MeshFailure(
                f'cutting the farfield {shape} against '
                f'{count_text(len(bodies), "solid")} left '
                f'{count_text(len(volumes), "volume")}, none of them bounded '
                f'by {side} of the generated {shape}, so none of them is the '
                f'external domain. A solid reaching outside the farfield is '
                f'the usual cause; {remedy} or supply the domain as its own '
                'surface.')
        if len(domain) > 1:
            raise MeshFailure(
                f'cutting the farfield {shape} against '
                f'{count_text(len(bodies), "solid")} '
                f'split the external domain into {len(domain)} separate '
                f'volumes, each touching the generated {shape}. Meshing one '
                'of them would silently drop the rest of the flow region, so '
                'the run stops here: the usual cause is a solid that spans '
                f'the {shape}, or overlapping and open solids.')
        sealed_policy = str((self.intent.get('farfield') or {}).get(
            'sealedCavities', 'discard') or 'discard').strip().lower()
        said = len(self.warnings)
        cavity_faces = []
        if sealed_policy == 'discard':
            cavity_faces = [
                (abs(int(face)), self.surface_signature(abs(int(face))))
                for _mass, volume in sealed for _d, face
                in gmsh.model.getBoundary([(3, int(volume))], oriented=False)]
        volumes = self.apply_cavity_policy(domain, sealed, sealed_policy)

        # The body faces, matched back to the tags their names are keyed on.
        # Plan 50 IP29 (DP-6324): by the cut's own map where it has one (a
        # face split in two gives its name to both halves), by centre and
        # area where it does not.
        self.import_surface_tags = list(signatures)
        parents = {}
        for parent, children in sorted((mapped or {}).items()):
            for child in children:
                parents.setdefault(child, parent)
        inherited, box_faces = 0, []
        by_map = by_fallback = 0
        for _dim, tag in gmsh.model.getEntities(2):
            centre, area = self.surface_signature(tag)
            source = parents.get(int(tag))
            if sides and farfield_primitives.classify_point(
                    primitive, centre, max(diagonal, 1e-9) * 1e-6):
                # What is left on a side is the side: a face of a body there
                # went with the body.
                source = None
            elif source is not None:
                by_map += 1
            else:
                source = self.matching_surface(centre, area, signatures,
                                               diagonal)
                if source is not None:
                    by_fallback += 1
            if source is None:
                box_faces.append((tag, centre))
            else:
                self.surface_origin[tag] = source
                inherited += 1
        # DP-9313. The surfaces only the discarded cavity had get no patch
        # because of that setting; they are named there, not one by one.
        cavity = set()
        for tag, (centre, area) in cavity_faces:
            source = parents.get(tag)
            if source is None:
                source = self.matching_surface(centre, area, signatures,
                                               diagonal)
            if source is not None and names_before[source][1]:
                cavity.add(names_before[source][0])
        kept = {names_before[source][0]
                for source in self.surface_origin.values()
                if source in names_before}
        self.cavity_names = cavity - kept
        note_cavity_surfaces(self.warnings, said, sorted(self.cavity_names))
        face_history.record(
            self.statistics, 'farfield-cut', by_map=by_map,
            by_fallback=by_fallback, unmatched=len(box_faces),
            map_used=mapped is not None, note=history_note)
        # C31-04. The cut is a topology change of the strongest kind: the body
        # faces survive under new tags and every imported *volume* is consumed
        # -- the one volume that remains is the fluid around the bodies, which
        # no imported source owns. Following the surfaces and emptying the
        # volumes is what makes a region-scoped control on a cut-away body a
        # refusal instead of a size silently applied to the fluid domain.
        self.retarget_entities('farfield-cut',
                               _successors_of(self.surface_origin))
        self.retarget_entities('farfield-cut', {}, dimensions=(3,))
        if shape == farfield_primitives.BOX:
            self.name_farfield_faces(
                box_faces, origin, span, diagonal,
                farfield_primitives.outer_names(primitive))
        else:
            self.name_primitive_faces(box_faces, primitive)

        self.record_farfield(primitive, bodies, padding)
        self.statistics['farfield'] = {
            'shape': shape,
            # Only the box reads a padding; a sphere or a cylinder is sized by
            # its radius and length, which ``primitive`` carries.
            'padding': primitive.get('padding'),
            'standoff': primitive.get('standoff'),
            'primitive': {key: value for key, value in primitive.items()
                          if key not in ('shape',)},
            'primitiveVolume': primitive['volume'],
            'clearance': primitive['clearance'],
            'boundingBox': list(gmsh.model.getBoundingBox(-1, -1)),
            'bodies': len(bodies),
            'domainVolumes': len(domain),
            'domainVolume': sum(float(gmsh.model.occ.getMass(3, int(tag)))
                                for _dim, tag in volumes),
            'domainIdentifiedBy': (
                'faces lying on a side of the generated box'
                if shape == farfield_primitives.BOX
                else f'faces lying on the generated {shape}'),
            'sealedCavities': len(sealed),
            'sealedCavityPolicy': sealed_policy,
            'sealedCavityVolumes': [round(mass, 12) for mass, _tag in sealed],
            'volumes': len(volumes),
            'bodyFaces': inherited,
            'boxFaces': len(box_faces),
            'primitiveFaces': len(box_faces),
            'patches': sorted(self.generated_names.values()),
        }
        if shape != farfield_primitives.BOX:
            # ``boxFaces`` is the box's own count, kept for the readers of the
            # box statistics; a sphere or a cylinder has no box faces, so it
            # reports ``primitiveFaces`` alone. The box keeps both keys, in
            # the same order, so its statistics are unchanged.
            del self.statistics['farfield']['boxFaces']
        detail = ({'standoff_m': round(primitive['standoff'], 6)}
                  if 'standoff' in primitive
                  else {'clearance_m': round(primitive['clearance'], 6)})
        self.reporter.emit(
            'progress', 'import', 0.12,
            f'built a farfield {shape} around '
            f'{count_text(len(bodies), "solid")}', detail)
        return True

    # -- round a model made with Build geometry (DP-8364) ------------------ #

    def _outer_domain_asked(self) -> bool:
        return bool((self.intent.get('farfield') or {}).get('enabled')
                    and not self.planar and not self.tessellated)

    def domain_round_build(self) -> bool:
        """DP-8364. Cut the outer domain round the model the build steps left.

        The domain was cut out of what was imported, before the build was
        played: of a model made only with Build solid that is the throw-away
        solid it starts from, so the mesh was the inside of the built box, and
        the run said six far-field patches it did not have. The job says when
        there is a build (``domain_after_build``). The names, the scopes and
        the groups the build gave go with the faces of the bodies.
        """
        if not (self.job.get('domain_after_build')
                and self._outer_domain_asked()):
            return False
        gmsh = self.gmsh
        bodies = {int(tag) for _dim, tag in gmsh.model.getEntities(3)}
        if not bodies:
            raise MeshFailure(
                'no outer domain was made: it is the space round solid '
                'bodies, and the model Build solid made has none. Build a '
                'solid, or turn the outer domain off.')
        if not bodies <= {int(tag) for _dim, tag
                          in gmsh.model.occ.getEntities(3)}:
            raise MeshFailure(OTHER_KERNEL)
        before = self.build_snapshot()
        imported = (self.build_imported_names if self.geometry_built
                    else before['surfaces'])
        self.geometry_built = True
        self.take_build_groups()
        held = {}
        for (dim, tag), group in self.build_group_tags.items():
            if dim == 2:
                held.setdefault((group, self.build_group_names[(dim, tag)]),
                                []).append(tag)
        generated, self.generated_names = self.generated_names, {}
        self.surface_origin = {}
        if not self.build_farfield():
            self.generated_names = generated
            return False
        parts = _successors_of(self.surface_origin)
        # what the numbers of a built model mean is in the tables below
        self.surface_origin = {}

        def carry(table):
            out = {}
            for tag, name in table.items():
                for now in parts.get(int(tag), ()):
                    out.setdefault(int(now), name)
            return out

        cut_out = sorted(set(self.window_volume_names.values()))
        self.build_imported_names = carry(imported)
        self.build_surface_names = carry(before['surfaces'])
        for name in ('window_surface_names', 'entity_surface_names',
                     'merged_surface_names'):
            setattr(self, name, carry(getattr(self, name)))
        self.generated_names = {**carry(generated), **self.generated_names}
        self.build_volume_names, self.window_volume_names = {}, {}
        self.entity_volume_names = {}
        groups = [(int(dim), int(group)) for dim, group
                  in gmsh.model.getPhysicalGroups() if int(dim) in (2, 3)]
        if groups:
            gmsh.model.removePhysicalGroups(groups)
        for (group, name), tags in held.items():
            members = sorted({now for tag in tags
                              for now in parts.get(tag, ())})
            if members:
                gmsh.model.addPhysicalGroup(2, members, tag=group, name=name)
        self.take_build_groups()
        self.build_dropped_scopes = sorted(
            set(self.build_dropped_scopes)
            | set(self._follow_scopes({2: parts, 3: {}})))
        gone = sorted(set(before['surfaces'].values())
                      - set(self.build_surface_names.values()))
        if gone:
            self.warnings.append(
                'Not in this mesh: %s. The surfaces of that name lie between '
                'two bodies, and the outer domain is the space round them.'
                % names_text(gone))
        if cut_out:
            self.warnings.append(
                'Not in this mesh: the volume groups %s. The mesh is the '
                'outer domain round the bodies, and the bodies are cut out '
                'of it.' % names_text(cut_out))
        record = self.statistics.get('import')
        if isinstance(record, dict):
            box = list(gmsh.model.getBoundingBox(-1, -1))
            record.update(
                volumes=len(gmsh.model.getEntities(3)),
                surfaces=len(gmsh.model.getEntities(2)),
                boundingBox=box, diagonal=math.dist(box[0:3], box[3:6]))
        return True

    def require_far_field(self, boundary) -> None:
        """DP-8364. A mesh asked for round the model has the far field for a
        boundary, or it is another mesh: refused, whatever way it was lost."""
        if self._outer_domain_asked() and not (
                {int(tag) for tag in boundary}
                & {int(tag) for tag in self.generated_names}):
            raise MeshFailure(NO_OUTER_DOMAIN)

    def require_outer_domain(self) -> None:
        """DP-8364. The finished mesh fills the outer domain. One that has
        the volume of the bodies is the mesh of the bodies: refused."""
        if not self._outer_domain_asked():
            return
        record = self.statistics.get('farfield') or {}
        whole = float(record.get('primitiveVolume') or 0.0)
        domain = float(record.get('domainVolume') or 0.0)
        got = float((self.statistics.get('mesh') or {}).get('volume') or 0.0)
        # a coarse mesh of a round domain is smaller than the domain
        if got <= 0.0 or domain <= 0.0 or (
                abs(got - domain) > 0.25 * domain
                and abs(got - (whole - domain)) < abs(got - domain)):
            raise MeshFailure(NO_OUTER_DOMAIN)

    def add_farfield_primitive(self, primitive):
        """Add the resolved primitive to the OCC model; return its tag."""
        occ = self.gmsh.model.occ
        shape = primitive['shape']
        if shape == farfield_primitives.BOX:
            return occ.addBox(*primitive['origin'], *primitive['span'])
        if shape == farfield_primitives.SPHERE:
            return occ.addSphere(*primitive['centre'], primitive['radius'])
        length = primitive['length']
        return occ.addCylinder(*primitive['base'],
                               *(item * length for item in primitive['axis']),
                               primitive['radius'])

    def record_farfield(self, primitive, bodies, padding):
        """The ledger lines: what was asked for and what was built."""
        shape = primitive['shape']
        solids = count_text(len(bodies), 'solid')
        farfield = self.intent.get('farfield') or {}
        if primitive.get('sides'):
            self.ledger.record('gmsh/farfield/enabled', True, True,
                               note=f'{solids} cut out of a box with a '
                                    'distance for each side')
            self.ledger.record('gmsh/farfield/eachSide', True, True)
            asked = farfield.get('sides') or {}
            for label, row in primitive['sides'].items():
                path = f'gmsh/farfield/sides/{label}'
                mine = dict(asked.get(label) or {})
                self.ledger.record(
                    f'{path}/distance', mine.get('distance'),
                    row['distance'], note='m from the model')
                self.ledger.record(f'{path}/name', mine.get('name') or '',
                                   row['name'])
                self.ledger.record(f'{path}/type', mine.get('type')
                                   or row['type'], row['type'])
            self.ledger.record('gmsh/farfield/shape', shape, shape)
            return
        if shape == farfield_primitives.BOX:
            standoff = primitive['standoff']
            self.ledger.record('gmsh/farfield/enabled', True, True,
                               note=f'{solids} cut out '
                                    f'of a box {padding:g} '
                                    f'{agreeing(padding, "diagonal")} larger '
                                    'on each side')
            self.ledger.record('gmsh/farfield/padding', padding, padding,
                               note=f'{standoff:.6g} m on each side')
        else:
            self.ledger.record('gmsh/farfield/enabled', True, True,
                               note=f'{solids} cut out of a {shape} of '
                                    f'{primitive["volume"]:.6g} m³, '
                                    f'{primitive["clearance"]:.6g} m clear '
                                    'of the geometry')
            self.ledger.record('gmsh/farfield/radius', primitive['radius'],
                               primitive['radius'], note='m')
        self.ledger.record('gmsh/farfield/shape', shape, shape)
        mode = str(farfield.get('centreMode') or 'auto')
        self.ledger.record('gmsh/farfield/centreMode', mode, mode,
                           note=('the bounding-box centre' if mode == 'auto'
                                 else 'as authored'))
        if shape == farfield_primitives.CYLINDER:
            self.ledger.record('gmsh/farfield/length', primitive['length'],
                               primitive['length'], note='m')
            self.ledger.record('gmsh/farfield/axis', farfield.get('axis'),
                               [round(item, 12) for item in primitive['axis']],
                               note='normalised to a unit direction')

    def face_point(self, tag):
        """A point on surface ``tag`` itself.

        The centre of mass of a curved face lies off it -- a sphere's is its
        centre -- so the face is sampled at the middle of its own
        parametrisation instead. Falls back to the centre of mass where the
        kernel cannot say.
        """
        gmsh = self.gmsh
        try:
            low, high = gmsh.model.getParametrizationBounds(2, int(tag))
            middle = [(float(low[index]) + float(high[index])) / 2.0
                      for index in range(2)]
            point = gmsh.model.getValue(2, int(tag), middle)
            if len(point) >= 3:
                return tuple(float(item) for item in point[:3])
        except Exception:                                    # noqa: BLE001
            pass
        return tuple(gmsh.model.occ.getCenterOfMass(2, int(tag)))

    def primitive_face_name(self, primitive, tag):
        """The outer patch face ``tag`` is on, or ``None`` for a body face."""
        return farfield_primitives.classify_point(primitive,
                                                  self.face_point(tag))

    def classify_cut_volumes_by(self, volumes, on_primitive):
        """``classify_cut_volumes`` for a sphere or a cylinder.

        The same rule: the external domain is the volume the primitive
        bounds, and a volume bounded only by body faces is sealed inside the
        geometry. Returns ``(domain, sealed)``, each a list of ``(mass, tag)``.
        """
        domain, sealed = [], []
        for _dim, tag in volumes:
            faces = [int(face) for _face_dim, face
                     in self.gmsh.model.getBoundary([(3, int(tag))],
                                                    oriented=False)]
            entry = (float(self.gmsh.model.occ.getMass(3, int(tag))), int(tag))
            (domain if any(on_primitive(abs(face)) for face in faces)
             else sealed).append(entry)
        return domain, sealed

    def name_primitive_faces(self, faces, primitive):
        """Name the sphere's or cylinder's faces by where each one lies."""
        for tag, _centre in faces:
            name = self.primitive_face_name(primitive, tag)
            if name is not None:
                self.generated_names[int(tag)] = name
                continue
            self.warnings.append(
                f'surface {tag} appeared during the farfield cut and lies '
                f'on no face of the {primitive["shape"]}; it publishes '
                'unnamed')

    def stand_on_sides(self, primitive, bodies) -> None:
        """Look at what lies on the sides at distance 0 (DP-9111).

        The faces there are not in the flow, and their names are kept so
        that no one looks for them in the mesh. A body that only touches such
        a side with a round face -- a ball on the floor -- leaves a gap that
        closes to nothing: MEASURED (Gmsh 4.15.2), no volume mesh comes out.
        """
        sides = primitive.get('sides')
        if not sides:
            return
        model = self.gmsh.model
        reach = farfield_primitives.tolerance(primitive)
        named = {tag: self.surface_patch_name(tag)[0]
                 for _dim, tag in model.getEntities(2)}
        flat, touching = set(), []
        for (axis, value), label in zip(
                farfield_primitives.planes(primitive),
                farfield_primitives.SIDES):
            if sides[label]['distance'] > reach:
                continue
            for body in bodies:
                faces = [abs(int(tag)) for _dim, tag in model.getBoundary(
                    [body], combined=False, oriented=False)]
                near = {}
                for tag in faces:
                    box = model.getBoundingBox(2, tag)
                    near[tag] = [abs(box[axis] - value),
                                 abs(box[axis + 3] - value)]
                lying = {tag for tag, gaps in near.items()
                         if max(gaps) <= reach}
                flat |= lying
                if not lying and any(
                        min(gaps) <= reach
                        and self._rounds_onto(tag, axis, value, reach)
                        for tag, gaps in near.items()):
                    touching.append(label)
        if touching:
            title = farfield_primitives.side_title(touching[0])
            raise MeshFailure(
                f'the model touches side {title} of the outer domain with a '
                'round surface only, and the gap beside it closes to '
                'nothing, so no cells fit there. Give that side a distance '
                'above 0, or give the model a flat base')
        self.walls_on_a_side = (
            {named[tag] for tag in flat if tag in named}
            - {name for tag, name in named.items() if tag not in flat})

    def _rounds_onto(self, tag, axis, value, reach) -> bool:
        """Whether face *tag* meets the plane tangentially."""
        model = self.gmsh.model
        if model.getType(2, tag) == 'Plane':
            return False
        box = model.getBoundingBox(2, tag)
        point = [(box[at] + box[at + 3]) / 2.0 for at in range(3)]
        for _step in range(8):
            point[axis] = value
            point = list(model.getClosestPoint(2, tag, point)[0])
        if abs(point[axis] - value) > 10 * reach:
            return False
        normal = model.getNormal(tag, model.getParametrization(
            2, tag, point))
        return abs(normal[axis]) > 0.99

    def classify_cut_volumes(self, volumes, origin, span, diagonal,
                             sides=None):
        """Split what the cut left into the external domain and the cavities.

        Plan 31 CP-08 item 7: "never silently assume the largest remaining
        volume is the user's intended domain". This used to sort the volumes
        by mass and call the biggest one the domain, which is right on every
        fixture here and right for the wrong reason -- it is a guess that
        happens to hold while the box contains everything. Touching the
        generated box is not a guess: the external domain is the volume the
        box bounds, and a volume bounded only by body faces is enclosed by
        the geometry.

        MEASURED on all six assembly fixtures at padding 1.5. Every one is a
        solid with internal voids, and every cut left exactly two volumes:
        the domain, with 12 faces of which 6 lie on the box and 6 are
        inherited body faces, and one sealed pocket whose faces are all
        inherited -- 126 on the finned heat sink, 147 on the lattice bracket,
        79 on the tube bundle, 111 on the turbine cascade, 34 on the
        centrifugal impeller. The drone quadcopter left six volumes: the
        domain, four three-faced pockets of 1.85e-06 m^3 and one of
        4.02e-04 m^3. The mass order and this classification agree on all six
        -- which is the point of measuring rather than assuming, because the
        case they disagree on is a domain the cut has split in two, and there
        the mass rule discards half the flow region without a word.

        Returns ``(domain, sealed)``, each a list of ``(mass, tag)``.

        DP-9111. A side at distance 0 lies on the bodies (a ground), so a room
        that is open at its feet touches it and is still closed off from the
        flow: only the *sides* that stand off the model tell the domain.
        """
        tolerance = max(diagonal, 1e-9) * 1e-6
        planes = farfield_primitives.planes({'origin': origin, 'span': span})
        if sides:
            planes = [plane for plane, label in zip(
                planes, farfield_primitives.SIDES)
                if sides[label]['distance'] > tolerance]

        def on_the_box(face):
            centre, _area = self.surface_signature(face)
            return any(abs(centre[axis] - coordinate) <= tolerance
                       for axis, coordinate in planes)

        domain, sealed = [], []
        for _dim, tag in volumes:
            faces = [int(face) for _face_dim, face
                     in self.gmsh.model.getBoundary([(3, int(tag))],
                                                    oriented=False)]
            entry = (float(self.gmsh.model.occ.getMass(3, int(tag))), int(tag))
            (domain if any(on_the_box(abs(face)) for face in faces)
             else sealed).append(entry)
        return domain, sealed

    def apply_cavity_policy(self, domain, sealed, policy):
        """Do what the case says about sealed cavities, and say it was done.

        Three answers, because a sealed pocket inside the geometry is a real
        region and which of the three is right is the user's question, not
        this runner's: ``discard`` meshes the external domain alone,
        ``keep`` meshes the pockets too as separate regions, and ``refuse``
        stops so the geometry can be looked at. Discarding stays the default
        -- an external-flow case that meshes an unreachable pocket hands the
        solver a disconnected region -- but it is now a recorded decision
        with an alternative, not the only thing the product can do.
        """
        self.ledger.record('gmsh/farfield/sealedCavities', policy, policy,
                           note=f'{_cavities(len(sealed))} found')
        if not sealed:
            return self.gmsh.model.getEntities(3)
        sizes = ', '.join(f'{mass:.3g} m³' for mass, _tag in sealed)
        if policy == 'refuse':
            raise MeshFailure(
                f'{_cavities(len(sealed))} inside the geometry '
                f'{agreeing(len(sealed), "was", "were")} '
                f'left by the farfield cut ({sizes}), and this case asks to '
                'be told rather than have them decided. External flow does '
                'not reach them. Choose to discard them to mesh the outside '
                'only, or to keep them to mesh them as separate regions.')
        if policy == 'keep':
            self.warnings.append(
                f'{_cavities(len(sealed))} inside the geometry '
                f'{agreeing(len(sealed), "was", "were")} '
                'left by the farfield cut and kept, as this case asks: they '
                'mesh as regions disconnected from the external domain, so '
                f'the mesh has {len(domain) + len(sealed)} volumes. Their '
                f'volumes are {sizes}')
            self.ledger.record('gmsh/farfield/enabled.cavities',
                               len(sealed), len(sealed),
                               note='sealed internal cavities kept')
            return self.gmsh.model.getEntities(3)
        for _mass, tag in sealed:
            self.gmsh.model.occ.remove([(3, tag)], recursive=True)
        self.gmsh.model.occ.synchronize()
        self.warnings.append(
            f'{_cavities(len(sealed))} inside the geometry '
            f'{agreeing(len(sealed), "was", "were")} '
            'left by the farfield cut and discarded: external flow does not '
            'reach them, and meshing them would produce a second, '
            f'disconnected region. Their volumes were {sizes}')
        self.ledger.record('gmsh/farfield/enabled.cavities',
                           len(sealed), len(sealed),
                           note='sealed internal cavities discarded')
        return self.gmsh.model.getEntities(3)

    def cut_with_face_history(self, tool, bodies, shape):
        """Cut *bodies* out of the primitive *tool*, following the faces.

        Plan 50 IP29 (DP-6324). A fragment of the primitive with the bodies
        and the bodies' own faces, then every piece inside a body removed:
        the volume ``occ.cut`` leaves, with ``{body face: [faces it became]}``
        from the kernel's map. Returns ``(map, '')``, or ``(None, why)`` when
        the fragment itself was refused, leaving the model untouched for the
        plain cut.
        """
        gmsh = self.gmsh
        bodies = [(3, int(tag)) for _dim, tag in bodies]
        try:
            faces = face_history.boundary_faces(gmsh, bodies)
            inputs = [(3, int(tool))] + bodies + [(2, f) for f in faces]
            _out, out_map = gmsh.model.occ.fragment(inputs[:1], inputs[1:])
        except Exception as error:                       # noqa: BLE001
            return None, (f'the face-following fragment was refused '
                          f'({error}); the plain cut was used and every '
                          'face matched by centre and area')
        try:
            inside = set()
            for (dim, piece), children in zip(inputs, out_map or ()):
                if (int(dim), int(piece)) in bodies:
                    inside.update((3, int(t)) for d, t in children
                                  if int(d) == 3)
            if inside:
                gmsh.model.occ.remove(sorted(inside), recursive=True)
            gmsh.model.occ.synchronize()
        except Exception as error:
            raise MeshFailure(
                f'the farfield {shape} could not be cut against the '
                f'geometry: {error}') from error
        present = {int(t) for _d, t in gmsh.model.getEntities(2)}
        mapped = {}
        for parent, children in face_history.children_by_input(
                out_map, inputs, 2).items():
            kept = [child for child in children if child in present]
            if kept:
                mapped[parent] = kept
        return mapped, ''

    def surface_signature(self, tag):
        """``(centre of mass, area)``: what a face still is after a cut."""
        return (tuple(self.gmsh.model.occ.getCenterOfMass(2, int(tag))),
                float(self.gmsh.model.occ.getMass(2, int(tag))))

    @staticmethod
    def matching_surface(centre, area, signatures, diagonal):
        """The pre-cut face this one came from, or ``None`` if it is new.

        A cut does not move the faces it keeps, so the centre of mass and the
        area are the same to within the kernel's own tolerance. The tolerance
        is scaled by the model so it means the same thing on a 40 mm bracket
        and a 4 m wing.
        """
        tolerance = max(diagonal, 1e-9) * 1e-6
        for source, (source_centre, source_area) in signatures.items():
            if (math.dist(centre, source_centre) <= tolerance
                    and abs(area - source_area)
                    <= max(source_area, 1e-12) * 1e-6):
                return source
        return None

    def name_farfield_faces(self, box_faces, origin, span, diagonal,
                            names=None):
        """Name the six sides of the generated box by the plane each lies on.

        ``far_field_xMin`` rather than ``farfield_xMin``: the publisher reads
        a patch's category out of its name, and ``far_field`` is the category
        it knows. Spelled the other way every side of the domain would publish
        as a wall.
        """
        tolerance = max(diagonal, 1e-9) * 1e-6
        planes = [(axis, coordinate, name) for (axis, coordinate), name in zip(
            farfield_primitives.planes({'origin': origin, 'span': span}),
            names or farfield_primitives.patch_names(farfield_primitives.BOX))]
        for tag, centre in box_faces:
            for axis, coordinate, name in planes:
                if abs(centre[axis] - coordinate) <= tolerance:
                    self.generated_names[int(tag)] = name
                    break
            else:
                # Not on a side of the box: an inner face the match missed.
                # Naming it far field would put a wall on the boundary list.
                self.warnings.append(
                    f'surface {tag} appeared during the farfield cut and lies '
                    'on no side of the box; it publishes unnamed')
