"""The names and scopes follow the window's geometry build (DP-5716).

The import resolves every prepared identity to a Gmsh tag and names it
(``ScopeStage.resolve_scopes``). A geometry build made after it -- the
``geometry`` hook of the batch run, a ``session.build`` in the resident
session -- can delete those entities and make new ones, and OpenCASCADE gives
the new ones the freed numbers. MEASURED on the kept pipe (three walls
``pipe_wall1..3``): delete the volume, a rectangle, ``case_2d`` on it; the
slab's faces 1-3 were then named ``pipe_wall1..3`` from the import, the
layers asked for on those walls grew on the slab and the mesh was refused
(520 elements at the hard floor of gamma, 9,858 layer cells).

So a build is followed the way healing and the duplicate fusion are: every
surface and volume is fingerprinted (bounding box and size) before it and
after it. An entity whose fingerprint is unchanged keeps its identity and
name; one that moved to another tag with the same fingerprint follows it; one
with none is gone, and its name with it. A new entity takes its name from
the physical group the build made over it (``front``/``back``/``sides``,
``fluid``), else the generated ``face_<tag>`` (``fillet1``,
``chamfer1`` for a face a fillet or a chamfer made, DP-9268). Nothing is ever named by a tag
the model reused.

A fillet, a chamfer, a defeature and a Boolean leave most faces of a body
where they are, only smaller (DP-8324): ``kept_faces`` finds those again, and
they are followed like the others. Every piece of a face keeps its name. A
face made of two has the name of the inlet or other condition among them,
else of the larger part. What such a step makes new never gets a name that
another face has or had.
"""
from __future__ import annotations

import re

from quantities import names_text

from . import kept_faces


def _rounded(value) -> float:
    return float('%.6e' % float(value))


class BuildFollowStage:
    #: Set by :meth:`follow_geometry_build` once a build changed the model:
    #: from then on the names below are the model's names, and the job's
    #: tag-keyed ``surfaceNames``/``volumeNames`` are never read.
    geometry_built = False

    def _build_state(self):
        if not hasattr(self, 'build_surface_names'):
            #: Surface tag -> the name it carried before the build.
            self.build_surface_names: dict[int, str] = {}
            self.build_volume_names: dict[int, str] = {}
            #: ``(dim, tag)`` -> the physical group the build put it in.
            self.build_group_names: dict[tuple, str] = {}
            #: Surface tag -> ``(the window's name for it, the group's name
            #: at that moment)``, of the rows of the job that fit it.
            self.window_surface_names: dict[int, tuple] = {}
            #: The rows of the job no surface of this model has fitted yet.
            self.window_names_left = [
                dict(row) for row in self.job.get('builtSurfaces') or ()]
            #: Volume tag -> the name a person gave it in the window.
            self.window_volume_names: dict[int, str] = {}
            #: Patch names whose every surface the build took away.
            self.build_replaced_names: list[str] = []
            self.build_dropped_scopes: list[str] = []
            #: DP-8143. Surface tag -> the name it was imported under.
            self.build_imported_names: dict[int, str] = {}
            #: The layer patches dropped because the build replaced them.
            self.layer_patches_replaced: list[str] = []

    # -- fingerprints ------------------------------------------------------ #

    def build_signatures(self) -> dict:
        """``{(dim, tag): fingerprint}`` of every surface and volume.

        The bounding box and the area or volume: what stays the same for an
        entity a build left alone, whatever kernel made it.
        """
        gmsh = self.gmsh
        signatures = {}
        for dim in (2, 3):
            for _d, tag in gmsh.model.getEntities(dim):
                try:
                    box = gmsh.model.getBoundingBox(dim, tag)
                except Exception:                        # noqa: BLE001
                    continue
                try:
                    mass = _rounded(gmsh.model.occ.getMass(dim, tag))
                except Exception:                        # noqa: BLE001
                    mass = None
                signatures[(int(dim), int(tag))] = (
                    tuple(_rounded(v) for v in box), mass)
        return signatures

    def build_snapshot(self, shaped=()) -> dict:
        """What the model holds before a build step: fingerprints, names.

        *shaped*: the faces of the bodies the step cuts back (DP-8324).
        """
        self._build_state()
        gmsh = self.gmsh
        if shaped:
            self.take_build_groups()        # a person's since the last step
        surfaces = [int(t) for _d, t in gmsh.model.getEntities(2)]
        volumes = [int(t) for _d, t in gmsh.model.getEntities(3)]
        names, bare = {}, set()
        for tag in surfaces:
            name, known = self.surface_patch_name(tag)
            if not known:
                bare.add(tag)
            if known or shaped:
                names[tag] = name
        return {'signatures': self.build_signatures(),
                'surfaces': names,
                'volumes': {tag: self.region_name(tag) for tag in volumes
                            if self.region_name(tag)},
                'groups': self._group_keys(),
                'faces': kept_faces.sample(gmsh, shaped),
                # numbered faces of other bodies (the tool of a cut): no
                # person named them, so their going is not told
                'untold': bare - set(shaped),
                'bounds': {tag: self._faces_of(tag) for tag in volumes}
                if shaped else {},
                'members': self._group_members() if shaped else {}}

    def _group_members(self) -> dict:
        model = self.gmsh.model
        return {(int(dim), int(group)): (
            str(model.getPhysicalName(dim, group)),
            [int(tag) for tag
             in model.getEntitiesForPhysicalGroup(dim, group)])
            for dim, group in model.getPhysicalGroups() if int(dim) in (2, 3)}

    def _follow_groups(self, snapshot, successors) -> None:
        """DP-8324. Gmsh takes a face made anew out of its groups."""
        model, now = self.gmsh.model, self._group_members()
        for (dim, group), (name, held) in snapshot['members'].items():
            wanted = sorted({tag for old in held
                             for tag in successors[dim].get(old, ())})
            if not wanted or wanted == sorted(
                    now.get((dim, group), ('', ()))[1]):
                continue
            # also one that is not listed: a group Gmsh left empty is there
            model.removePhysicalGroups([(dim, group)])
            model.addPhysicalGroup(dim, wanted, group, name)

    def _faces_of(self, volume) -> set:
        return {abs(int(tag)) for _dim, tag in self.gmsh.model.getBoundary(
            [(3, int(volume))], combined=False, oriented=False)}

    def _find_shaped(self, snapshot, successors, taken, new) -> dict:
        """DP-8324. Add the faces and bodies a step cut back to
        *successors*; ``{face: names of the other faces it is made of}``."""
        gone = {tag: rows for tag, rows in snapshot['faces'].items()
                if not successors[2].get(tag)}
        found = kept_faces.claims(
            self.gmsh, gone, [tag for dim, tag in new if dim == 2])
        names, merged = snapshot['surfaces'], {}
        conditioned = self._conditioned_names()
        for tag, olds in found.items():
            first, *rest = sorted(olds, key=lambda old: (
                names.get(old) not in conditioned, -olds[old], old))
            merged[tag] = (names.get(first), [
                names[old] for old in rest
                if names.get(old) not in (None, names.get(first))])
            for old in olds:
                successors[2].setdefault(old, []).append(tag)
            taken.add((2, tag))
        for dim, volume in new:
            if dim != 3:
                continue
            here, shares = self._faces_of(volume), {}
            for old, faces in snapshot['bounds'].items():
                share = sum(bool(here & set(successors[2].get(face, ())))
                            for face in faces)
                if share and not successors[3].get(old):
                    shares[old] = share
            best = [old for old in shares
                    if shares[old] == max(shares.values())]
            if len(best) > 1:
                best = [old for old in best if snapshot['volumes'].get(old)]
            if len(best) == 1:
                merged.setdefault('volumes', {}).setdefault(
                    best[0], []).append(volume)
                taken.add((3, volume))
        for old, volumes in merged.pop('volumes', {}).items():
            successors[3][old] = volumes
        return merged

    def _name_after_the_step(self, snapshot, new, kinds) -> None:
        """DP-9268. A face a fillet or a chamfer made is called after it,
        ``fillet1``: ``face_3`` beside the body's ``face3`` did not say which
        face was made. The faces that were there keep their names."""
        kinds = [str(kind) for kind in kinds]
        if len(kinds) != 1 or kinds[0] not in ('fillet', 'chamfer'):
            return
        used = ({str(name) for name in snapshot['surfaces'].values()}
                | {str(name) for name in self.build_group_names.values()}
                | set(self.build_replaced_names)
                | set(self.build_surface_names.values()))
        number = 0
        for dim, tag in sorted(new):
            if dim != 2 or self._own_surface_name(tag):
                continue
            number += 1
            while f'{kinds[0]}{number}' in used:
                number += 1
            self.build_surface_names[tag] = f'{kinds[0]}{number}'

    def _name_what_is_new(self, snapshot, new) -> None:
        """DP-8324. OpenCASCADE gives a new face the number of an old one:
        a face named by its number must not take that one's name over."""
        used = ({str(name) for name in snapshot['surfaces'].values()}
                | set(self.build_replaced_names)
                | set(self.build_surface_names.values()))
        number = max((tag for dim, tag in new if dim == 2), default=0)
        for dim, tag in new:
            if dim != 2 or f'face_{tag}' not in used \
                    or self._own_surface_name(tag):
                continue
            number += 1
            while f'face_{number}' in used:
                number += 1
            self.build_surface_names[tag] = f'face_{number}'

    def _group_keys(self) -> set:
        try:
            return {(int(d), int(t))
                    for d, t in self.gmsh.model.getPhysicalGroups()}
        except Exception:                                # noqa: BLE001
            return set()

    # -- following --------------------------------------------------------- #

    def follow_geometry_build(self, snapshot, kinds=()) -> dict:
        """Carry identities and names across one or more build steps.

        Returns what changed: ``{'replaced': [...], 'new': n, ...}``, empty
        when the build left every surface and volume as it was.
        """
        self._build_state()
        # DP-5717. The presets run so far, for `one_cell_thick_build`.
        self.build_kinds = sorted(set(getattr(self, 'build_kinds', None)
                                      or ()) | {str(k) for k in kinds})
        before = snapshot['signatures']
        after = self.build_signatures()
        successors = {2: {}, 3: {}}
        taken = set()
        for key, signature in before.items():
            if after.get(key) == signature:
                successors[key[0]][key[1]] = [key[1]]
                taken.add(key)
        loose: dict = {}
        for key, signature in after.items():
            if key not in taken:
                loose.setdefault(signature, []).append(key)
        for key, signature in sorted(before.items()):
            if key in taken:
                continue
            candidates = [c for c in loose.get(signature, ())
                          if c[0] == key[0] and c not in taken]
            if len(candidates) == 1:
                successors[key[0]][key[1]] = [candidates[0][1]]
                taken.add(candidates[0])
        new = [key for key in after if key not in taken]
        merged = {}
        if snapshot.get('faces'):
            merged = self._find_shaped(snapshot, successors, taken, new)
            new = [key for key in new if key not in taken]
        gone = [key for key in before
                if not successors[key[0]].get(key[1])]
        moved = any(succ != [tag] for dim in successors
                    for tag, succ in successors[dim].items())
        groups_now = self._group_keys() - set(snapshot.get('groups') or ())
        if not (new or gone or moved or groups_now):
            return {}
        imported = (self.build_imported_names if self.geometry_built
                    else snapshot['surfaces'])
        self.geometry_built = True
        for dim in (2, 3):
            self.retarget_entities('geometry_build', successors[dim],
                                   dimensions=(dim,))

        def carry(table, dim):
            out = {}
            for tag, name in table.items():
                for new_tag in successors[dim].get(int(tag), ()):
                    out.setdefault(int(new_tag), name)
            return out

        def carry_surfaces(table):
            out = carry(table, 2)
            for tag, (name, _others) in merged.items():
                if tag in out and name in table.values():
                    out[tag] = name
            return out

        self.build_imported_names = carry_surfaces(imported)
        self.build_surface_names = carry_surfaces(snapshot['surfaces'])
        self.build_volume_names = carry(snapshot['volumes'], 3)
        self.window_surface_names = carry(self.window_surface_names, 2)
        self.window_volume_names = carry(self.window_volume_names, 3)
        self.entity_surface_names = carry(self.entity_surface_names, 2)
        self.entity_volume_names = carry(self.entity_volume_names, 3)
        self.merged_surface_names = carry(self.merged_surface_names, 2)
        self.generated_names = carry(self.generated_names, 2)
        for tag, (_name, others) in merged.items():
            held = self.merged_surface_names.setdefault(tag, [])
            held.extend(name for name in others if name not in held)
            if not held:
                del self.merged_surface_names[tag]
        kept = set(self.build_surface_names.values())
        replaced = sorted({name for tag, name in snapshot['surfaces'].items()
                           if not successors[2].get(int(tag))
                           and tag not in snapshot.get('untold', ())} - kept)
        self.build_replaced_names = sorted(
            set(self.build_replaced_names) | set(replaced))
        dropped = self._follow_scopes(successors)
        self.build_dropped_scopes = sorted(
            set(self.build_dropped_scopes) | set(dropped))
        if snapshot.get('faces'):
            self._follow_groups(snapshot, successors)
        self.take_build_groups()
        if snapshot.get('faces'):
            self._name_after_the_step(snapshot, new, kinds)
            self._name_what_is_new(snapshot, new)
        record = {'replaced': list(self.build_replaced_names),
                  'newSurfaces': sum(1 for d, _t in new if d == 2),
                  'newVolumes': sum(1 for d, _t in new if d == 3),
                  'droppedScopes': list(self.build_dropped_scopes),
                  'groups': sorted(set(self.build_group_names.values())),
                  'surfaces': self.built_surfaces(after),
                  'volumes': self.built_volumes(after)}
        self.statistics['geometryBuild'] = record
        if replaced:
            self.warnings.append(
                'the geometry build replaced the surfaces named '
                + names_text(replaced) + '; those names are no longer on the '
                'model, and the new surfaces are named from the groups the '
                'build made')
        return record

    def _follow_scopes(self, successors) -> list:
        """The scope maps after the build; returns the tokens left empty."""
        scoped = self.job.get('scopeEntities') or {}
        lost = []
        if self.entity_tags and (scoped.get('surfaces')
                                 or scoped.get('volumes')):
            self.scope_surfaces, missing = self._scopes_by_identity(
                scoped.get('surfaces') or {}, 'surface')
            self.scope_volumes, absent = self._scopes_by_identity(
                scoped.get('volumes') or {}, 'volume')
            return missing + absent
        for dim, table in ((2, self.scope_surfaces), (3, self.scope_volumes)):
            for token in list(table):
                tags = sorted({t for tag in table[token]
                               for t in successors[dim].get(int(tag), ())})
                if tags:
                    table[token] = tags
                else:
                    del table[token]
                    lost.append(str(token))
        return lost

    def take_build_groups(self) -> dict:
        """Read the physical groups on the model (the build's, and any the
        group table renamed since) as names of the entities they hold."""
        self._build_state()
        if not self.geometry_built:
            return {}
        gmsh = self.gmsh
        names: dict[tuple, str] = {}
        tags: dict[tuple, int] = {}
        try:
            groups = gmsh.model.getPhysicalGroups()
        except Exception:                                # noqa: BLE001
            groups = ()
        for dim, group in groups:
            if int(dim) not in (2, 3):
                continue
            label = str(gmsh.model.getPhysicalName(dim, group)).strip()
            if not label:
                continue
            for tag in gmsh.model.getEntitiesForPhysicalGroup(dim, group):
                names.setdefault((int(dim), int(tag)), label)
                tags.setdefault((int(dim), int(tag)), int(group))
        self.build_group_names = names
        self.build_group_tags = tags
        return names

    def _own_surface_name(self, tag):
        """What the build itself calls surface *tag*, or ``None``."""
        return (self.build_group_names.get((2, tag))
                or self.build_surface_names.get(tag)
                or self.generated_names.get(tag))

    def take_window_names(self) -> None:
        """DP-7986. Give the window's names to the surfaces they were given to.

        The window numbered its surfaces on its own model, which is not
        always numbered as this one. A row of the job that carries the box
        and the area of its surface names the surface that has them, whatever
        its number. The rows that fit nothing that way (a case saved without
        them, a scale changed since) go by number, and only when the two
        models have the same surfaces and differ in the names of groups
        alone; else they stay in ``window_names_left``. Asked once every
        step is played: a group a later step makes is not on the model yet.
        """
        self._build_state()
        self._take_window_volumes()
        left = self.window_names_left
        if not left or not self.geometry_built:
            return
        self.take_build_groups()
        here = {tag: signature for (dim, tag), signature
                in self.build_signatures().items() if dim == 2}

        def fits(row, tag):
            box, size = here[tag]
            told = [float(v) for v in row['box']]
            slack = 1e-9 + 2e-6 * max(map(abs, (*told, *box)))
            if any(abs(a - b) > slack for a, b in zip(told, box)):
                return False
            area = row.get('size')
            return (area is None or size is None
                    or abs(float(area) - size) <= 1e-4 * abs(size) + 1e-15)

        def take(row, tag):
            if not self._named_by_the_import(row, tag):
                self.window_surface_names[tag] = (
                    str(row['name']), self.build_group_names.get((2, tag)))

        rest = []
        for row in left:
            tag = int(row['tag'])
            if not row.get('box'):
                rest.append(row)
                continue
            if tag not in here or not fits(row, tag):
                same = [t for t in here if fits(row, t)]
                tag = same[0] if len(same) == 1 else None
            if tag is None:
                rest.append(row)
            else:
                take(row, tag)
        told = {int(row['tag']) for row in self.job['builtSurfaces']}
        if rest and told == set(here) and all(
                row.get('group') is not None
                or self._named_by_the_import(row, int(row['tag']))
                or str(row['name']) == str(
                    self._own_surface_name(int(row['tag']))
                    or f"face_{int(row['tag'])}") for row in rest):
            for row in rest:
                take(row, int(row['tag']))
            rest = []
        self.window_names_left = rest

    def _named_by_the_import(self, row, tag) -> bool:
        """DP-8377. Whether surface *tag* has its name from the imported
        geometry, not from a group: a row saved before the surface was
        renamed there holds the old one, and this job has the new one."""
        return (self.build_imported_names.get(tag)
                in self.declared_surface_names()
                and not row.get('own')
                and (row.get('group') is None
                     or row['name'] == row.get('imported')))

    def _take_window_volumes(self) -> None:
        """DP-8064. The same for the volumes a person put in a group; the
        group made last, the last in the job, has a volume of two."""
        rows = self.job.get('builtVolumes') or ()
        if not rows or not self.geometry_built:
            return
        boxes = {tag: box for (dim, tag), (box, _size)
                 in self.build_signatures().items() if dim == 3}

        def fits(row, tag):
            told, box = [float(v) for v in row['box']], boxes[tag]
            slack = 1e-9 + 2e-6 * max(map(abs, (*told, *box)))
            return all(abs(a - b) <= slack for a, b in zip(told, box))

        self.window_volume_names = {}
        self.window_volumes_left = []
        for row in rows:
            there = [tag for tag in boxes if fits(row, tag)]
            tag = (int(row['tag']) if int(row['tag']) in there
                   else there[0] if len(there) == 1 else None)
            if tag is None:
                self.window_volumes_left.append(str(row['name']))
            else:
                self.window_volume_names[tag] = str(row['name'])

    def report_window_names(self) -> None:
        """DP-7986. Say it when the names saved in the window do not fit the
        model this run built: they are left out, never put on another face."""
        self._build_state()
        volumes = sorted(set(getattr(self, 'window_volumes_left', None) or ()))
        if self.geometry_built and volumes:
            self.warnings.append(
                'Not in this mesh: the volume groups %s, whose volumes are '
                'not in the model of this run. Pick their volumes again on '
                'Geometry.' % names_text(volumes))
        left = self.window_names_left
        if not self.geometry_built or not left:
            return
        present = {self.surface_patch_name(int(tag))[0]
                   for _d, tag in self.gmsh.model.getEntities(2)}
        missing = sorted(
            name for name in {str(row['name']) for row in left} - present
            if not re.fullmatch(r'face_\d+', name))
        self.warnings.append(
            'The surface names saved with the geometry build do not fit the '
            'model of this run (%d of %d surfaces), so those surfaces are '
            'named as the build itself names them.%s Check the patches of '
            'this mesh. To renew the saved names, unlock Geometry and choose '
            'Show model for picking.' % (
                len(left), len(self.job['builtSurfaces']),
                ' Not in this mesh: %s.' % names_text(missing)
                if missing else ''))

    def _names_of_a_person(self) -> set:
        return {str(row['name']) for row in self.job.get('builtSurfaces')
                or () if row.get('own')}

    def report_inner_window_names(self, named) -> None:
        """DP-8064. Say it when the person named surfaces that bound no
        volume from outside: only a surface role puts those in the mesh."""
        self._build_state()
        inner = sorted(({
            str(name) for name, _group in self.window_surface_names.values()}
            & self._names_of_a_person()) - set(named))
        if self.geometry_built and inner:
            self.warnings.append(
                'Not in this mesh: %s. The surfaces of that name lie between '
                'two volumes or on none, so they are no boundary of the '
                'mesh.' % names_text(inner))

    def built_surfaces(self, signatures=None) -> list:
        """DP-5717. ``[{'tag', 'name', 'group', 'box', 'size'}]`` for every
        surface of a built model, named as the run will name its patch: what
        the window lists in place of the prepared patches. The box and the
        area say which surface it is on a model numbered otherwise;
        ``imported`` is the name it came with, where the build did not make
        it (DP-8143)."""
        tags = getattr(self, 'build_group_tags', None) or {}
        if signatures is None:
            signatures = self.build_signatures()
        rows = []
        for _d, tag in self.gmsh.model.getEntities(2):
            tag = int(tag)
            rows.append({'tag': tag, 'name': self.built_surface_name(tag)[0],
                         'group': tags.get((2, tag))})
            if tag in self.build_imported_names:
                rows[-1]['imported'] = self.build_imported_names[tag]
            if (2, tag) in signatures:
                box, size = signatures[(2, tag)]
                rows[-1].update(box=list(box), size=size)
        return rows

    def built_volumes(self, signatures) -> list:
        """DP-8105. ``[{'tag', 'name', 'box', 'size'}]`` for every volume of
        a built model, named as the run names its region."""
        return [{'tag': tag, 'name': self.region_name(tag) or f'volume_{tag}',
                 'box': list(box), 'size': size}
                for (dim, tag), (box, size) in signatures.items() if dim == 3]

    def clear_build_groups(self) -> None:
        """Take the build's surface and volume groups off the model before
        the run names its own, so a patch is one group, not two."""
        if not self.geometry_built:
            return
        gmsh = self.gmsh
        try:
            groups = [(int(d), int(t)) for d, t
                      in gmsh.model.getPhysicalGroups() if int(d) in (2, 3)]
        except Exception:                                # noqa: BLE001
            return
        if groups:
            gmsh.model.removePhysicalGroups(groups)

    # -- names on a built model -------------------------------------------- #

    def built_surface_name(self, tag):
        """``(name, known)`` of surface *tag* on a built model."""
        tag = int(tag)
        self._build_state()
        # DP-5725: the window's name for a built surface (a group-table
        # rename since the build included) comes first. DP-7986: only where
        # its row fits this surface, and until its group is renamed again.
        renamed, group = self.window_surface_names.get(tag, (None, None))
        if renamed and self.build_group_names.get((2, tag)) not in (
                None, group):
            renamed = None
        if 'builtSurfaces' not in self.job:
            renamed = (self.job.get('builtSurfaceNames') or {}).get(str(tag))
        named = renamed or self._own_surface_name(tag)
        return (str(named) if named else f'face_{tag}'), bool(named)

    def region_name(self, tag) -> str:
        """The name of volume *tag*, or ``''`` when nothing names it."""
        tag = int(tag)
        if self.geometry_built:
            self._build_state()
            return str(self.window_volume_names.get(tag)
                       or self.build_group_names.get((3, tag))
                       or self.build_volume_names.get(tag) or '')
        return str(self.entity_volume_names.get(tag)
                   or (self.job.get('volumeNames') or {}).get(str(tag))
                   or '')

    def region_key(self, tag):
        """What volume *tag* is a part of: the same for the halves of one body.

        DP-7400. The body the import recorded, never its name: two bodies
        that carry one name are two regions. On a built model the build's
        groups say what is one region, and Gmsh keeps one group per name.
        """
        tag = int(tag)
        if self.geometry_built:
            return ('name', self.region_name(tag) or f'volume_{tag}')
        return next((('body', identity) for identity, record
                     in sorted(self.entity_tags.items())
                     if record.get('kind') == 'volume'
                     and tag in {int(part) for part in record['tags']}),
                    ('volume', next(
                        (int(whole) for whole, parts
                         in self.section_parts.items() if tag in parts),
                        tag)))

    def replaced_layer_patches(self, wanted, asked, mode_all, present):
        """*wanted* without the patches the build took away.

        A ticked wall the build replaced is dropped and remembered, never
        re-bound to a surface that now has its tag. DP-8130, DP-8143: "every
        eligible wall" is every one of the model, imported or built, as the
        page says; the list (*asked*) is then only a record.
        """
        self._build_state()
        if not self.geometry_built:
            return set(wanted)
        wanted = set(wanted)
        if mode_all:
            if wanted:
                return wanted
            wanted = set(asked)         # none is left: say what became of them
        # DP-8084: a wall ticked under the name it had before a person put
        # its surface in another group is still that wall
        for row in self.job.get('builtSurfaces') or ():
            name, was = str(row['name']), set(row.get('was') or ()) & wanted
            if was and name in present:
                wanted = (wanted - (was - set(present))) | {name}
        replaced = set(self.build_replaced_names)
        gone = sorted(n for n in wanted if n in replaced and n not in present)
        self.layer_patches_replaced = sorted(
            set(getattr(self, 'layer_patches_replaced', None) or ()) | set(gone))
        return set() if mode_all else wanted - set(gone)

    def with_categories(self, names) -> list:
        """``(patch name, category)`` of *names*, as the window lists them:
        DP-8143, a surface the build made is a wall unless it was named or
        declared as something else."""
        categories = dict(self.job.get('surfaceCategories') or {})
        if getattr(self, 'geometry_built', False):
            categories = {**(self.job.get('builtCategories') or {}),
                          **categories}
        # DP-9111. No layer grows on the outer domain, whatever a side of it
        # is called or is.
        from farfield_primitives import FAR_FIELD, side_categories
        farfield = (getattr(self, 'intent', None) or {}).get('farfield') or {}
        if farfield.get('enabled') and farfield.get('eachSide'):
            categories.update(dict.fromkeys(
                side_categories(farfield), FAR_FIELD))
        return [(name, categories.get(name, '')) for name in names]

    #: The build presets that leave a mesh one cell thick (DP-5717).
    ONE_CELL_PRESETS = ('case_2d', 'axisymmetric_wedge')

    def one_cell_thick_build(self) -> list:
        """DP-5717. The patches of a built model that make it one cell
        thick -- the front/back a 2D-case or wedge preset declared -- or
        ``[]``. Read from the roles the job carries (``surfaceCategories``
        ``empty``/``wedge``), else from the build steps it followed."""
        if not self.geometry_built:
            return []
        categories = self.job.get('surfaceCategories') or {}
        names = sorted({self.surface_patch_name(tag)[0]
                        for _d, tag in self.gmsh.model.getEntities(2)})
        declared = [name for name in names
                    if str(categories.get(name, '')).lower()
                    in ('empty', 'wedge')]
        if declared:
            return declared
        kinds = set(getattr(self, 'build_kinds', None) or ())
        if kinds & set(self.ONE_CELL_PRESETS):
            return ([name for name in names if name in ('front', 'back')]
                    or ['front', 'back'])
        return []

    def one_cell_layers_note(self, declared) -> str:
        # DP-5718. Reached only when no ticked wall meets those faces: the
        # layer of such a case grows in its plane, off the shared edges.
        return ('the geometry build made a mesh one cell thick (%s), and no '
                'ticked wall meets those faces, so no layer was grown: the '
                'layer of such a case grows in its plane, off the edges a '
                'wall shares with them. Tick the walls around the section, '
                'or turn boundary layers off.' % names_text(declared))

    def layers_replaced_note(self) -> str:
        names = names_text(self.layer_patches_replaced)
        return ('the geometry build replaced ' + names + ', the surfaces '
                'the boundary layers were asked for on, so no layer was '
                'grown. Choose walls of the built model on the Layers page, '
                'or turn boundary layers off.')
