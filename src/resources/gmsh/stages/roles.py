"""Plan 49 SR5. Internal faces and blocking baffles on the Gmsh route.

The job intent's ``surfaceIntent`` (``core/gmsh/surface_roles``) names each
prepared surface whose role is not a plain external boundary. Two roles need
the runner itself:

* ``internalFace`` -- a surface inside one region. A free sheet is embedded
  in the volume holding it (``occ.fragment``), so the volume mesh conforms to
  it; it is given its own physical group, and the publisher turns its faces
  into a face zone (no patch).
* ``blockingBaffle`` -- an impermeable sheet. Embedded the same way, and
  after the volume mesh the Crack plugin duplicates its nodes, so the two
  sides become two boundary patches (MEASURED in SR0 probe 3: 176 nodes
  duplicated, Crack's new group unnamed, so it is named here). The publisher
  types both sides ``wall``.

Region interfaces are the fusion's (``geometry.fuse_contacts``) and periodic
relations the periodic stage's; neither is handled here.
"""
from __future__ import annotations

import math

from . import face_history
from .common import MeshFailure

from quantities import names_text
from sheet_imprint import ImprintError
from sheet_rest import SEAM_CURVE_ANGLE, join_sheets, rim_curve_angle
from shell_topology import bounding_box, point_in_shell

INTERNAL = 'internalFace'
BAFFLE = 'blockingBaffle'


def embed_rows(intent) -> list[dict]:
    """The enabled Embed rows of a job: ``name``, ``dim``, ``tags``, ``into``."""
    rows = []
    for op in intent.get('entityControls') or ():
        if op.get('kind') == 'embed' and op.get('enabled', True):
            params = {name: value for name, value in op['params']}
            rows.append({'name': op['name'], 'dim': int(op['dim']),
                         'tags': [int(tag) for tag in op['tags']],
                         'into': (int(params['in_dim']),
                                  int(params['in_tag']))})
    return rows


def embedded_in_volumes(gmsh) -> bool:
    """Whether a volume of the open model has something embedded in it."""
    read = getattr(getattr(getattr(gmsh, 'model', None), 'mesh', None),
                   'getEmbedded', None)
    return read is not None and any(
        len(read(3, tag)) for _dim, tag in gmsh.model.getEntities(3))


#: The suffix of the second side Crack makes of a baffle.
BAFFLE_SLAVE_SUFFIX = '_slave'
#: DP-6064. How near a sheet's rim must be to a wall, as a fraction of the
#: model's diagonal, to be imprinted on it (unless the geometry tolerance is
#: wider). A single-precision STL coordinate is good to about 1e-7 of itself.
IMPRINT_TOLERANCE = 1e-6


class RolesStage:
    NETGEN_EMBEDDED_NOTE = (
        'the Netgen optimiser was not run: a point, curve or surface is '
        'embedded in a volume of this model, and Gmsh 4.15.2 crashes '
        "optimising such a volume with Netgen. Gmsh's own optimiser ran.")

    def embeds_role_sheets(self) -> bool:
        """Whether the job embeds anything in a volume: an internal face, a
        baffle, or (DP-7814) what an Embed row or the geometry build puts in.
        """
        return bool(any(not surface.get('closesZone') for surface
                        in self.role_surfaces(INTERNAL, BAFFLE))
                    or any(row['into'][0] == 3 for row
                           in embed_rows(getattr(self, 'intent', None) or {}))
                    or embedded_in_volumes(getattr(self, 'gmsh', None)))

    def role_surfaces(self, *roles) -> list[dict]:
        """The valid surfaces of the job's ``surfaceIntent`` with a role in
        *roles*."""
        intent = getattr(self, 'intent', None)
        block = (intent.get('surfaceIntent') or {}) \
            if isinstance(intent, dict) else {}
        return [surface for surface in block.get('surfaces') or ()
                if isinstance(surface, dict)
                and surface.get('role') in roles
                and surface.get('state', 'valid') == 'valid']

    def _volume_holding(self, tag):
        """The one volume whose box holds surface *tag*, or ``None``."""
        occ = self.gmsh.model.occ
        try:
            box = occ.getBoundingBox(2, int(tag))
        except Exception:  # noqa: BLE001 - OCC raises many ways
            return None
        tolerance = 1e-9 * max(1.0, max(abs(value) for value in box))
        holding = []
        for _dim, volume in occ.getEntities(3):
            try:
                outer = occ.getBoundingBox(3, int(volume))
            except Exception:  # noqa: BLE001
                continue
            if all(outer[axis] - tolerance <= box[axis]
                   and box[axis + 3] <= outer[axis + 3] + tolerance
                   for axis in range(3)):
                holding.append(int(volume))
        if len(holding) > 1:
            # DP-7400. Two halves of one duct can both box a sheet; the half
            # its middle lies in is the one that holds it.
            point = self._middle_of(tag)
            holding = [volume for volume in holding if point is not None
                       and self.gmsh.model.isInside(3, volume, point)]
        return holding[0] if len(holding) == 1 else None

    def _middle_of(self, tag):
        """A point of surface *tag* inside its outline, or ``None``."""
        model = self.gmsh.model
        shares = (0.5, 0.3, 0.7, 0.1, 0.9)
        try:
            low, high = model.getParametrizationBounds(2, int(tag))
            for first in shares:
                for second in shares:
                    where = [low[0] + (high[0] - low[0]) * first,
                             low[1] + (high[1] - low[1]) * second]
                    if model.isInside(2, int(tag), where, True):
                        return [float(value) for value in
                                model.getValue(2, int(tag), where)]
        except Exception:  # noqa: BLE001 - a surface with no range
            pass
        return None

    #: DP-7400. The least angle, in degrees, a completed section may make with
    #: a wall it meets: under it the layers have no room beside the section.
    SECTION_WALL_ANGLE = 30.0

    def section_rest(self, sheet, volume, others=()) -> list[int]:
        """The faces that complete free *sheet* to a section of *volume*.

        DP-7400. Layers grow on the walls up to a sheet that crosses its whole
        volume: the volume is then two, and each is carved on its own
        (DP-7731). A flat sheet standing on part of the walls is brought to
        that by cutting the rest of its plane too, with faces that belong to
        no patch and stay inside the region. Empty where it is not needed (no
        layers, a sheet clear of the walls or across the whole volume) or not
        safe (:meth:`_section_is_sound`, or a face that meets one of the
        *others*); the layer stage then refuses the sheet by name.
        """
        if (not (self.intent.get('layers') or {}).get('enabled')
                or self.planar):
            return []
        occ = self.gmsh.model.occ
        outer = occ.getBoundingBox(3, int(volume))
        near = max(math.dist(outer[:3], outer[3:]) * 1e-7, 1e-9)

        def apart(first, second):
            return occ.getDistance(2, int(first), 2, int(second))[0] > near

        made = []
        try:
            middle = self._middle_of(sheet)
            walls = [face for loop in occ.getSurfaceLoops(int(volume))[1]
                     for face in loop]
            if (middle is None or not self.patch_lies_in_a_plane(
                    sheet, occ.getBoundingBox(2, int(sheet)))
                    or all(apart(sheet, face) for face in walls)):
                return []
            normal, _point = self.patch_plane(sheet)
            made = [(2, self._square_through(
                middle, normal, 2.0 * math.dist(outer[:3], outer[3:])))]
            made, _map = occ.intersect(made, [(3, int(volume))],
                                       removeObject=True, removeTool=False)
            made, _map = occ.cut(made, [(2, int(sheet))],
                                 removeObject=True, removeTool=False)
            made = [item for item in made if item[0] == 2]
            away = [item for item in made if apart(item[1], sheet)]
            occ.remove(away, recursive=True)
            made = [item for item in made if item not in away]
            rest = [int(tag) for _dim, tag in made]
            if (rest and all(apart(tag, other)
                             for tag in rest for other in others)
                    and self._section_is_sound(sheet, volume, rest, normal)):
                return rest
        except Exception:  # noqa: BLE001 - OCC raises many ways
            pass
        if made:
            occ.remove(made, recursive=True)
        occ.synchronize()
        return []

    def _square_through(self, middle, normal, half) -> int:
        """A square face through *middle*, *half* the side each way."""
        occ = self.gmsh.model.occ
        size = math.sqrt(sum(value * value for value in normal))
        normal = [value / size for value in normal]
        axis = min(range(3), key=lambda index: abs(normal[index]))
        first = [(index == axis) - normal[axis] * normal[index]
                 for index in range(3)]
        size = math.sqrt(sum(value * value for value in first))
        first = [value / size for value in first]
        second = [normal[(index + 1) % 3] * first[(index + 2) % 3]
                  - normal[(index + 2) % 3] * first[(index + 1) % 3]
                  for index in range(3)]
        corners = [occ.addPoint(*(middle[index] + half * (
            one * first[index] + two * second[index]) for index in range(3)))
            for one, two in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
        lines = [occ.addLine(corners[index], corners[(index + 1) % 4])
                 for index in range(4)]
        return int(occ.addPlaneSurface([occ.addCurveLoop(lines)]))

    def _section_is_sound(self, sheet, volume, rest, normal) -> bool:
        """Would cutting *volume* with *sheet* and *rest* suit the layers?

        Tried on copies, taken away again. The cut has to leave two volumes,
        each closed by one shell, with every face of the section between them.
        Each edge between the sheet and the rest has to be straight and to
        meet the walls square, as the shortened edge the layer leaves is a
        straight line up the layer's column (``rebuild_touching_unextruded``);
        and no wall may graze the section.
        """
        model = self.gmsh.model
        occ = model.occ
        # Copied one dimension at a time: MEASURED (4.15.2), a copy of a
        # volume and faces together answers the volume alone.
        parts = occ.copy([(3, int(volume))]) + occ.copy(
            [(2, int(tag)) for tag in (sheet, *rest)])
        out = list(parts)
        try:
            out, out_map = occ.fragment(parts[:1], parts[1:])
            occ.synchronize()
            halves = [tag for dim, tag in out_map[0] if dim == 3]
            section = {tag for found in out_map[1:] for dim, tag in found
                       if dim == 2}
            faces = []
            for half in halves:
                loops = occ.getSurfaceLoops(half)[1]
                if len(loops) != 1:
                    return False
                faces.append({int(face) for face in loops[0]})
            if len(faces) != 2 or faces[0] & faces[1] != section:
                return False
            walls = (faces[0] | faces[1]) - section
            on_sheet = {tag for dim, tag in out_map[1] if dim == 2}
            grazing = math.cos(math.radians(self.SECTION_WALL_ANGLE))
            for curve in {abs(int(tag)) for face in section
                          for _dim, tag in model.getBoundary(
                              [(2, face)], oriented=False)}:
                met = {int(tag) for tag in model.getAdjacencies(1, curve)[0]}
                if not met & walls:
                    if not self._curve_is_straight(curve) or not (
                            met & on_sheet and met - on_sheet):
                        return False
                    if not self._meets_square(curve, walls):
                        return False
                    continue
                low, high = model.getParametrizationBounds(1, curve)
                for share in (0.1, 0.5, 0.9):
                    where = [low[0] + (high[0] - low[0]) * share]
                    for wall in met & walls:
                        across = model.getNormal(
                            wall, model.reparametrizeOnSurface(
                                1, curve, where, wall))
                        if abs(sum(a * b for a, b
                                   in zip(across, normal))) > grazing:
                            return False
            return True
        finally:
            occ.remove([item for item in out], recursive=True)
            occ.synchronize()

    def _meets_square(self, curve, walls) -> bool:
        """Does straight *curve* stand square on each of *walls* it ends on?"""
        model = self.gmsh.model
        ends = [abs(int(tag)) for _dim, tag in model.getBoundary(
            [(1, int(curve))], oriented=False)]
        spots = [model.getValue(0, tag, []) for tag in ends]
        length = math.dist(*spots) if len(spots) == 2 else 0.0
        if length <= 0.0:
            return False
        along = [(b - a) / length for a, b in zip(*spots)]
        for point, spot in zip(ends, spots):
            for edge in model.getAdjacencies(0, point)[0]:
                for wall in model.getAdjacencies(1, int(edge))[0]:
                    if int(wall) not in walls:
                        continue
                    across = model.getNormal(int(wall), model.getParametrization(
                        2, int(wall), list(spot)))
                    if abs(sum(a * b for a, b in zip(across, along))) \
                            < 1.0 - 1e-3:
                        return False
        return True

    def embed_role_sheets(self):
        """Embed each free internal-face or baffle sheet in its volume.

        A sheet imported beside a solid bounds no volume; meshed as it is,
        the volume mesh ignores it. ``occ.fragment`` of the one volume that
        holds it with the sheet makes the sheet part of that volume's
        topology (SR0 probe 3). A sheet that lies already between two
        volumes, or on one (fragmented by the fusion), is left alone.
        """
        surfaces = self.role_surfaces(INTERNAL, BAFFLE)
        if not surfaces:
            return
        gmsh = self.gmsh
        scopes = self.import_time_scopes()
        embedded, completed = [], []
        sheets = {int(tag) for surface in surfaces for tag
                  in scopes.get(str(surface.get('scope') or '')) or ()}
        for surface in surfaces:
            for tag in list(scopes.get(str(surface.get('scope') or '')) or ()):
                try:
                    upward, _down = gmsh.model.getAdjacencies(2, int(tag))
                except Exception:  # noqa: BLE001
                    continue
                if len(upward):
                    continue
                volume = self._volume_holding(tag)
                if volume is None:
                    raise MeshFailure(
                        f'{surface.get("name")!r} is an '
                        + ('internal face' if surface.get('role') == INTERNAL
                           else 'blocking baffle')
                        + ' and lies inside no single volume of this model, '
                          'so there is nothing to embed it in. Move it into '
                          'the region it belongs to, or cut it where it '
                          'leaves that region.')
                rest = self.section_rest(tag, volume, sheets - {int(tag)})
                self._embed_sheet(int(tag), int(volume), rest)
                embedded.append(str(surface.get('name') or tag))
                if rest:
                    completed.append(str(surface.get('name') or tag))
        if embedded:
            self.ledger.record(
                'surfaceRoles/embedded', sorted(embedded), sorted(embedded),
                note='embedded in the volume holding '
                     + ('it' if len(embedded) == 1 else 'each'))
        if completed:
            self.ledger.record(
                'surfaceRoles/crossSection', sorted(completed),
                sorted(completed),
                note='the volume is also cut along the rest of the plane of '
                     + ('it' if len(completed) == 1 else 'each')
                     + ', so the boundary layer can grow up to it on both '
                       'sides; that cut is inside the region and is no patch')

    def _embed_sheet(self, sheet, volume, rest=()):
        """Fragment *volume* with the free surface *sheet*, and follow both.

        The fragment renumbers the volume and every face of it (MEASURED
        live: a box's faces 1-6 came back as 8-13). DP-7358. A sheet that
        reaches the walls also cuts them, and the volume, in two, and no half
        has the centre or size of the whole. So the faces go in as tools and
        the fragment's own map says what each cut one became
        (:meth:`_follow_fragment`).

        DP-6678. A face of this volume that lies on a face of the volume
        beside it (a pair kept apart) has that face's signature, so the
        renumbered face had two candidates and lost its name (MEASURED live:
        a duct with two sheets beside a block, 'block_to_duct and face_17').
        The volume it bounded tells the two apart, as in the fusion (DP-5880).
        """
        signatures = self._entity_signatures((2, 3))
        owners = {int(face): set(self._face_volumes(face))
                  for _dim, face in self.gmsh.model.getEntities(2)}
        kept_apart = [owners[first] | owners[second] for first, second
                      in self._coincident_contacts()
                      if owners[first] and owners[second]]
        volumes = {tag: [tag] for dim, tag in signatures if dim == 3}
        surfaces = {face: [face] for face in owners}
        volumes, surfaces = self._fragment_followed(
            [(3, volume)], [(2, sheet)] + [(2, tag) for tag in rest],
            volumes, surfaces)
        # DP-7359. A face this volume shared with the volume beside it was cut
        # on this side only: MEASURED (4.15.2), the neighbour kept the whole
        # face, so two joined regions were meshed as two bodies and the
        # interface between them became walls. They are joined again, all the
        # volumes joined to them with them (MEASURED on four boxes round one
        # edge: pair by pair, the volume across the edge kept it whole).
        joined = {face: tuple(sorted(found)) for face, found in owners.items()
                  if len(found) == 2}
        for _attempt in range(2 * len(set(joined.values())) + 1):
            apart = self._pairs_apart(joined, volumes, surfaces)
            if not apart:
                break
            together = self._joined_volumes(apart[0], joined)
            if self.non_conformal_pairs() or any(
                    together >= pair for pair in kept_apart):
                # Pair by pair, so that these two are not joined as well.
                together = set(apart[0])
            pieces = [(3, piece) for old in sorted(together)
                      for piece in volumes.get(old, ())]
            volumes, surfaces = self._fragment_followed(
                pieces[:1], pieces[1:], volumes, surfaces)
        else:
            raise MeshFailure(
                f'{self.surface_patch_name(sheet)[0]!r} reaches the face '
                'between two joined volumes, and Gmsh could not cut that face '
                'the same on both sides. End the surface short of that face, '
                'or split both volumes there.')
        self._follow_duplicate_fusion(
            signatures,
            owners={face: {piece for old in found
                           for piece in volumes.get(old, ())}
                    for face, found in owners.items()},
            mapped=surfaces, mapped_volumes=volumes, operation='embed')

    def _pairs_apart(self, joined, volumes, surfaces) -> list[tuple]:
        """The volume pairs of *joined* (``{face: (volume, volume)}``) whose
        face, or a piece of it, no longer bounds both."""
        apart = set()
        for face, pair in joined.items():
            for piece in surfaces.get(face) or [None]:
                bounds = set(self._face_volumes(piece)) if piece else set()
                if not all(bounds & set(volumes.get(volume, ()))
                           for volume in pair):
                    apart.add(pair)
        return sorted(apart)

    @staticmethod
    def _joined_volumes(start, joined) -> set:
        """The volumes that *start* and the pairs of *joined* connect."""
        together, pairs = set(start), set(joined.values())
        while True:
            more = {volume for pair in pairs if together & set(pair)
                    for volume in pair}
            if more <= together:
                return together
            together |= more

    def _fragment_followed(self, objects, tools, volumes, surfaces):
        """Fragment *objects* with *tools*; return *volumes* and *surfaces*
        (``{tag before the embedding: [tags now]}``) followed through it.
        """
        gmsh = self.gmsh
        before = self._entity_signatures((2, 3))
        owners = {int(face): set(self._face_volumes(face))
                  for _dim, face in gmsh.model.getEntities(2)}
        inputs = list(objects) + list(tools)
        faces = []
        if face_history.FACE_HISTORY_BOOLEANS:
            try:
                faces = [(2, face) for face in face_history.boundary_faces(
                    gmsh, [item for item in inputs if item[0] == 3])
                    if (2, face) not in inputs]
            except Exception:  # noqa: BLE001 - followed by signature
                faces = []
        try:
            _out, out_map = gmsh.model.occ.fragment(
                inputs[:len(objects)], inputs[len(objects):] + faces)
        except Exception:  # noqa: BLE001 - OCC raises many ways
            if not faces:
                raise
            faces = []
            _out, out_map = gmsh.model.occ.fragment(
                inputs[:len(objects)], inputs[len(objects):])
        gmsh.model.occ.synchronize()
        now_volumes, now_faces = self._follow_fragment(
            before, owners, out_map, inputs + faces)

        def follow(lineage, now):
            return {old: sorted({new for tag in tags
                                 for new in now.get(tag, ())})
                    for old, tags in lineage.items()}

        return follow(volumes, now_volumes), follow(surfaces, now_faces)

    # -- DP-6064: the same sheets on the tessellated (STL) route ----------- #

    def _role_sheet_name(self, surface) -> str:
        return ('internal face' if surface.get('role') == INTERNAL
                else 'blocking baffle')

    def _open_rim(self, tag) -> int:
        """How many edges of surface *tag* are used by one of its triangles."""
        uses: dict = {}
        types, _elements, nodes = self.gmsh.model.mesh.getElements(2, int(tag))
        for element_type, node_tags in zip(types, nodes):
            if int(element_type) != 2:
                continue
            flat = [int(value) for value in node_tags]
            for start in range(0, len(flat) - 2, 3):
                triple = flat[start:start + 3]
                for corner in range(3):
                    edge = tuple(sorted((triple[corner],
                                         triple[(corner + 1) % 3])))
                    uses[edge] = uses.get(edge, 0) + 1
        return sum(1 for used in uses.values() if used == 1)

    def set_aside_role_sheets(self, exclude=()) -> set:
        """Take the internal-face and baffle sheets of an STL import aside.

        DP-6064. ``embed_role_sheets`` does this for CAD, with an OCC
        fragment; a tessellated import has no OCC model, and its open sheet
        was read as part of a shell, which the shell topology then refused
        as not closed (MEASURED, run sr9h: "shell ... is not closed: 32 edges
        belong to one triangle instead of two"). Here each such sheet -- an
        imported surface with a role of either kind and an open rim -- is
        kept out of the shells and its rim imprinted on the walls it lies on
        (:mod:`sheet_imprint`), so that once classified it shares its edge
        curves with them and can be embedded in the volume conformally
        (:meth:`embed_tessellated_sheets`).

        Returns the import tags of the sheets. *exclude* are surfaces already
        read as faces between two bodies, which close both and stay as they
        are.
        """
        self.role_sheet_imports = set()
        self.section_rests = {}
        self.role_sheet_tolerance = 0.0
        self.sheet_curve_angle = math.pi / 2
        surfaces = self.role_surfaces(INTERNAL, BAFFLE)
        if not surfaces:
            return set()
        # DP-8034. The sides of a cell-zone body close it: they are its
        # shell, and the volume inside them is the zone.
        surfaces = [surface for surface in surfaces
                    if not surface.get('closesZone')]
        exclude = {int(tag) for tag in exclude}
        scopes = self.import_time_scopes()
        sheets = {}
        for surface in surfaces:
            for tag in scopes.get(str(surface.get('scope') or '')) or ():
                if int(tag) in exclude or self._open_rim(tag) == 0:
                    continue
                sheets[int(tag)] = surface
        if not sheets:
            return set()
        gmsh = self.gmsh
        box = gmsh.model.getBoundingBox(-1, -1)
        diagonal = math.sqrt(sum((box[axis + 3] - box[axis]) ** 2
                                 for axis in range(3)))
        tolerance = max(float(gmsh.option.getNumber('Geometry.Tolerance')),
                        IMPRINT_TOLERANCE * diagonal)
        try:
            # DP-7400. Under layers a sheet on some of the walls gets the rest
            # of its plane, so the two cut the volume and the layers reach the
            # sheet from both sides (`split_by_sections`).
            summary, self.section_rests = join_sheets(
                gmsh, sorted(sheets), tolerance,
                bool((self.intent.get('layers') or {}).get('enabled')))
        except ImprintError as error:
            names = sorted({str(surface.get('name')) for surface
                            in sheets.values()})
            raise MeshFailure(
                names_text(repr(name) for name in names)
                + ' could not be joined to the walls it touches: '
                + f'{error}. Check that its edge lies on the wall, or move it '
                  'clear of the wall.') from error
        self.role_sheet_imports = {*sheets, *self.section_rests}
        self.role_sheet_tolerance = tolerance
        self.sheet_curve_angle = rim_curve_angle(gmsh, sorted(sheets))
        self.statistics['surfaceRoles'] = {
            **dict(self.statistics.get('surfaceRoles') or {}),
            'imprinted': {
                'sheets': sorted({str(surface.get('name'))
                                  for surface in sheets.values()}),
                'rimEdgesOnWalls': int(summary['rimOnWall']),
                'wallSplits': int(summary['wallSplits']),
                'rimSplits': int(summary['rimSplits']),
                'tolerance': tolerance}}
        return set(sheets)

    def classified_curve_angle(self) -> float:
        """The turn at which the classification ends a curve, in radians."""
        if self.section_rests:
            return min(SEAM_CURVE_ANGLE, self.sheet_curve_angle)
        return self.sheet_curve_angle

    def split_by_sections(self, topology, triangles, coordinates,
                          pieces) -> dict:
        """``{plan name: [(walls, voids, sheet pieces), ...]}`` where sheets
        cut a volume right across and layers are asked for.

        DP-7400. A sheet across a whole tessellated volume was embedded in it
        like any other, and the layers refused it, though on the CAD route the
        same sheet makes two volumes and the layers grow up to it on both
        sides. The rim is imprinted, so the walls are already cut along it:
        they are taken apart there, and each part closed with the sheets on
        its edge. A volume is left whole unless every part closes.
        """
        self.section_parts, self.section_facets = {}, {}
        if not pieces or not (self.intent.get('layers') or {}).get('enabled'):
            return {}

        def edges(tags):
            uses: dict = {}
            for tag in tags:
                for triple in triangles[tag]:
                    for corner in range(3):
                        edge = tuple(sorted((triple[corner],
                                             triple[(corner + 1) % 3])))
                        uses.setdefault(edge, []).append(tag)
            return uses

        sheets: dict = {}
        for piece in pieces:
            origin = self.surface_origin.get(piece)
            sheets.setdefault(self.section_rests.get(origin, origin),
                              []).append(piece)
        rims = {origin: {edge for edge, used in edges(tags).items()
                         if len(used) == 1}
                for origin, tags in sheets.items()}
        found = {}
        for plan in topology.volumes:
            outer = [int(tag) for tag in plan.outer]
            on_walls = edges(outer)
            mine = {origin: rim for origin, rim in rims.items()
                    if rim & set(on_walls)}
            if not mine or any(rim - set(on_walls) for rim in mine.values()):
                continue
            cut = set().union(*mine.values())
            group = {tag: tag for tag in outer}

            def root(tag):
                while group[tag] != tag:
                    tag = group[tag]
                return tag

            for edge, used in on_walls.items():
                if edge not in cut:
                    for other in used[1:]:
                        group[root(other)] = root(used[0])
            parts: dict = {}
            for tag in outer:
                parts.setdefault(root(tag), []).append(tag)
            if len(parts) != len(mine) + 1:
                continue
            whole, voids = [], list(plan.voids)
            for part in parts.values():
                mets = set(edges(part))
                closing = [piece for origin, rim in mine.items()
                           if rim <= mets for piece in sheets[origin]]
                if any(len(used) != 2
                       for used in edges(part + closing).values()):
                    whole = []
                    break
                facets = [triple for tag in part + closing
                          for triple in triangles[tag]]
                held = []
                for void in voids:
                    node = triangles[tuple(void)[0]][0][0]
                    if point_in_shell(coordinates[node], facets, coordinates):
                        held.append(void)
                whole.append((part, held, closing))
            if (whole and sum(len(held) for _part, held, _closing in whole)
                    == len(voids)):
                found[plan.name] = whole
        names = sorted({str(self._piece_surface(piece).get('name') or piece)
                        for parts in found.values() for part in parts
                        for piece in part[2]
                        if self.surface_origin.get(piece)
                        not in self.section_rests})
        if names:
            self.ledger.record(
                'surfaceRoles/embedded', names, names,
                note='across the whole volume, which is built as the parts '
                     'on either side so the boundary layer grows up to '
                     + ('it' if len(names) == 1 else 'each'))
        return found

    def embed_tessellated_sheets(self, topology, triangles, coordinates,
                                 pieces):
        """Embed the classified pieces of each set-aside sheet in its volume.

        DP-6064. The volume holding a piece is the one whose outer shell
        holds a point of it and none of whose holes do, read off the same
        triangles the shells were built from. A piece in no volume, or in
        more than one, is refused, as on the CAD route.
        """
        gmsh = self.gmsh
        rests = [piece for piece in pieces
                 if self.surface_origin.get(piece) in self.section_rests]
        if rests:
            # DP-7400. The volume stayed whole, so the cut has no use.
            gmsh.model.removeEntities([(2, int(piece)) for piece in rests])
            pieces = [piece for piece in pieces if piece not in rests]
        if not pieces:
            return
        boxes = {}
        scale = 1.0
        for plan in topology.volumes:
            for group in (plan.outer, *plan.voids):
                group = tuple(group)
                if group not in boxes:
                    boxes[group] = bounding_box(
                        [triangle for tag in group
                         for triangle in triangles[tag]], coordinates)
                    scale = max(scale, max(boxes[group][axis + 3]
                                           - boxes[group][axis]
                                           for axis in range(3)))

        def inside(point, group):
            group = tuple(group)
            return point_in_shell(
                point, [triangle for tag in group
                        for triangle in triangles[tag]],
                coordinates, box=boxes[group], length_scale=scale)

        by_volume: dict = {}
        embedded = []
        for piece in sorted(pieces):
            owners = None
            for first, second, third in triangles[piece]:
                point = tuple(sum(coordinates[node][axis] for node
                                  in (first, second, third)) / 3.0
                              for axis in range(3))
                answers = []
                for plan in topology.volumes:
                    outer = inside(point, plan.outer)
                    voids = [inside(point, void) for void in plan.voids]
                    if outer is None or None in voids:
                        answers = None
                        break
                    if outer and not any(voids):
                        answers.append(plan)
                if answers is not None:
                    owners = answers
                    break
            surface = self._piece_surface(piece)
            if not owners or len(owners) != 1:
                raise MeshFailure(
                    f'{surface.get("name")!r} is an '
                    f'{self._role_sheet_name(surface)} and lies inside no '
                    'single volume of this model, so there is nothing to '
                    'embed it in. Move it into the region it belongs to, or '
                    'cut it where it leaves that region.')
            volume = int(topology.shell(owners[0].name).volume_tag)
            for part in self.section_parts.get(volume, ()):
                # DP-7400. The part of a volume cut in two that holds it.
                if point_in_shell(point, self.section_facets[part],
                                  coordinates, length_scale=scale):
                    volume = part
                    break
            by_volume.setdefault(volume, []).append(int(piece))
            embedded.append(str(surface.get('name') or piece))
        for volume, tags in sorted(by_volume.items()):
            gmsh.model.mesh.embed(2, tags, 3, volume)
        self.embedded_role_sheets = dict(by_volume)
        names = sorted(set(embedded))
        imprinted = (self.statistics.get('surfaceRoles') or {}).get(
            'imprinted') or {}
        self.ledger.record(
            'surfaceRoles/embedded', names, names,
            note='embedded in the volume holding '
                 + ('it' if len(names) == 1 else 'each')
                 + (', its edge imprinted on the walls it touches'
                    if imprinted.get('rimEdgesOnWalls') else ''))

    def embedded_sheet_pieces(self) -> set:
        """Every sheet piece :meth:`embed_tessellated_sheets` embedded."""
        return {int(tag) for tags in self.embedded_role_sheets.values()
                for tag in tags}

    def _points_of(self, tag) -> set:
        return {abs(int(point)) for _dim, point in self.gmsh.model.getBoundary(
            [(2, int(tag))], combined=False, oriented=False, recursive=True)}

    def sheets_to_carry(self, carved, surfaces) -> list:
        """The embedded sheet pieces of the *carved* volumes, to re-embed.

        DP-6064. The layer carve removes the volume a sheet is embedded in
        and builds the core from the layer tops and the rebuilt patches. A
        sheet clear of every wall is embedded in that core as it was (the
        CAD route keeps such a sheet whole the same way). A sheet that
        stands on a wall cannot be: its edge is on a surface the carve
        replaces, so in the core it would end in mid-air on one side and
        cut through the prism stack on the other. MEASURED on the CAD route
        with the same geometry (sr9h duct, three layers on every wall): a
        plate on the walls fails "the boundary layer left no rim to rebuild
        the un-layered patches from", a full section "boundary layers are
        not supported on a 2-volume assembly". Refused here by name instead.
        """
        carved = {int(tag) for tag in carved}
        pieces = sorted(int(tag) for volume, tags
                        in self.embedded_role_sheets.items()
                        if int(volume) in carved for tag in tags)
        joined = self._sheets_joined_into(carved) - set(pieces)
        if not pieces and not joined:
            return []
        walls = {}
        for tag in surfaces:
            points = self._points_of(tag)
            if joined:
                points |= {abs(int(point)) for curve
                           in self._embedded_in(2, tag, 1) for _dim, point
                           in self.gmsh.model.getBoundary(
                               [(1, curve)], combined=False, oriented=False)}
                points.update(self._embedded_in(2, tag, 0))
            for point in points:
                walls.setdefault(point, set()).add(int(tag))
        touching: dict = {}
        for piece in [*pieces, *sorted(joined)]:
            for point in self._points_of(piece):
                for wall in walls.get(point, set()) - joined:
                    touching.setdefault(piece, set()).add(wall)
        if touching:
            sheets = sorted({str(self._piece_surface(piece).get('name'))
                             for piece in touching})
            met = sorted({self.surface_patch_name(wall)[0]
                          for found in touching.values() for wall in found})
            raise MeshFailure(
                'boundary layers cannot be grown with '
                + names_text(repr(name) for name in sheets)
                + (' in the volume: it is' if len(sheets) == 1
                   else ' in the volume: they are')
                + ' an internal face or blocking baffle standing on '
                + names_text(met) + '. The layer is carved out of the volume '
                  'and the core rebuilt from its inner surfaces, and a sheet '
                  'whose edge is on the wall has nothing to stand on in that '
                  'core. Mesh this geometry without boundary layers, or move '
                  'the sheet clear of the walls.')
        return pieces

    def _sheets_joined_into(self, carved) -> set:
        """The role sheets the CAD import embedded in the *carved* volumes.

        DP-7731. The fragment that joins a CAD sheet to its volume embeds it,
        and a rim on a wall in that wall, so neither shows among the faces of
        the one or the curves of the other. MEASURED (a baffle standing on
        one wall of a duct, layers on every wall): the carve passed it by and
        stopped on "overlapping facets".
        """
        scopes = getattr(self, 'scope_surfaces', None) or {}
        named = {int(tag) for surface in self.role_surfaces(INTERNAL, BAFFLE)
                 for tag in scopes.get(str(surface.get('scope') or '')) or ()}
        return {tag for volume in carved if named
                for tag in self._embedded_in(3, volume, 2)} & named

    def _embedded_in(self, dim, tag, kind) -> list[int]:
        """The entities of dimension *kind* embedded in ``(dim, tag)``."""
        return [int(found) for of, found in
                self.gmsh.model.mesh.getEmbedded(int(dim), int(tag))
                if int(of) == kind]

    def _piece_surface(self, piece) -> dict:
        """The role surface a classified sheet piece came from."""
        origin = getattr(self, 'surface_origin', {}).get(int(piece))
        scopes = self.import_time_scopes()
        for surface in self.role_surfaces(INTERNAL, BAFFLE):
            tags = {int(tag) for tag in scopes.get(
                str(surface.get('scope') or '')) or ()}
            if int(piece) in tags or (origin is not None
                                      and int(origin) in tags):
                return surface
        return {'name': str(piece), 'role': INTERNAL}

    def tag_role_groups(self, grouped) -> list[str]:
        """Give each internal-face or baffle surface a physical group.

        A sheet embedded in one volume is a boundary of it by adjacency and
        is grouped with the boundary already; a face between two volumes is
        not, and without a group neither the face zone nor Crack can find
        it. Returns the names grouped here.
        """
        named = []
        for surface in self.role_surfaces(INTERNAL, BAFFLE):
            tags = sorted({int(tag) for tag in self.scope_surfaces.get(
                str(surface.get('scope') or '')) or ()})
            if not tags:
                continue
            # DP-8410. A part of it that lies on a wall is of that wall.
            own = str(surface.get('name') or '')
            tags = [tag for tag in tags if self._bounds_two_volumes(tag)
                    or self.surface_patch_name(tag)[0] == own] or tags
            name = self.surface_patch_name(tags[0])[0]
            if name in grouped:
                continue
            # DP-7731. A layer on the walls takes the face between two
            # volumes away and builds it again, as it does an inlet: the
            # role stands on the faces that replaced it.
            replaced = getattr(self, 'layer_replacements', None) or {}
            tags = sorted({int(now) for tag in tags
                           for now in replaced.get(tag, [tag])})
            if not tags:
                continue
            self.gmsh.model.addPhysicalGroup(2, tags, name=name)
            grouped[name] = tags
            named.append(name)
        return named

    def crack_baffles(self):
        """Split each baffle's mesh into two sides with the Crack plugin.

        Runs after the volume mesh (and after the duplicate-node weld, which
        would undo it). Each side becomes a boundary patch: the original
        group keeps the name, Crack's new group -- which it leaves unnamed --
        is named ``<name>_slave``. A baffle Crack duplicated no node of is
        refused: its two sides would be one face and nothing would block.

        DP-6710. A jump surface of an SU2 job (an internal face whose entry
        carries ``jump``) is cracked the same way, into the two markers SU2
        puts a jump on, named as the entry says (``<name>_0``, ``<name>_1``,
        the OpenFOAM export's pair). Where its rim lies on the domain
        boundary the crack is left open there (``OpenBoundaryPhysicalGroup``),
        so the two sides share no node; a rim inside the fluid stays sealed,
        as a mesh with no hole in it must.
        """
        baffles = self.role_surfaces(BAFFLE)
        jumps = [surface for surface in self.role_surfaces(INTERNAL)
                 if isinstance(surface.get('jump'), dict)]
        if not baffles and not jumps:
            return
        gmsh = self.gmsh
        groups = {gmsh.model.getPhysicalName(dim, tag): tag
                  for dim, tag in gmsh.model.getPhysicalGroups(2)}
        if not groups:
            # A session meshing before its groups stage: nothing is named
            # yet, and the groups stage's mesh is the one that is cracked.
            return
        before = dict(self.statistics.get('surfaceRoles') or {})
        cracked = []
        for surface in baffles:
            tags = sorted({int(tag) for tag in self.scope_surfaces.get(
                str(surface.get('scope') or '')) or ()})
            if not tags:
                raise MeshFailure(
                    f'the blocking baffle {surface.get("name")!r} reached no '
                    'surface of the meshed model')
            name = self.surface_patch_name(tags[0])[0]
            if f'{name}{BAFFLE_SLAVE_SUFFIX}' in groups:
                # Cracked once: what was recorded then still holds.
                cracked.extend(row for row in before.get('baffles') or ()
                               if row.get('name') == name)
                continue
            physical = groups.get(name)
            if physical is None:
                raise MeshFailure(
                    f'the blocking baffle {name!r} has no physical group to '
                    'crack')
            duplicated, _open = self._crack(physical, None)
            if duplicated <= 0:
                raise MeshFailure(
                    f'the blocking baffle {name!r} was cracked and no node '
                    'was duplicated, so its two sides are still one face. '
                    'Check that the surface lies inside the volume.')
            new_tag = self._last_crack_group
            slave = f'{name}{BAFFLE_SLAVE_SUFFIX}'
            gmsh.model.setPhysicalName(2, int(new_tag), slave)
            # DP-7585. Two faces that touch are one after the fusion: the
            # role on both of them cracked it twice, and the sides of the
            # second crack were on no cell.
            groups[slave] = int(new_tag)
            self._keep_split(name, name, slave, physical, new_tag)
            cracked.append({'name': name, 'slave': slave,
                            'duplicatedNodes': duplicated})
        split = []
        for surface in jumps:
            tags = sorted({int(tag) for tag in self.scope_surfaces.get(
                str(surface.get('scope') or '')) or ()})
            if not tags:
                raise MeshFailure(
                    f'the jump surface {surface.get("name")!r} reached no '
                    'surface of the meshed model')
            name = self.surface_patch_name(tags[0])[0]
            first, second = (str(side) for side in surface['jump']['sides'])
            if second in groups or any(
                    row['name'] == name for row in getattr(
                        self, 'split_surfaces', None) or ()):
                # Cracked once. DP-9106: also as the face of the solid
                # beside it.
                continue
            physical = groups.get(name)
            if physical is None:
                raise MeshFailure(
                    f'the jump surface {name!r} has no physical group to '
                    'crack into its two sides')
            members = [int(tag) for tag in
                       gmsh.model.getEntitiesForPhysicalGroup(2, physical)]
            duplicated, opened = self._crack(physical, members)
            if duplicated <= 0:
                raise MeshFailure(
                    f'the jump surface {name!r} was cracked and no node was '
                    'duplicated, so its two sides are still one face. Check '
                    'that the surface lies inside the volume.')
            new_tag = self._last_crack_group
            # Gmsh keeps one name per group and will not rename a named
            # one: the old name is removed first.
            gmsh.model.removePhysicalName(name)
            gmsh.model.setPhysicalName(2, int(physical), first)
            gmsh.model.setPhysicalName(2, int(new_tag), second)
            groups.pop(name)                            # DP-7585
            groups.update({first: physical, second: int(new_tag)})
            self._keep_split(name, first, second, physical, new_tag)
            split.append({'name': name, 'sides': [first, second],
                          'kind': str(surface['jump'].get('kind') or ''),
                          'duplicatedNodes': duplicated,
                          'openRimCurves': opened})
        self._record_split_groups()
        roles = dict(self.statistics.get('surfaceRoles') or {})
        if baffles:
            roles['baffles'] = cracked
        if split:
            roles['jumps'] = split
        if baffles or split:
            self.statistics['surfaceRoles'] = roles
        if baffles:
            self.ledger.record('surfaceRoles/baffles',
                               [item['name'] for item in cracked],
                               [item['slave'] for item in cracked],
                               note='each baffle cracked into two wall sides')
        if split:
            self.ledger.record(
                'surfaceRoles/jumps', [item['name'] for item in split],
                [item['sides'] for item in split],
                note='each jump surface cracked into its two SU2 markers')

    def _keep_split(self, name, first, second, physical, new_tag):
        """DP-7357. What :meth:`unsplit_surfaces` needs to take a split back."""
        def entities(group):
            return [int(tag) for tag in
                    self.gmsh.model.getEntitiesForPhysicalGroup(2, int(group))]

        self.split_surfaces = [*getattr(self, 'split_surfaces', ()), {
            'name': name, 'first': first, 'second': second,
            'whole': entities(physical), 'entities': entities(new_tag)}]

    def unsplit_surfaces(self) -> dict:
        """Weld the surfaces split after the last volume mesh back to one.

        DP-7357. A session meshes the same model again. Gmsh meshes the whole
        surface, not its second side, which is a discrete surface of the old
        mesh: MEASURED (4.15.2), after a second generate every face of the
        baffle lay between two cells and its second side was on none, so the
        baffle blocked nothing. The split is taken back before the new mesh
        is made, and the new mesh is split as the first one was.

        The nodes are welded, not deleted: along an open rim the surfaces and
        curves beside the split use the second side's nodes.

        Returns the surfaces that went, each with the ones it was a side of.
        """
        gmsh = self.gmsh
        splits = getattr(self, 'split_surfaces', None)
        if not splits:
            return {}
        gmsh.model.mesh.removeDuplicateNodes()
        groups = {gmsh.model.getPhysicalName(dim, tag): tag
                  for dim, tag in gmsh.model.getPhysicalGroups(2)}
        present = {tag for _dim, tag in gmsh.model.getEntities(2)}
        gone: dict = {}
        for split in splits:
            second = [tag for tag in split['entities'] if tag in present]
            if split['second'] in groups:
                gmsh.model.removePhysicalGroups(
                    [(2, groups[split['second']])])
                gmsh.model.removePhysicalName(split['second'])
            if split['first'] != split['name'] and split['first'] in groups:
                # Gmsh will not rename a named group: its name goes first.
                gmsh.model.removePhysicalName(split['first'])
                gmsh.model.setPhysicalName(2, groups[split['first']],
                                           split['name'])
            gmsh.model.mesh.clear([(2, tag) for tag in second])
            gmsh.model.removeEntities([(2, tag) for tag in second])
            gone.update((tag, split['whole']) for tag in second)
        self.split_surfaces = []
        roles = dict(self.statistics.get('surfaceRoles') or {})
        for key in ('baffles', 'jumps'):
            roles.pop(key, None)
        self.statistics['surfaceRoles'] = roles
        self._record_split_groups()
        return gone

    def _record_split_groups(self):
        """DP-7268. Bring the run's record up to the mesh the split left.

        The boundary names and the node count were recorded before the
        surfaces were split, and the SU2 export holds the file to them: every
        mesh with a split surface was refused for the names of its own sides.
        """
        gmsh = self.gmsh
        if self.statistics.get('groups'):
            names = sorted({name for name in (
                str(gmsh.model.getPhysicalName(dim, tag)).strip()
                for dim, tag in gmsh.model.getPhysicalGroups(2)) if name})
            self.statistics['groups'] = {
                **self.statistics['groups'],
                'boundaryGroups': len(names), 'boundaryGroupNames': names}
        if self.statistics.get('mesh'):
            self.statistics['mesh'] = {
                **self.statistics['mesh'],
                'nodes': len(gmsh.model.mesh.getNodes()[0])}

    def _rim_on_boundary(self, members) -> list[int]:
        """DP-6710. The curves of the rim of surfaces *members* that lie on
        the domain boundary: each is a curve of a surface, not one of them,
        that bounds one volume only."""
        gmsh = self.gmsh
        members = set(int(tag) for tag in members)
        try:
            rim = gmsh.model.getBoundary([(2, tag) for tag in sorted(members)],
                                         combined=True, oriented=False)
        except Exception:  # noqa: BLE001 - no topology: kept sealed
            return []
        found = set()
        for _dim, curve in rim:
            curve = abs(int(curve))
            try:
                surfaces, _points = gmsh.model.getAdjacencies(1, curve)
            except Exception:  # noqa: BLE001
                continue
            for other in surfaces:
                if int(other) in members:
                    continue
                volumes, _curves = gmsh.model.getAdjacencies(2, int(other))
                if len(volumes) == 1:
                    found.add(curve)
                    break
        return sorted(found)

    def _crack(self, physical, members):
        """Run Plugin(Crack) on surface group *physical*; return the nodes
        it duplicated and the rim curves it left open.

        *members* ``None`` (a baffle) seals the whole rim, as before. For a
        jump surface the rim curves on the domain boundary are opened.
        """
        gmsh = self.gmsh
        before = len(gmsh.model.mesh.getNodes()[0])
        opened = self._rim_on_boundary(members) if members else []
        rim_group = (gmsh.model.addPhysicalGroup(1, opened) if opened else 0)
        new_tag = max(tag for _dim, tag
                      in gmsh.model.getPhysicalGroups()) + 1
        self._face_one_way(physical)
        try:
            gmsh.plugin.setNumber('Crack', 'Dimension', 2)
            gmsh.plugin.setNumber('Crack', 'PhysicalGroup', int(physical))
            gmsh.plugin.setNumber('Crack', 'NewPhysicalGroup', int(new_tag))
            # Always set: the plugin keeps the last value it was given.
            gmsh.plugin.setNumber('Crack', 'OpenBoundaryPhysicalGroup',
                                  int(rim_group))
            gmsh.plugin.run('Crack')
        finally:
            if rim_group:
                # Only for the plugin: no marker, no patch.
                gmsh.model.removePhysicalGroups([(1, int(rim_group))])
        self._last_crack_group = new_tag
        after = len(gmsh.model.mesh.getNodes()[0])
        return after - before, opened

    def _face_one_way(self, physical) -> None:
        """Turn the elements of group *physical* to face the same side.

        DP-7731. Plugin(Crack) reads which side a cell is on from the normal
        of one element of the crack. MEASURED (a baffle between two volumes
        with layers): the frame the layers leave in its plane faced the other
        way than the face inside it, and the crack ran on through 62 faces
        beside it. Two elements face one way when they run along the edge
        they share in opposite senses.
        """
        mesh = self.gmsh.model.mesh
        uses: dict = {}
        tags = [int(tag) for tag in
                self.gmsh.model.getEntitiesForPhysicalGroup(2, int(physical))]
        for tag in tags if len(tags) > 1 else ():
            for kind, block in zip(*mesh.getElements(2, tag)[::2]):
                _n, _d, _o, per, _c, corners = mesh.getElementProperties(
                    int(kind))
                for start in range(0, len(block), per):
                    ring = [int(node) for node
                            in block[start:start + corners]]
                    for one, two in zip(ring, ring[1:] + ring[:1]):
                        uses.setdefault((min(one, two), max(one, two)),
                                        []).append((tag, one < two))
        beside: dict = {}
        for pair in uses.values():
            if len(pair) == 2 and pair[0][0] != pair[1][0]:
                (one, sense), (two, other) = pair
                beside.setdefault(one, {})[two] = sense == other
                beside.setdefault(two, {})[one] = sense == other
        turned: dict = {}
        for start in tags:
            if start in turned:
                continue
            turned[start], todo = False, [start]
            while todo:
                tag = todo.pop()
                for other, against in beside.get(tag, {}).items():
                    if other not in turned:
                        turned[other] = turned[tag] != against
                        todo.append(other)
        against = [(2, tag) for tag, turn in turned.items() if turn]
        if against:
            mesh.reverse(against)

    def record_internal_faces(self):
        """Say which internal faces the mesh holds, for the publisher."""
        internal = []
        also = {}
        # DP-9106. Read before the layers, which take a volume apart and
        # leave the wall of two solids beside none.
        bounding = getattr(self, 'boundary_surfaces', None)
        for surface in self.role_surfaces(INTERNAL):
            if isinstance(surface.get('jump'), dict):
                # DP-6710. Cracked into two markers: no internal face.
                continue
            tags = sorted({int(tag) for tag in self.scope_surfaces.get(
                str(surface.get('scope') or '')) or ()})
            # DP-8410. A side of a cell zone that lies on a wall is that wall
            # by name, bounds the mesh and is no face within it.
            own = str(surface.get('name') or '')
            names = [self.surface_patch_name(tag)[0] for tag in tags]
            names = [name for tag, name in zip(tags, names)
                     if name == own or self._bounds_two_volumes(tag)
                     or (bounding is not None and tag not in bounding)]
            if names:
                internal.append(names[0])
                if own and own not in names and not surface.get('closesZone'):
                    # DP-9106. The wall of two solids is one face with two
                    # names, and the mesh has it under the other one.
                    also[own] = names[0]
        if internal:
            self.statistics['surfaceRoles'] = {
                **dict(self.statistics.get('surfaceRoles') or {}),
                'internalFaces': sorted(set(internal)),
                **({'internalFaceNames': also} if also else {})}

    def refuse_two_jumps_on_one_face(self):
        """DP-9106. The wall of two solids can be set as a jump surface on
        both of them. One pair of markers is made of it, so both must ask for
        the same one."""
        held: dict[int, dict] = {}
        for surface in self.role_surfaces(INTERNAL):
            if not isinstance(surface.get('jump'), dict):
                continue
            for tag in self.scope_surfaces.get(
                    str(surface.get('scope') or '')) or ():
                other = held.setdefault(int(tag), surface)
                if other['jump'].get('kind') != surface['jump'].get('kind'):
                    raise MeshFailure(
                        f'{other.get("name")!r} and {surface.get("name")!r} '
                        'are one wall, the face two solids share, and they '
                        'are set as jump surfaces of two kinds. Choose the '
                        'same kind for both, or keep the jump on one of '
                        'them.')


__all__ = ('BAFFLE', 'BAFFLE_SLAVE_SUFFIX', 'INTERNAL', 'RolesStage')
