"""Points, curves and surfaces inside a volume that grows boundary layers.

A surface that bounds no volume is no wall, so no layer stands on it
(DP-7812). What is embedded in a volume is embedded again in the core the
layer step builds in its place (DP-7815): the carve deletes the volume, and
the embedding went with it.
"""
from __future__ import annotations

from layer_targets import MODE_ALL_WALLS, MODE_SELECTED, normalise_mode
from quantities import agreeing, names_text

from .common import LayerPlanRefusal
from .roles import embed_rows

#: Samples along a curve, and along each direction of a surface.
SAMPLES = 25
_WORDS = ('point', 'curve', 'surface', 'volume')


def _words(dim, tags) -> str:
    """``curve 13`` or ``points 9, 10``."""
    return (agreeing(len(tags), _WORDS[dim], _WORDS[dim] + 's') + ' '
            + names_text(str(tag) for tag in tags))


class EmbeddedStage:
    def _role_sheet_tags(self) -> set:
        """The surfaces an internal face or a baffle of the job names."""
        found = set(self.embedded_sheet_pieces())
        named = self.role_surfaces('internalFace', 'blockingBaffle')
        scopes = self.import_time_scopes() if named else {}
        for surface in named:
            found |= {int(tag) for tag in scopes.get(
                str(surface.get('scope') or '')) or ()}
        return found

    def loose_surfaces(self, surfaces, volumes) -> set:
        """The *surfaces* that bound none of the *volumes* and have no role.

        DP-7812. MEASURED (a box, a rectangle inside it, three layers on the
        walls): the rectangle was taken for a wall, its prisms were laid over
        the cells of the core, and the SU2 mesh had 22 faces with three cells
        on them and 0.4 % too much volume.
        """
        try:
            owners = self.surface_owners(volumes)
            alone = {int(tag) for tag in surfaces
                     if owners and int(tag) not in owners
                     # The volume's list and the surface's own answer agree.
                     and not len(self.gmsh.model.getAdjacencies(
                         2, int(tag))[0])}
        except Exception:                                    # noqa: BLE001
            return set()
        return alone - self._role_sheet_tags() if alone else set()

    def leave_loose_surfaces_bare(self, loose, chosen) -> None:
        """Say which of the *loose* surfaces were *chosen* for layers."""
        bare = sorted(loose & {int(tag) for tag in chosen})
        if not bare:
            return
        names = sorted({self.surface_patch_name(tag)[0] for tag in bare})
        note = ('no boundary layer on ' + names_text(names) + ': '
                + agreeing(len(names), 'it bounds', 'they bound')
                + ' no volume')
        if len(bare) == len(chosen):
            raise LayerPlanRefusal(
                'boundary layers were asked for on ' + names_text(names)
                + ' and on nothing else, and '
                + agreeing(len(names), 'it bounds', 'they bound')
                + ' no volume, so there is no wall to grow a layer on. '
                'Choose the walls of the volume, or turn boundary layers '
                'off.')
        self.ledger.record('gmsh/boundaryLayers/looseSurfacesBare',
                           len(bare), len(bare), note=note)
        self.warnings.append(note)

    def layers_without_sheets(self, layers, volumes) -> dict:
        """*layers* without the sheets that lie inside one of the *volumes*.

        DP-7873. MEASURED (a duct, a fan clear of its walls, both ticked):
        prisms were laid on the fan over the cells of the core, and the mesh
        was not published: 544 boundary faces, 520 of them named. Such a fan,
        porous face, baffle or internal face bounds nothing, so it is left
        bare and named. One that cuts the volume in two, or that two bodies
        share, bounds the parts and is judged as any wall between volumes.
        DP-8061: one that stands on a wall divides nothing by itself. The
        volume is cut along the rest of its plane (DP-7400) for the mesher's
        sake, so it is left bare and named as well.
        """
        fold = self._fold_patch_name
        inside = {}
        for piece in self.embedded_sheet_pieces():
            name = str(self._piece_surface(piece).get('name') or '')
            inside[fold(name)] = name
        roles = self.role_surfaces('internalFace', 'blockingBaffle')
        if roles:
            scopes, owners = self.import_time_scopes(), self.surface_owners(
                volumes)
            declared = {fold(name) for name in self.declared_surface_names()}
            cuts = list(self.section_faces(owners, volumes).values())
            bounding = {alias for tag, own in owners.items()
                        if set(own) not in cuts
                        for alias in (tag, self.surface_origin.get(tag, tag))}
            for surface in roles:
                tags = [int(tag) for tag in scopes.get(
                    str(surface.get('scope') or '')) or ()]
                if not tags or bounding & set(tags):
                    continue
                name = str(surface.get('name') or '')
                inside[fold(name)] = name
                for tag in tags:
                    # The number a surface goes by is accepted for its name.
                    alias = fold(f'face_{self.surface_origin.get(tag, tag)}')
                    if alias not in declared:
                        inside[alias] = name
        patches = [str(item) for item in layers.get('patches') or ()]
        stacks = [dict(row) for row in layers.get('stacks') or ()]
        # Under "every eligible wall" the list is only a record.
        listed = normalise_mode(layers.get('patchMode')) != MODE_ALL_WALLS
        asked = [*(patches if listed else ()),
                 *(str(row.get('patch') or '') for row in stacks)]
        names = sorted({inside[fold(name)] for name in asked
                        if fold(name) in inside})
        if not names:
            return layers
        left = [name for name in patches if fold(name) not in inside]
        rows = [row for row in stacks
                if fold(row.get('patch') or '') not in inside]
        why = (agreeing(len(names), 'it lies', 'they lie')
               + ' inside the volume and '
               + agreeing(len(names), 'is not a wall', 'are not walls')
               + ' of it')
        if listed and not left and not rows:
            raise LayerPlanRefusal(
                'boundary layers were asked for on ' + names_text(names)
                + ' and on nothing else, and ' + why + ', so there is no '
                'wall to grow a layer on. Choose the walls of the volume, or '
                'turn boundary layers off.')
        note = 'no boundary layer on ' + names_text(names) + ': ' + why
        self.ledger.record('gmsh/boundaryLayers/sheetsBare', len(names),
                           len(names), note=note)
        self.warnings.append(note)
        layers = {**layers, 'patches': left}
        if stacks:
            layers['stacks'] = rows
        if listed:
            layers['patchMode'] = MODE_SELECTED
        return layers

    # -- what is embedded ------------------------------------------------- #

    def embedded_before_layers(self, carved, surfaces, selected, thickness,
                               kept=()) -> list[dict]:
        """What is embedded in the *carved* volumes and in their patches.

        Read before the carve. *thickness* is ``{base: height of its layer}``
        and *kept* the surfaces the layer step leaves as they are. Every
        entry says where it is embedded and, when it cannot be embedded
        again, ``why``. A curve in a surface that grows a layer is refused:
        the extrusion stops on it ("Could not find extruded node"). A point
        there is extruded with its surface.
        """
        rows = embed_rows(self.intent)
        bases = {int(tag) for tag in selected}
        for row in rows:
            dim, tag = row['into']
            if dim == 2 and tag in bases and row['dim'] == 1:
                raise LayerPlanRefusal(
                    f'entity control {row["name"]!r} (Embed) puts '
                    f'{_words(row["dim"], row["tags"])} on surface {tag}, '
                    'which grows a boundary layer: the layer cannot be grown '
                    'round it. Remove the row, or grow no layer on that '
                    'surface.')
        mesh = getattr(self.gmsh.model, 'mesh', None)
        read = getattr(mesh, 'getEmbedded', None)
        if read is None:
            return []
        named = {(row['into'], (row['dim'], tag)): row['name']
                 for row in rows for tag in row['tags']}
        roles = self._role_sheet_tags()
        kept = {int(tag) for tag in kept}
        bare = {int(tag) for tag in surfaces} - kept - bases
        found = [((3, int(volume)), (int(dim), int(tag)))
                 for volume in carved
                 for dim, tag in read(3, int(volume))
                 if not (int(dim) == 2 and int(tag) in roles)]
        found += [((2, into), (row['dim'], tag)) for row in rows
                  for dim, into in [row['into']]
                  if dim == 2 and into in bare
                  for tag in row['tags']]
        if not found:
            return []
        walls = set()
        for tag in surfaces:
            if int(tag) not in kept:
                walls |= self._closure((2, int(tag)))
        return [{'into': into, 'dim': dim, 'tag': tag,
                 'name': named.get((into, (dim, tag)), ''),
                 'why': self._too_near_a_layer(
                     (dim, tag), thickness,
                     walls if into[0] == 3 else set())}
                for into, (dim, tag) in dict.fromkeys(found)]

    def embed_after_layers(self, found, core_volumes, rebuilt) -> None:
        """Embed what :meth:`embedded_before_layers` read in what the layer
        step built: the core of each volume, the face of each patch."""
        replaced = getattr(self, 'layer_replacements', None) or {}
        again: dict = {}
        for item in found:
            dim, tag = item['into']
            if dim == 3:
                into = [core_volumes[tag]] if tag in core_volumes else []
            else:
                into = [int(face) for face in replaced.get(tag, ())
                        if int(face) in rebuilt]
                if not item['why'] and len(into) != 1:
                    item['why'] = (f'surface {tag} was replaced when the '
                                   'boundary layer was grown, and no single '
                                   'face stands for it')
            if into and not item['why']:
                again.setdefault((dim, int(into[0]), item['dim']),
                                 []).append(item)
        for (dim, into, kind), items in sorted(again.items(),
                                               key=lambda pair: pair[0]):
            self.gmsh.model.mesh.embed(
                kind, sorted({item['tag'] for item in items}), dim, into)
            for item in items:
                item['now'] = into
        told: dict = {}
        for item in found:
            told.setdefault((item['name'], item['into'], item['dim'],
                             item['why'], item.get('now')),
                            []).append(item['tag'])
        for (name, (dim, tag), kind, why, now), tags in told.items():
            what = _words(kind, sorted(tags))
            control = f'entityControl:{name or what}/afterLayers'
            asked = f'{what} in {_WORDS[dim]} {tag}'
            if why:
                self.warnings.append(
                    (f'entity control {name!r} (Embed): ' if name else '')
                    + f'{what} {agreeing(len(tags), "is", "are")} not '
                    f'embedded in the mesh: {why}. Move '
                    f'{agreeing(len(tags), "it", "them")} further from the '
                    'walls, or grow no layer there')
                self.ledger.record(control, asked, 'not embedded',
                                   applied=False, note=why)
            else:
                self.ledger.record(
                    control, asked, f'{what} in {_WORDS[dim]} {now}',
                    matched=True, note='embedded again in what the boundary '
                                       'layer built in its place')

    # -- how near a layer an entity lies ---------------------------------- #

    def _closure(self, entity) -> set:
        """*entity* and everything that bounds it, as ``(dim, tag)``."""
        found, todo = {entity}, [entity]
        while todo:
            dim, _tag = item = todo.pop()
            if dim == 0:
                continue
            for low, tag in self.gmsh.model.getBoundary(
                    [item], combined=False, oriented=False):
                below = (int(low), abs(int(tag)))
                if below not in found:
                    found.add(below)
                    todo.append(below)
        return found

    def _samples(self, entity) -> list[tuple]:
        """Points on *entity* and on its edges; none where Gmsh has no
        parametrization of it."""
        model, places = self.gmsh.model, []
        for dim, tag in self._closure(entity):
            try:
                if dim == 0:
                    flat = model.getValue(0, tag, [])
                elif dim == 1:
                    (low,), (high,) = model.getParametrizationBounds(1, tag)
                    flat = model.getValue(1, tag, [
                        low + (high - low) * step / (SAMPLES - 1)
                        for step in range(SAMPLES)])
                else:
                    low, high = model.getParametrizationBounds(2, tag)
                    flat = model.getValue(2, tag, [
                        value for one in range(1, SAMPLES)
                        for two in range(1, SAMPLES)
                        for value in (
                            low[0] + (high[0] - low[0]) * one / SAMPLES,
                            low[1] + (high[1] - low[1]) * two / SAMPLES)])
                    flat = [value for at in range(0, len(flat), 3)
                            for value in flat[at:at + 3]
                            if model.isInside(2, tag, flat[at:at + 3])]
            except Exception:                                # noqa: BLE001
                continue
            places += [tuple(float(value) for value in flat[at:at + 3])
                       for at in range(0, len(flat), 3)]
        return places

    def _too_near_a_layer(self, entity, thickness, walls) -> str:
        """Why *entity* cannot be embedded beside the layers, or ``''``."""
        if self._closure(entity) & walls:
            return ('it touches a wall, and the boundary layer is built '
                    'between that wall and the volume')
        places = self._samples(entity)
        if not places:
            return ''
        low = [min(place[axis] for place in places) for axis in range(3)]
        high = [max(place[axis] for place in places) for axis in range(3)]
        worst = None
        for base, height in thickness.items():
            try:
                box = self.gmsh.model.getBoundingBox(2, int(base))
                if any(box[axis] > high[axis] + height
                       or box[axis + 3] < low[axis] - height
                       for axis in range(3)):
                    continue
                apart = min(self._distance(place, int(base))
                            for place in places)
            except Exception:                                # noqa: BLE001
                continue
            if apart <= height * (1.0 + 1e-6) and (
                    worst is None or apart < worst[0]):
                worst = (apart, height, base)
        if worst is None:
            return ''
        return (f'it is {worst[0]:.4g} m from '
                f'{self.surface_patch_name(worst[2])[0]}, inside the '
                f'{worst[1]:.4g} m of boundary layer grown there')

    def _distance(self, place, base) -> float:
        """How far *place* is from surface *base*, its edges included."""
        model = self.gmsh.model

        def apart(near):
            return sum((near[axis] - place[axis]) ** 2
                       for axis in range(3)) ** 0.5
        near, _at = model.getClosestPoint(2, base, list(place))
        if model.isInside(2, base, list(near)):
            return apart(near)
        return min(apart(model.getClosestPoint(1, tag, list(place))[0])
                   for dim, tag in self._closure((2, base)) if dim == 1)
