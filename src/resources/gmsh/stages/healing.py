"""The explicit OCC healing pass (Plan 48 RR, DP-4009).

Moved out of ``runner_v1.py`` so the batch run and the resident session heal
the imported shapes with one function."""
from __future__ import annotations


import os
import tempfile
from contextlib import contextmanager, nullcontext

from .common import (MeshFailure)

#: What the CAD importer repairs as it reads a file.
IMPORT_REPAIRS = tuple(f'Geometry.OCC{name}' for name in (
    'SewFaces', 'MakeSolids', 'FixDegenerated', 'FixSmallEdges',
    'FixSmallFaces'))

#: What is left out of the import of a file that "Sew faces" would spoil.
FILLED, APART, SEWN = (
    IMPORT_REPAIRS, IMPORT_REPAIRS[:2], IMPORT_REPAIRS[:1])

#: DP-9451. What is left out of the import where it and "Fix small faces"
#: together leave a body open.
EDGES = ('Geometry.OCCFixSmallEdges',)


def _healer():
    try:
        import heal_leftovers
    except ImportError:
        from resources.gmsh import heal_leftovers
    return heal_leftovers


class HealingStage:
    #: Repairs `occ.healShapes` can perform, in the order its signature takes
    #: them, paired with the healing key on the page that selects each one.
    HEAL_REPAIRS = (
        ('fixDegenerated', 'fixDegenerated'),
        ('fixSmallEdges', 'fixSmallEdges'),
        ('fixSmallFaces', 'fixSmallFaces'),
        ('sewFaces', 'sewFaces'),
        ('makeSolids', 'makeSolids'),
    )

    #: DP-9185. The bodies read as they are: a repair would have filled a
    #: space inside them. ``{(dim, tag)}``.
    read_as_is = frozenset()

    #: DP-9446. Whether it was said that the sewing was left out.
    not_sewn = False

    #: DP-9448. Whether a repair took the poles off a body. They are put back
    #: when every file is read and healed: the healing pass numbers all
    #: surfaces again from 1, so none may have got another number before it.
    poles_gone = False

    #: DP-9451. Whether it was said that small edges stay in a file.
    edges_kept = False

    #: DP-9450. The bodies read with a repair on, as they are without one:
    #: ``(tag in the file, place, area, file)``.
    repaired = ()

    def _solid_volume(self, item) -> tuple:
        """The volume of the solids of the CAD file *item* as it is read
        now, whether one of them has an inner boundary, and how many there
        are."""
        gmsh = self.gmsh
        with self._own_model():
            gmsh.model.occ.importShapes(str(item))
            gmsh.model.occ.synchronize()
            solids = [tag for _dim, tag in gmsh.model.getEntities(3)]
            return (sum(gmsh.model.occ.getMass(3, tag) for tag in solids),
                    any(len(gmsh.model.occ.getSurfaceLoops(tag)[0]) > 1
                        for tag in solids), len(solids))

    @contextmanager
    def _own_model(self):
        """A model to try something in; the one that was open is open after."""
        model = self.gmsh.model
        current = model.getCurrent()
        model.add('foammesh repair check')
        try:
            yield
        finally:
            model.remove()
            model.setCurrent(current)

    @contextmanager
    def repairs_off(self, names=IMPORT_REPAIRS):
        """Read a file without the repairs *names* of the importer."""
        held = {name: self.gmsh.option.getNumber(name) for name in names}
        try:
            for name in held:
                self.gmsh.option.setNumber(name, 0)
            yield
        finally:
            for name, value in held.items():
                self.gmsh.option.setNumber(name, value)

    def sewing_spoils(self, item, healing) -> tuple:
        """The repairs to leave out of the import of *item*, because sewing
        would fill a space inside it (all) or lose a solid (sewing and making
        solids, which alone takes the poles off a ball).

        MEASURED (DP-9185, Gmsh 4.15.2, a box with a ball cut out): sewn and
        made a solid again it is the full box. A closed space of one face is
        no shell to OpenCASCADE's sewing, so no solid is made with it. The
        other repairs keep the space and take the poles off the ball, which
        then has no mesh: such a file is read with none of them.

        MEASURED (DP-9446): of a file with two separate boxes, sewn and made
        solid, Gmsh gives 12 loose surfaces and no solid, and of a ball or a
        cone no solid either. Beside another file the run went on with the
        bodies of that one alone.
        """
        gmsh = self.gmsh
        if not healing.get('sewFaces'):
            return ()
        with self.repairs_off():
            volume, hollow, solids = self._solid_volume(item)
            if not solids or not (hollow or healing.get('makeSolids')):
                return ()
            for name in ('Geometry.OCCSewFaces', 'Geometry.OCCMakeSolids'):
                gmsh.option.setNumber(name, 1)
            sewn, _hollow, left = self._solid_volume(item)
        if hollow and sewn > volume * (1 + 1e-6):
            return FILLED
        return APART if healing.get('makeSolids') and left < solids else ()

    def left_out(self, sources, healing) -> list:
        """What to leave out of the import of each of *sources*.

        DP-9449. Sewn and not made solid again, every body is a set of loose
        faces, and a run without a solid says so. One file with a space inside
        keeps its solid, and the run then went on with that one alone: beside
        it no solid is sewn apart.
        """
        spoils = [self.sewing_spoils(item, healing) for item in sources]
        if FILLED not in spoils or healing.get('makeSolids'):
            return spoils
        for index, item in enumerate(sources):
            if not spoils[index]:
                with self.repairs_off():
                    if self._solid_volume(item)[2]:
                        spoils[index] = SEWN
        return spoils

    def poles_spoiled(self, item, healing, left_out=()):
        """Whether *item* has to be read with no repair, because it has poles
        that cannot be put back after one, or no body of it stays sound.

        MEASURED (DP-9448, Gmsh 4.15.2): any one repair takes the lines of no
        length off a ball (its poles) and a cone (its tip), and the face then
        has no mesh. :meth:`settle_repairs` makes them again. Of a ball cut in
        half a repair also changes the volume; that one is read as it is. So is
        a file of which no body is closed and as large as before (DP-9450);
        of a file with sound ones too, :meth:`settle_repairs` sorts them out.

        ``EDGES`` when only that repair is to be left out. MEASURED (DP-9451):
        "Fix small faces" takes the narrow face at a small edge away and the
        body is closed; with "Fix small edges" too it leaves a gap no sewing
        closes.
        """
        gmsh, healer = self.gmsh, _healer()
        on = {key for _name, key in self.HEAL_REPAIRS if healing.get(key)
              and f'Geometry.OCC{key[0].upper()}{key[1:]}' not in left_out}
        if not on or 'sewFaces' in on and 'makeSolids' not in on:
            return False            # nothing, or sewn faces were asked for
        with self._own_model(), self.repairs_off():
            gmsh.model.occ.importShapes(str(item))
            gmsh.model.occ.synchronize()
            plain, before = healer.measures(gmsh), healer.bodies(gmsh)
        if not before:
            return False
        tried = [()]
        if {'fixSmallEdges', 'fixSmallFaces'} <= on:
            tried.append(EDGES)
        kept = {}
        for more in tried:
            spoiled = self._spoiled_by_import(
                item, healing, (*left_out, *more), plain, before)
            if spoiled < len(before):
                kept[more] = spoiled
            if not spoiled:
                break
        if not kept:
            return True
        self.poles_gone |= bool(plain[0])
        self.repaired = (*self.repaired, *((*body, item) for body in before))
        return min(kept, key=kept.get) or False

    def _spoiled_by_import(self, item, healing, left_out, plain,
                           before) -> int:
        """How many of the bodies *before* a repair spoils; all of them when
        the poles of one cannot be put back."""
        gmsh, healer = self.gmsh, _healer()
        with self._own_model():
            with self.repairs_off(left_out):
                gmsh.model.occ.importShapes(str(item))
            gmsh.model.occ.synchronize()
            with self.repairs_off():
                healer.closed(gmsh, self._sewing_tolerance(healing))
                if plain[0]:
                    healer.poles_back(gmsh)
            gmsh.model.occ.synchronize()
            if plain[0] and not healer.same_shape(
                    plain, healer.measures(gmsh)):
                return len(before)
            return len(healer.spoiled(gmsh, before))

    @staticmethod
    def _sewing_tolerance(healing) -> float:
        return float(healing.get('importTolerance') or 1e-6)

    def settle_repairs(self, healing) -> None:
        """Make each body a repair was done on fit to be meshed.

        One that was left open is sewn together (DP-9450) and one that lost
        its poles gets them back (DP-9448). A body that is still open, or has
        another volume or area than it had, is read again without a repair.
        """
        if not self.repaired and not self.poles_gone:
            return
        healer = _healer()
        with self.repairs_off():
            self._follow(healer.closed(
                self.gmsh, self._sewing_tolerance(healing)))
            if self.poles_gone:
                self._follow(healer.poles_back(self.gmsh))
            self.poles_gone = False
            self._take_back_unsound(healer, healing)
            self.repaired = ()

    def _follow(self, new, dim=2) -> None:
        """Every surface (solid) that got a new number is known by it."""
        self.gmsh.model.occ.synchronize()
        if new:
            now = {int(tag): [int(tag)]
                   for _dim, tag in self.gmsh.model.getEntities(dim)
                   if int(tag) not in new.values()}
            self.retarget_entities(
                'repairs', {**now, **{old: [tag] for old, tag in new.items()}},
                dimensions=(dim,))

    def _take_back_unsound(self, healer, healing) -> None:
        gmsh, occ = self.gmsh, self.gmsh.model.occ
        left = healer.spoiled(gmsh, self.repaired)
        if not left:
            return
        solids, names, files = {}, [], self.job['geometry']
        files = [files] if isinstance(files, str) else [str(f) for f in files]
        with tempfile.TemporaryDirectory() as folder:
            for tag, (own, _place, _area, item) in left:
                path = os.path.join(folder, 'body.brep')
                with self._own_model():
                    occ.importShapes(str(item))
                    occ.synchronize()
                    occ.remove([one for one in occ.getEntities(3)
                                if one[1] != own], recursive=True)
                    occ.synchronize()
                    gmsh.write(path)
                made, faces = healer.put_in_place(gmsh, tag, path)
                self._follow(faces)
                if made != tag:
                    solids[tag] = made
                names.append(self._file_name(files.index(str(item)), item))
        self._follow(solids, 3)
        for name in dict.fromkeys(names):
            count = names.count(name)
            self.warnings.append(
                f'the import repairs would have spoiled {count} '
                f'{"body" if count == 1 else "bodies"} of {name}, so '
                f'{"it was" if count == 1 else "they were"} left as read')
            self._record_unrepaired(healing, f'{count} of {name} too much')

    def _file_name(self, index, item) -> str:
        record = self._source_record(index, item)
        return str(record.get('display_name') or item).replace(
            '\\', '/').rsplit('/', 1)[-1]

    def note_not_repaired(self, index, item, added, healing) -> None:
        name = self._file_name(index, item)
        self.read_as_is |= frozenset(added)
        self.warnings.append(
            f'an import repair would spoil the shape of {name}, so {name} was '
            'read with no import repair at all')
        self._record_unrepaired(healing, f'the shape of {name}')

    def note_edges_kept(self, index, item) -> None:
        name = self._file_name(index, item)
        self.edges_kept = True
        self.warnings.append(
            f'"Fix small edges" and "Fix small faces" together would leave a '
            f'body of {name} open, so "Fix small edges" was left out there')
        self.ledger.record(
            'gmsh/healing/fixSmallEdges', True, False, applied=False,
            note=f'it would leave a body of {name} open')

    def _record_unrepaired(self, healing, what) -> None:
        for _name, key in self.HEAL_REPAIRS:
            if healing.get(key):
                self.ledger.record(
                    f'gmsh/healing/{key}', True, False, applied=False,
                    note=f'a repair would change {what}')

    def note_not_sewn(self, left_out, index, item, added) -> None:
        name = self._file_name(index, item)
        if left_out in (APART, SEWN):
            self._say_not_sewn(name, left_out)
            return
        self.read_as_is |= frozenset(added)
        self.warnings.append(
            f'"Sew faces" would fill the space inside {name}, so {name} was '
            'read with no import repair at all: its faces are closed '
            'already. Turn "Sew faces" off for this model')
        self.ledger.record(
            'gmsh/healing/sewFaces', True, False, applied=False,
            note=f'sewing would fill the space inside {name}')

    def _say_not_sewn(self, name, left_out=APART) -> None:
        self.not_sewn = True
        both = left_out == APART
        self.warnings.append(
            f'"Sew faces" would take the solids of {name} apart into loose '
            'surfaces, so "Sew faces" '
            + ('and "Make solids" were' if both else 'was')
            + ' left out there: the faces of a solid are closed already. Turn '
            + ('both' if both else 'it') + ' off for this model')
        for key in ('sewFaces', 'makeSolids')[:len(left_out)]:
            self.ledger.record(
                f'gmsh/healing/{key}', True, False, applied=False,
                note=f'sewing would lose solids of {name}')

    def _pass_spoils(self, chosen, tolerance, repairs, poled=False) -> bool:
        """DP-9446: whether the healing pass would leave fewer solids than
        there are, tried in a model of its own; or, DP-9448, for a model that
        is *poled*, whether the poles cannot be put back after it."""
        occ, healer = self.gmsh.model.occ, _healer()
        solids = len(occ.getEntities(3))
        if not solids:
            return False
        places = [(item[0], healer._place(occ, item)) for item in chosen]
        with tempfile.TemporaryDirectory() as folder:
            bodies = os.path.join(folder, 'bodies.brep')
            self.gmsh.write(bodies)
            with self.repairs_off(), self._own_model():
                occ.importShapes(bodies)
                occ.synchronize()
                if poled:
                    healer.poles_back(self.gmsh)
                    occ.synchronize()
                    before = healer.measures(self.gmsh)
                some = [healer.nearest(occ, place, occ.getEntities(dim))
                        for dim, place in places]
                with (healer.taken_away(self.gmsh, some) if some
                      else nullcontext()):
                    occ.healShapes(
                        dimTags=some, tolerance=tolerance, **repairs)
                occ.synchronize()
                if poled:
                    healer.poles_back(self.gmsh)
                    occ.synchronize()
                    return not healer.same_shape(
                        before, healer.measures(self.gmsh))
                return len(occ.getEntities(3)) < solids

    def _to_be_healed(self) -> list | None:
        """What the pass works on: ``[]`` is the whole model to Gmsh, and
        ``None`` nothing."""
        if not self.read_as_is:
            return []
        model = self.gmsh.model
        found = [item for item in model.getEntities(3)
                 if tuple(item) not in self.read_as_is]
        found += [item for item in model.getEntities(2)
                  if tuple(item) not in self.read_as_is
                  and not len(model.getAdjacencies(*item)[0])]
        return found or None

    def heal_shapes(self, healing):
        """Run the explicit OCC repair pass, if the case asked for one.

        Plan 31, "Geometry kernels and healing". `gmsh.model.occ.healShapes`
        is what repairs a dirty STEP -- slivers, unsewn faces, degenerate
        seams -- and until now nothing in this application called it: the
        page offered the four import flags and no pass at all. An audit of
        this repository has carried "heal_shape() uncalled" as a standing
        defect since long before this plan.

        The pass performs exactly the repairs ticked on the healing page.
        Handing Gmsh its own defaults instead would turn on face sewing and
        degenerate-edge fixing. Sewing is MEASURED here to destroy a good
        import: it drops a solid to a face set. Any repair takes the poles off
        a sphere, which are put back after it (DP-9448).

        Returns the ``(before, after)`` entity counts when it ran, else None.
        """
        gmsh = self.gmsh
        if not healing.get('healShapes'):
            return None
        repairs = {name: bool(healing.get(key))
                   for name, key in self.HEAL_REPAIRS}
        if not any(repairs.values()):
            # The derivation already warns about this; the run says so too,
            # because a ledger line reading "applied" against a pass that
            # changed nothing is the exact confusion this register exists to
            # prevent.
            self.warnings.append(
                'the explicit healing pass was requested with no repair '
                'selected, so nothing was healed')
            self.ledger.record(
                'gmsh/healing/healShapes', True, False, applied=False,
                note='no repair selected, so the pass was not run')
            return None
        chosen = self._to_be_healed()
        if chosen is None:
            return None                         # DP-9185: said at the import
        if self.edges_kept:                     # done where it can be done
            repairs['fixSmallEdges'] = False
        tolerance = float(healing.get('importTolerance', 1e-6) or 1e-6)
        before = self._entity_counts()
        try:
            if repairs['sewFaces'] and (
                    self._pass_spoils(chosen, tolerance, repairs)
                    if repairs['makeSolids'] else self.not_sewn):
                left_out = APART if repairs['makeSolids'] else SEWN
                repairs.update(sewFaces=False, makeSolids=False)
                if not self.not_sewn:
                    self._say_not_sewn('this model', left_out)
                if not any(repairs.values()):
                    self.ledger.record(
                        'gmsh/healing/healShapes', True, False, applied=False,
                        note='only sewing was asked for, and it was left out')
                    return None
            poled = self.poles_gone or bool(_healer().poles(gmsh))
            if poled and self._pass_spoils(chosen, tolerance, repairs, True):
                self.warnings.append(
                    'the explicit healing pass was left out: it would change '
                    'the shape of a ball or a cone in this model')
                self.ledger.record(
                    'gmsh/healing/healShapes', True, False, applied=False,
                    note='it would change the shape of a ball or a cone')
                return None
            self.poles_gone = poled             # put back after the pass
            # DP-9441: bodies named one by one leave their old faces behind
            with (_healer().taken_away(gmsh, chosen) if chosen
                  else nullcontext()):
                gmsh.model.occ.healShapes(
                    dimTags=chosen, tolerance=tolerance, **repairs)
        except Exception as error:                           # noqa: BLE001
            raise MeshFailure(
                f'the explicit healing pass failed: {error}') from error
        gmsh.model.occ.synchronize()
        after = self._entity_counts()
        changed = ', '.join(
            f'{dimension}D {before[dimension]} to {after[dimension]}'
            for dimension in sorted(before) if before[dimension] != after[dimension])
        self.ledger.record(
            'gmsh/healing/healShapes', True, True,
            note=(f'healed with {", ".join(sorted(name for name, on in repairs.items() if on))} '
                  f'at tolerance {tolerance:g}; '
                  + (f'entity counts {changed}' if changed
                     else 'entity counts unchanged')))
        if not changed:
            # Not a failure: a clean import has nothing to repair. Saying so
            # is the difference between "healing did nothing" and "healing
            # was never asked for", which the user cannot otherwise tell
            # apart from a mesh that came out the same.
            self.warnings.append(
                'the explicit healing pass found nothing to repair; the '
                'import already had no small edges, small faces or open '
                'shells that these settings address')
        self.topology_changes.append({
            'stage': 'healShapes',
            # Healing runs before `resolve_scopes`, so no prepared identity
            # has been bound to a tag yet and none needs remapping. The key
            # is present because every reader of this list indexes it.
            'entities': {},
            'repairs': sorted(name for name, on in repairs.items() if on),
            'tolerance': tolerance,
            'before': {str(key): value for key, value in before.items()},
            'after': {str(key): value for key, value in after.items()},
        })
        return before, after
