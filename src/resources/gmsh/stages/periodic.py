"""Periodic pairs (Plan 48 RR, DP-4009)."""
from __future__ import annotations

import math

from quantities import place_text

from .common import (MeshFailure)


class PeriodicStage:
    def periodic_side_tags(self) -> set[int]:
        """The surfaces either side of a periodic pair, as imported (DP-6054)."""
        sides = set()
        for pair in (self.intent.get('periodic') or {}).get('pairs') or ():
            for key in ('masterScope', 'slaveScope'):
                sides.update(int(tag) for tag
                             in self.scope_surfaces.get(pair.get(key)) or ())
        return sides

    def entity_point_centre(self, dim, tag):
        """The mean of the points bounding an entity.

        Read off the points rather than the bounding box: right after the
        layer's rebuild a geo-kernel surface answers +-DBL_MAX or "Empty
        bounding box" (see ``name_layer_replacements``), and its points do
        not. A layer's lateral strip has each top point on its base point
        until it is meshed, which moves the mean of the two sides alike.
        """
        points = {abs(int(point)) for _dim, point in self.gmsh.model.getBoundary(
            [(int(dim), int(tag))], combined=False, oriented=False,
            recursive=True)}
        if not points:
            return None
        coords = [self.gmsh.model.getValue(0, point, []) for point in points]
        return [sum(c[axis] for c in coords) / len(coords) for axis in range(3)]

    @staticmethod
    def carried(affine, point):
        """*point* moved by the 4x4 row-major transform of a pair."""
        return [sum(affine[4 * row + col] * point[col] for col in range(3))
                + affine[4 * row + 3] for row in range(3)]

    def model_reach(self, scale=1e-6):
        box = self.gmsh.model.getBoundingBox(-1, -1)
        return max(math.dist(box[:3], box[3:]) * scale, 1e-12)

    def match_by_transform(self, dim, masters, slaves, affine, reach):
        """``[(master, slave)]``: the slave entity the transform lands each on.

        ``(master, None)`` for a master entity with no partner, and the slave
        entities left over, so the caller can say what did not correspond.
        """
        where = {tag: self.entity_point_centre(dim, tag) for tag in slaves}
        pairs, free = [], list(slaves)
        for tag in masters:
            centre = self.entity_point_centre(dim, tag)
            target = (self.carried(affine, centre) if centre is not None
                      else None)
            near = [] if target is None else sorted(
                (math.dist(where[other], target), index, other)
                for index, other in enumerate(free)
                if where[other] is not None)
            near = [other for gap, _index, other in near if gap <= reach]
            if not near:
                pairs.append((int(tag), None))
                continue
            # DP-7616. A square in a square frame, or the two halves of a
            # circle, have one centre: their outlines tell them apart.
            best = (near[0] if len(near) == 1 else
                    min(near, key=lambda other: self.outline_gap(
                        dim, tag, other, affine)))
            free.remove(best)
            pairs.append((int(tag), int(best)))
        return pairs, free

    def outline(self, dim, tag):
        """The points bounding an entity, and the middle of a curve."""
        points = {abs(int(point)) for _dim, point in self.gmsh.model.getBoundary(
            [(int(dim), int(tag))], combined=False, oriented=False,
            recursive=True)}
        found = [list(self.gmsh.model.getValue(0, point, []))
                 for point in points]
        if int(dim) == 1:
            try:
                low, high = self.gmsh.model.getParametrizationBounds(
                    1, int(tag))
                found.append(list(self.gmsh.model.getValue(
                    1, int(tag), [(low[0] + high[0]) / 2.0])))
            except Exception:                                # noqa: BLE001
                pass
        return found

    def outline_gap(self, dim, master, slave, affine):
        """How far *master*'s outline lands from *slave*'s, both ways."""
        moved = [self.carried(affine, point)
                 for point in self.outline(dim, master)]
        theirs = self.outline(dim, slave)
        if not moved or not theirs:
            return math.inf
        return max(max(min(math.dist(one, other) for other in second)
                       for one in first)
                   for first, second in ((moved, theirs), (theirs, moved)))

    def unlike_sides(self, masters, slaves, affine):
        """The master and slave faces with no partner, in words, or ''."""
        def at(tag, centre):
            place = (f' at {place_text(centre)}' if centre is not None
                     else '')                                    # DP-8512
            return f'surface {int(tag)}{place}'

        pairs, left = self.match_by_transform(2, masters, slaves, affine,
                                              self.model_reach())
        alone = [int(tag) for tag, other in pairs if other is None]
        parts = []
        if len(masters) != len(slaves):
            parts.append(f'the master side has {len(masters)} '
                         f'{"face" if len(masters) == 1 else "faces"} and '
                         f'the slave side {len(slaves)}')
        for side, tags in (('master', alone), ('slave', left)):
            if not tags:
                continue
            shown = [at(tag, self.entity_point_centre(2, tag))
                     for tag in tags[:3]]
            more = f' and {len(tags) - 3} more' if len(tags) > 3 else ''
            other = 'slave' if side == 'master' else 'master'
            parts.append(', '.join(shown) + more + f' of the {side} side '
                         f'{"has" if len(tags) == 1 else "have"} no partner '
                         f'on the {other} side under the transform')
        return '; '.join(parts)

    def sides_in_step(self, pair, master, slave, affine):
        """*master* and *slave* with each face beside its own partner.

        DP-7616. ``setPeriodic`` pairs its two lists by position, and a side
        lists its faces in the order the file gives them, which need not be
        one order on both sides. MEASURED (three openings at each end, the
        third and the second changed over at one): "No corresponding point 5
        for periodic connection of surface 2 to 5". A face the transform
        lands on none is handed over with what is left, for Gmsh to judge.
        """
        if len(master) == 1 and len(slave) == 1:
            return list(master), list(slave)
        if len(master) != len(slave):
            raise MeshFailure(
                f'periodic pair {pair["name"]!r}: its two sides do not '
                f'correspond: {self.unlike_sides(master, slave, affine)}.')
        pairs, left = self.match_by_transform(2, master, slave, affine,
                                              self.model_reach())
        left = list(left)
        return ([one for one, _other in pairs],
                [left.pop(0) if other is None else other
                 for _one, other in pairs])

    def rebuilt_sides(self, pair, master, slave):
        """The pieces of a pair the layer stage rebuilt, matched; or None.

        DP-6054. A periodic side grows no layer (``apply_boundary_layers``)
        and is rebuilt from the layer's rim like any patch without one: an
        inner face and the lateral strips the layer stands on that plane
        (``layer_replacements``). ``setPeriodic`` cannot be asked for those
        pieces. MEASURED on duct.step with a translation pair on its ends:
        the strips are refused, "could not find all point correspondences",
        because each top point sits on its base point until the strip is
        meshed; and the rebuilt faces are refused while meshing, "cannot find
        periodic counterpart of node 11 of curve 16 on curve 14", because
        their edges are the layer's top curves, which the extrusion meshes
        and a periodic copy cannot. Their wall edges can be paired, and are,
        so both layers are extruded off the same nodes; the rebuilt faces are
        made to correspond after the surface pass
        (:meth:`copy_periodic_surfaces`).
        """
        replaced = self.layer_replacements
        if not any(int(tag) in replaced for tag in list(master) + list(slave)):
            return None
        affine = [float(item) for item in pair['affine']]
        reach = self.model_reach()
        masters = [piece for tag in master
                   for piece in (replaced.get(int(tag)) or [int(tag)])]
        slaves = [piece for tag in slave
                  for piece in (replaced.get(int(tag)) or [int(tag)])]
        pieces, left = self.match_by_transform(2, masters, slaves, affine,
                                               reach)
        if left or any(other is None for _tag, other in pieces):
            raise MeshFailure(
                f'periodic pair {pair["name"]!r}: the boundary layer rebuilt '
                f'its sides into {len(masters)} '
                f'{"piece" if len(masters) == 1 else "pieces"} on the master side '
                f'and {len(slaves)} on the slave side, and they do not '
                'correspond under its transform: '
                f'{self.unlike_sides(masters, slaves, affine)}. Check the '
                'transform and the faces of both sides; grow the same layers '
                'on the walls around both sides, or turn layers off.')
        side = getattr(self, 'layer_side_curves', {}) or {}
        edges, _left = self.match_by_transform(
            1, [curve for tag in master for curve in side.get(int(tag), ())],
            [curve for tag in slave for curve in side.get(int(tag), ())],
            affine, reach)
        return pieces, [(one, other) for one, other in edges
                        if other is not None]

    def widen_periodic_tolerance(self, floor=1e-6):
        """Let Gmsh match periodic nodes as closely as an STL states them.

        DP-6126. Gmsh finds a node's partner within ``Geometry.Tolerance`` times
        the model's size, 1e-8 by default. An STL stores single-precision
        vertices, good to about 6e-8 of the part, so a rotated copy of a face
        misses its partner by more than that. MEASURED on a 30 degree sector
        (50 mm): "No corresponding point 1 for periodic connection of surface 7
        to 8 (min. distance = 8.86e-09, tolerance = 4.57e-10)". The stage
        already reads a correspondence at ``model_reach`` (1e-6 of the model),
        so Gmsh is held to no tighter a figure.
        """
        option = self.gmsh.option
        # DP-8479. Never so wide that it joins the points of a thin layer.
        floor = min(floor, getattr(self, 'layer_tolerance', None) or floor)
        if float(option.getNumber('Geometry.Tolerance')) < floor:
            option.setNumber('Geometry.Tolerance', floor)

    def apply_periodic(self):
        pairs = (self.intent.get('periodic') or {}).get('pairs') or []
        if not pairs:
            return
        self.widen_periodic_tolerance()
        applied = 0
        for pair in pairs:
            master = self.scope_surfaces.get(pair['masterScope'])
            slave = self.scope_surfaces.get(pair['slaveScope'])
            if not master or not slave:
                self.warnings.append(
                    f'periodic pair {pair["name"]!r} could not resolve both '
                    'scopes and was skipped')
                self.ledger.record(f'periodic:{pair["name"]}',
                                   pair['transform'], None, applied=False,
                                   note='scope did not resolve')
                continue
            affine = [float(item) for item in pair['affine']]
            rebuilt = self.rebuilt_sides(pair, master, slave)
            if rebuilt is None:
                master, slave = self.sides_in_step(pair, master, slave,
                                                   affine)
            try:
                if rebuilt is None:
                    self.gmsh.model.mesh.setPeriodic(2, slave, master, affine)
                else:
                    pieces, edges = rebuilt
                    for edge_master, edge_slave in edges:
                        self.gmsh.model.mesh.setPeriodic(
                            1, [edge_slave], [edge_master], affine)
                    master = [one for one, _other in pieces]
                    slave = [other for _one, other in pieces]
                    self.periodic_copies.append({
                        'name': pair['name'], 'affine': affine,
                        'pieces': pieces})
            except Exception as error:
                # The commonest cause by far is a transform pointing the wrong
                # way: it must map the master surface onto the slave.
                unlike = self.unlike_sides(master, slave, affine)
                raise MeshFailure(
                    f'periodic pair {pair["name"]!r} was rejected by Gmsh: '
                    f'{str(error).rstrip(".")}. '
                    + (f'{unlike[0].upper()}{unlike[1:]}. ' if unlike else '')
                    + 'Check that the transform maps the master '
                    'surface onto the slave and not the reverse.') from error
            applied += 1
            self.periodic_applied.append({
                'name': pair['name'], 'transform': pair['transform'],
                'master': [int(tag) for tag in master],
                'slave': [int(tag) for tag in slave],
                'affine': affine,
                # Plan 49 SR5 (DP-5805). The relation the pair was lowered from.
                **{key: str(pair[key]) for key in ('origin', 'relationId')
                   if pair.get(key)}})
            # Accepted, not achieved. What this call establishes is a request
            # Gmsh agreed to honour while meshing; whether the two surfaces
            # ended up corresponding is read out of the mesh afterwards, in
            # :meth:`measure_periodic`.
            self.ledger.record(
                f'periodic:{pair["name"]}', pair['transform'],
                pair['transform'],
                note='setPeriodic accepted' if rebuilt is None else
                'wall edges paired; the sides the layer rebuilt are copied '
                'after the surface pass')
        self.statistics['periodic'] = {'applied': applied,
                                       'requested': len(pairs)}

    def copy_periodic_surfaces(self):
        """Make each rebuilt slave piece the image of its master (DP-6054).

        Run between the surface and the volume pass. A piece whose nodes
        already land on the master's under the transform -- every lateral
        strip, extruded off paired wall edges by the same stack -- is only
        recorded. A rebuilt inner face is triangulated on its own, so its
        mesh is replaced with the master's, moved by the transform onto the
        nodes its edges already have. The node map is kept for
        :meth:`measure_periodic`, which reads it as it reads Gmsh's own.
        """
        reach = self.model_reach()
        laterals = {int(tag) for tag in getattr(self, 'layer_laterals', ())}
        for copy in self.periodic_copies:
            affine = copy['affine']
            # DP-7617. The strips first: a rebuilt face stands on their tops.
            paired = {}
            for master, slave in sorted(
                    copy['pieces'],
                    key=lambda piece: int(piece[1]) not in laterals):
                mapping = self.land_nodes(master, slave, affine, reach)
                strip = (self.strip_pairing(master, slave, affine)
                         if mapping is None and int(slave) in laterals
                         else mapping if int(slave) in laterals else None)
                paired.update({one: other for other, one
                               in (strip or {}).items()})
                if mapping is None and strip is not None:
                    # DP-6129. The stacks are extruded along normals averaged
                    # over each side's own wall triangles, which differ, so
                    # the two strips sit a few microns apart. They are moved
                    # onto each other once the volume pass has built the
                    # stacks (`declare_periodic_strips`); moved now, Gmsh
                    # could not find the vertices it extrudes.
                    self.strips_to_snap.add(int(slave))
                elif mapping is None:
                    if int(slave) in laterals:
                        raise MeshFailure(
                            f'periodic pair {copy["name"]!r}: '
                            + self.unlike_strips(master, slave))
                    self.copy_surface_mesh(
                        master, slave, affine,
                        max(reach, self.layer_slack()), copy['name'], paired)
                # The tags are renumbered after meshing, so the map is read
                # again from the finished mesh (`copied_periodic_nodes`).
                self.periodic_node_maps[int(slave)] = (int(master),
                                                       list(affine))
                if int(slave) in laterals or self.periodic_strips_pending:
                    # DP-6066. Not yet: see `declare_periodic_strips`. Nor the
                    # face between the strips: Gmsh moves the nodes of its
                    # edges, the tops of the stacks, onto their partners.
                    # DP-9489, MEASURED (4.15.2, a turned pair of 30 degrees,
                    # 4 mm cells): by more than it looks for them, and the
                    # volume pass ended in "Could not find extruded vertex".
                    self.periodic_strips_pending.append(
                        (int(master), int(slave), list(affine)))
                    continue
                self.declare_copied_periodic(master, slave, affine)

    def declare_periodic_strips(self):
        """Declare the pairs' lateral strips periodic, after the volume pass.

        DP-6066. A strip is the side of the layer stacks standing on a
        periodic plane, and the stacks are meshed by extrusion in the volume
        pass. Declared periodic before that pass, Gmsh extruded the stacks
        along the slave side's edge with no height: MEASURED on the sr9h
        periodic channel (STL, Gmsh 4.15.2), the slave strips kept their
        quadrilaterals while the cells beside them came out as pyramids and
        tetrahedra, so 282 slave faces bounded no cell, 512 cell faces had no
        name and the mesh could not be published. Declared after it, Gmsh
        takes each strip as its master's image as it is (104 and 296 nodes
        per strip on that job), so the native file's ``$Periodic`` section
        still names them, and every stack is whole.
        """
        pending, self.periodic_strips_pending = (
            list(self.periodic_strips_pending), [])
        for master, slave, affine in pending:
            if int(slave) in self.strips_to_snap:
                self.snap_strip(master, slave, affine)
            self.declare_copied_periodic(master, slave, affine)

    def declare_copied_periodic(self, master, slave, affine):
        """Tell Gmsh the copied piece is its master's image (DP-6054).

        The pair is then written to the ``$Periodic`` section of the native
        file and read back by the export (``periodic_pairs``), as for a pair
        Gmsh meshed itself. Both surfaces are meshed already, so Gmsh copies
        nothing. A piece Gmsh will not take (a strip whose top points sit on
        its base points) is left out: the face of the same pair names it.
        """
        try:
            self.gmsh.model.mesh.setPeriodic(2, [int(slave)], [int(master)],
                                             list(affine))
        except Exception:                                   # noqa: BLE001
            return False
        return True

    def copied_periodic_nodes(self, slave):
        """``(master, slave nodes, master nodes, affine)`` for a copied side.

        Read off the finished mesh by where the transform carries each master
        node, as :meth:`measure_periodic` reads Gmsh's own map.
        """
        master, affine = self.periodic_node_maps[int(slave)]
        mapping = self.node_map(master, slave, affine, self.model_reach())
        return master, list(mapping), list(mapping.values()), affine

    def landed_periodic_nodes(self, pair, slave, master=0):
        """:meth:`copied_periodic_nodes` for a side Gmsh structured itself.

        DP-8905. Gmsh keeps no node map of a side it meshed as a structured
        grid: a pair whose faces matched to 3e-17 m was said to have no
        correspondence at all. Only nodes the transform lands on each other
        are paired, so two sides that differ are still said to.
        """
        affine = [float(item) for item in pair.get('affine') or ()]
        best = (int(master or 0), [], [], affine)
        if len(affine) != 16:
            return best
        reach = self.model_reach()
        for other in ([int(master)] if master else pair['master']):
            mapping = self.node_map(int(other), slave, affine, reach)
            if len(mapping) > len(best[1]):
                best = (int(other), list(mapping), list(mapping.values()),
                        affine)
        if best[1] and self.land_nodes(best[0], slave, affine, reach):
            # the native file's $Periodic section named the pair and no node
            self.declare_copied_periodic(best[0], slave, affine)
        return best

    def surface_nodes(self, tag, boundary=True):
        tags, coords, _param = self.gmsh.model.mesh.getNodes(
            2, int(tag), includeBoundary=boundary)
        return {int(node): (coords[3 * index], coords[3 * index + 1],
                            coords[3 * index + 2])
                for index, node in enumerate(tags)}

    def node_map(self, master, slave, affine, reach):
        """``{slave node: master node}`` for each node the transform lands."""
        grid = self.node_grid(self.surface_nodes(slave), reach)
        mapping = {}
        for node, point in self.surface_nodes(master).items():
            found = self.nearest_node(grid, self.carried(affine, point), reach)
            if found is not None and found not in mapping:
                mapping[found] = node
        return mapping

    def land_nodes(self, master, slave, affine, reach):
        """``{slave node: master node}`` if every node lands, else None."""
        theirs = self.surface_nodes(master)
        mine = self.surface_nodes(slave)
        if len(theirs) != len(mine):
            return None
        mapping = self.node_map(master, slave, affine, reach)
        if len(mapping) != len(theirs):
            return None
        moved = {frozenset(mapping[node] for node in face)
                 for face in self.surface_faces(int(slave))}
        if moved != self.surface_faces(int(master)):
            return None
        return mapping

    def layer_slack(self):
        """How far two layer stacks' nodes may sit apart and still be a pair.

        DP-6129. MEASURED on a 30 degree sector with three layers on the walls
        around the cyclic planes (STL, Gmsh 4.15.2): the stacks on the two
        planes have the same nodes in number but sit 2 to 8 micron apart (the
        first layer is 71 micron), where a match is asked within 46 nm. A
        quarter of the first layer is far under the spacing of the nodes.
        """
        first = abs(float((self.intent.get('layers') or {}).get(
            'firstHeight') or 0.0))
        return 0.25 * first

    def strip_pairing(self, master, slave, affine):
        """``{slave node: master node}`` within the layer slack, or None."""
        allowed = self.layer_slack()
        theirs = self.surface_nodes(master)
        mine = self.surface_nodes(slave)
        if allowed <= 0 or len(theirs) != len(mine):
            return None
        grid = self.node_grid(mine, allowed)
        pairing = {}
        for node, point in theirs.items():
            found = self.nearest_node(grid, self.carried(affine, point),
                                      allowed)
            if found is None or found in pairing:
                return self.stack_pairing(master, slave, affine, theirs, mine)
            pairing[found] = node
        return pairing

    def ordered_faces(self, tag):
        """One surface's faces as rings of corner nodes."""
        mesh = self.gmsh.model.mesh
        types, _tags, nodes = mesh.getElements(2, int(tag))
        faces = []
        for etype, group in zip(types, nodes):
            shape, _dim, _order, width = mesh.getElementProperties(etype)[:4]
            corners = 4 if shape.startswith('Quadrilateral') else 3
            faces.extend([int(node) for node in group[index:index + corners]]
                         for index in range(0, len(group), width))
        return faces

    def stack_pairing(self, master, slave, affine, theirs, mine):
        """``{slave node: master node}`` by place in the layer stack, or None.

        DP-7617. The stacks grow along normals averaged over the wall facets
        on their own side of the pair only, so beside a curved wall they lean
        away from the periodic plane, half a facet angle each way, and no
        distance tied to the first layer covers that. MEASURED on a 60 degree
        sector (radii 20 and 50 mm, 3 mm cells, three layers from 0.4 mm):
        0.26 mm apart at the top. The wall edges correspond exactly, so the
        nodes are paired from there, face by face up the stack. The heights
        have to agree, and the slave may move by half the spacing of the wall
        nodes at most; why a strip is refused is kept for `unlike_strips`.
        """
        exact = {one: other for other, one in self.node_map(
            master, slave, affine, self.model_reach()).items()}
        sides = [self.faces_by_edge(tag) for tag in (master, slave)]
        queue, pairing, base, spacing = [], {}, {}, {}
        walls = self.wall_edge_nodes()
        for edge, faces in sides[0].items():
            ends = tuple(edge)
            if walls and not walls.issuperset(ends):
                # A column shared with a strip already snapped is no foot.
                continue
            partner = (frozenset(exact.get(node) for node in ends)
                       if len(faces) == 1 else None)
            across = sides[1].get(partner) or ()
            if len(across) != 1:
                continue
            length = math.dist(theirs[ends[0]], theirs[ends[1]])
            for node in ends:
                base[node] = node
                pairing[node] = exact[node]
                spacing[node] = min(length, spacing.get(node, length))
            queue.append((ends, faces[0], across[0]))
        seen = set()
        for ends, face, other in queue:          # it grows as it is walked
            if tuple(face) in seen:
                continue
            seen.add(tuple(face))
            ring = self.ring_from(face, *ends)
            image = self.ring_from(other, *(pairing[node] for node in ends))
            if len(ring) != len(image):
                return None
            for one, two in zip(ring, image):
                if pairing.setdefault(one, two) != two:
                    return None
                if one not in base:
                    base[one] = min(
                        (base[node] for node in ends),
                        key=lambda node: math.dist(theirs[node], theirs[one]))
            for index, node in enumerate(ring):
                edge = (node, ring[(index + 1) % len(ring)])
                beyond = [item for item in sides[0][frozenset(edge)]
                          if item is not face]
                there = [item for item in sides[1].get(frozenset(
                    pairing[end] for end in edge)) or () if item is not other]
                if len(beyond) != len(there):
                    return None
                if beyond:
                    queue.append((edge, beyond[0], there[0]))
        if set(pairing) != set(theirs) or len(set(pairing.values())) != len(
                mine):
            return None
        for node, other in pairing.items():
            foot = base[node]
            heights = (math.dist(theirs[node], theirs[foot]),
                       math.dist(mine[other], mine[pairing[foot]]))
            if abs(heights[0] - heights[1]) > max(self.layer_slack(),
                                                  0.1 * max(heights)):
                return None
        lean, foot = max((math.dist(self.carried(affine, theirs[node]),
                                    mine[other]), base[node])
                         for node, other in pairing.items())
        if any(math.dist(self.carried(affine, theirs[node]), mine[other])
               > 0.5 * spacing[base[node]]
               for node, other in pairing.items()):
            tallest = max(math.dist(theirs[node], theirs[base[node]])
                          for node in pairing)
            self.strips_that_lean[int(master), int(slave)] = (
                lean, tallest, theirs[foot])
            return None
        return {other: node for node, other in pairing.items()}

    def wall_edge_nodes(self):
        """The nodes of the wall edges the strips of every pair stand on."""
        curves = {int(curve) for found in (getattr(
            self, 'layer_side_curves', None) or {}).values()
            for curve in found}
        return {int(node) for curve in curves
                for node in self.gmsh.model.mesh.getNodes(
                    1, curve, includeBoundary=True)[0]}

    def faces_by_edge(self, tag):
        edges = {}
        for face in self.ordered_faces(tag):
            for index, node in enumerate(face):
                edges.setdefault(frozenset(
                    (node, face[(index + 1) % len(face)])), []).append(face)
        return edges

    @staticmethod
    def ring_from(face, first, second):
        """*face* read from *first* towards *second*, whichever way it winds."""
        start = face.index(first)
        ring = face[start:] + face[:start]
        return ring if ring[1] == second else [ring[0]] + ring[1:][::-1]

    def unlike_strips(self, master, slave):
        """Why the layer strips on the two sides of a pair cannot meet."""
        lean = self.strips_that_lean.get((int(master), int(slave)))
        if lean is not None:
            apart, height, at = lean
            return (
                f'on the curved wall beside it the boundary layer leans away '
                f'from the two sides, which end up {apart:.3g} m apart at the '
                f'top of a stack of {height:.3g} m, near '
                f'{place_text(at)}. That is more than half the '
                'spacing of the wall mesh there. Use a thinner layer on that '
                'wall, or turn layers off.')
        return (
            f'the boundary layer was not extruded alike on its two sides '
            f'(surface {int(master)} against surface {int(slave)}), so the '
            'strips it stands on them do not correspond. Grow the same '
            'layers on the walls around both sides, or turn layers off.')

    def snap_strip(self, master, slave, affine):
        """Move a strip's nodes onto its master's image (DP-6129)."""
        pairing = self.strip_pairing(master, slave, affine)
        if pairing is None:
            raise MeshFailure('a periodic pair: '
                              + self.unlike_strips(master, slave))
        theirs = self.surface_nodes(master)
        for slave_node, master_node in pairing.items():
            self.gmsh.model.mesh.setNode(
                int(slave_node), self.carried(affine, theirs[master_node]), [])

    @staticmethod
    def node_grid(nodes, reach):
        cell = max(reach * 1e3, 1e-9)
        grid = {}
        for node, point in nodes.items():
            key = tuple(int(math.floor(value / cell)) for value in point)
            grid.setdefault(key, []).append((node, point))
        return cell, grid

    @staticmethod
    def nearest_node(index, point, reach):
        cell, grid = index
        base = tuple(int(math.floor(value / cell)) for value in point)
        best, distance = None, reach
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    for node, other in grid.get(
                            (base[0] + dx, base[1] + dy, base[2] + dz), ()):
                        gap = math.dist(other, point)
                        if gap <= distance:
                            best, distance = node, gap
        return best

    def copy_surface_mesh(self, master, slave, affine, reach, name,
                          paired=None):
        """Replace *slave*'s surface mesh with *master*'s, moved onto it.

        *paired* is ``{master node: slave node}`` of the layer strips the
        face stands on, already matched by their place in the stack.

        Returns ``{slave node: master node}``. The copy is wound the way the
        slave's own mesh was, so the face keeps the orientation Gmsh gave it.
        """
        gmsh = self.gmsh
        own_inner = self.surface_nodes(slave, boundary=False)
        rim = {node: point for node, point
               in self.surface_nodes(slave).items() if node not in own_inner}
        edge = self.node_grid(rim, reach)
        inner = self.surface_nodes(master, boundary=False)
        everything = self.surface_nodes(master)
        before_types, _tags, before_nodes = gmsh.model.mesh.getElements(
            2, int(slave))
        facing = self.first_normal(before_types, before_nodes)
        mapping = {}
        for node, point in everything.items():
            if node in inner:
                continue
            found = (paired or {}).get(node)
            if found not in rim:
                found = self.nearest_node(edge, self.carried(affine, point),
                                          reach)
            if found is not None:
                mapping[node] = found
        if len(mapping) + len(inner) < len(everything):
            self.pair_rebuilt_edges(master, slave, affine, everything, rim,
                                    mapping)
        lost = [point for node, point in everything.items()
                if node not in inner and node not in mapping]
        if lost:
            raise MeshFailure(
                f'periodic pair {name!r}: an edge node of the master '
                'side has no partner on the slave side after the surface '
                f'pass, near {place_text(lost[0])}, so the two sides cannot be made to '
                'correspond. Grow the same layers on the walls around both '
                'sides; if they are the same, use a slightly different cell '
                'size or a thinner layer, or turn layers off.')
        self.snap_rebuilt_edges(mapping, everything, affine)
        gmsh.model.mesh.clear([(2, int(slave))])
        start = int(gmsh.model.mesh.getMaxNodeTag()) + 1
        new, coords = [], []
        for offset, (node, point) in enumerate(sorted(inner.items())):
            mapping[node] = start + offset
            new.append(start + offset)
            coords.extend(self.carried(affine, point))
        if new:
            gmsh.model.mesh.addNodes(2, int(slave), new, coords)
        types, _tags, nodes = gmsh.model.mesh.getElements(2, int(master))
        moved_nodes = [[mapping[int(node)] for node in group]
                       for group in nodes]
        mine = self.first_normal(types, moved_nodes)
        flip = (facing is not None and mine is not None
                and sum(a * b for a, b in zip(mine, facing)) < 0)
        for etype, group in zip(types, moved_nodes):
            width = gmsh.model.mesh.getElementProperties(etype)[3]
            rows = [group[index:index + width]
                    for index in range(0, len(group), width)]
            if flip:
                rows = [[row[0]] + row[1:][::-1] for row in rows]
            gmsh.model.mesh.addElementsByType(
                int(slave), etype, [], [node for row in rows for node in row])
        return {slave_node: master_node for master_node, slave_node
                in mapping.items()}

    def pair_rebuilt_edges(self, master, slave, affine, theirs, rim,
                           mapping):
        """Pair what is left of a rebuilt face's edge by its order along it.

        DP-7617. An edge between the periodic side and another patch without
        a layer runs from one column top to the next, and beside a curved
        wall those lean apart (`stack_pairing`), so its nodes do too: by more
        than the layer slack near the wall. Such a stretch starts and ends on
        nodes already paired; where the slave has a stretch of as many nodes
        between the partners of those two, the nodes go together in order. No
        node may be further off than the ends that lean, or half a spacing:
        an edge that differs for any other reason is not a pair. *mapping* is filled in place, and left alone where nothing fits.
        """
        taken = set(mapping.values())
        there = self.open_stretches(slave, lambda node: node not in taken)
        for stretch in self.open_stretches(master,
                                           lambda node: node not in mapping):
            ends = mapping[stretch[0]], mapping[stretch[-1]]
            moved = [self.carried(affine, theirs[node]) for node in stretch]
            apart = {}
            for other in there:
                for way in (other, other[::-1]):
                    if (len(way) == len(stretch)
                            and (way[0], way[-1]) == ends):
                        gaps = [math.dist(one, rim[node])
                                for one, node in zip(moved, way)]
                        if max(gaps[1:-1]) <= (max(gaps[0], gaps[-1])
                                               + self.layer_slack()
                                               + self.model_reach()):
                            apart[max(gaps)] = way
            spacing = min(math.dist(one, two)
                          for one, two in zip(moved, moved[1:]))
            if apart and min(apart) <= 0.5 * spacing:
                mapping.update(zip(stretch[1:-1], apart[min(apart)][1:-1]))

    def open_stretches(self, tag, is_open):
        """The runs of open nodes along a face's edge, with both ends."""
        beside = {}
        for edge, faces in self.faces_by_edge(tag).items():
            if len(faces) == 1:
                one, two = edge
                beside.setdefault(one, []).append(two)
                beside.setdefault(two, []).append(one)
        stretches, done = [], set()
        for start in beside:
            if is_open(start):
                continue
            for node in beside[start]:
                if not is_open(node) or node in done:
                    continue
                stretch = [start]
                while is_open(node) and node not in done:
                    done.add(node)
                    stretch.append(node)
                    following = [item for item in beside[node]
                                 if item != stretch[-2]]
                    if len(following) != 1:
                        break
                    node = following[0]
                if not is_open(node):
                    stretches.append(stretch + [node])
        return stretches

    def snap_rebuilt_edges(self, mapping, points, affine):
        """Move a copied side's edge nodes onto their master's image.

        DP-6680. A face the layer rebuilt over two bare patches has edges of
        its own between them (`rebuild_touching_unextruded`), which no wall
        pairs. Their nodes come within the layer slack of the master's image
        but not onto it: MEASURED on the FoamCAD sector (Gmsh 4.15.2), 104 of
        1743 slave nodes sat microns off, so 210 of 3324 faces did not
        correspond. They are moved now, before the volume pass meshes the
        faces beside them. A node on a layer strip is not: the volume pass
        extrudes off it, and `declare_periodic_strips` snaps it afterwards.
        """
        exact = self.model_reach()
        held = set()
        for strip in getattr(self, 'layer_laterals', ()) or ():
            held.update(self.surface_nodes(int(strip)))
        for master_node, slave_node in mapping.items():
            if slave_node in held:
                continue
            target = self.carried(affine, points[master_node])
            here = self.gmsh.model.mesh.getNode(int(slave_node))[0]
            if math.dist(here, target) > exact:
                self.gmsh.model.mesh.setNode(int(slave_node), target, [])

    def first_normal(self, types, nodes):
        """The normal of the first element, or None for an empty surface."""
        for _etype, group in zip(types, nodes):
            if len(group) < 3:
                continue
            points = [self.gmsh.model.mesh.getNode(int(node))[0]
                      for node in list(group)[:3]]
            u = [points[1][k] - points[0][k] for k in range(3)]
            v = [points[2][k] - points[0][k] for k in range(3)]
            return [u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2],
                    u[0] * v[1] - u[1] * v[0]]
        return None
