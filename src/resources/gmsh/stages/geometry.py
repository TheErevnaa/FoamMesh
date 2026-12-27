"""Importing CAD sources and settling the model (Plan 48 RR, DP-4009).

The CAD half of the runner's import, the identity receipts, the duplicate-face
fusion and the checks that follow, shared by the batch run and the session."""
from __future__ import annotations

import math

import os as _os
import sys as _sys

_HERE = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _HERE not in _sys.path:
    _sys.path.insert(0, _HERE)

from quantities import count_text

from .common import (MeshFailure)
from . import face_history
from .roles import BAFFLE, INTERNAL
from .healing import EDGES, IMPORT_REPAIRS


class GeometryStage:
    def _source_record(self, index, path) -> dict:
        """The prepared source one entry of ``job['geometry']`` is.

        Positional, because ``build_job`` writes ``sources`` from the same
        prepared manifest order it writes ``geometry`` from, with the file
        name checked so a mismatched pair is reported rather than silently
        mapping one file's faces onto another file's identity.
        """
        table = self.job.get('sources') or ()
        if index >= len(table) or not isinstance(table[index], dict):
            return {}
        record = table[index]
        expected = str(record.get('prepared_name') or '')
        actual = str(path).replace('\\', '/').rsplit('/', 1)[-1]
        if expected and actual and expected != actual:
            self.warnings.append(
                f'the job lists {actual} as prepared source {expected!r}; its '
                'entity identities were not used, so any control scoped to '
                'that source resolves by position only')
            return {}
        return record

    def _source_receipt(self, index, path, *, stage, surfaces, volumes,
                        shells, added) -> dict:
        """One import receipt, with the entity mapping this source produced.

        The counts are the WP-01 fields, unchanged and still read by the run
        manifest. What is added is the part a second source made necessary:
        which Gmsh tags carry which prepared entity, so a scope resolves
        against its own file.
        """
        record = self._source_record(index, path)
        source_id = str(record.get('source_id') or '')
        declared = int(record.get('declared_surfaces') or 0)
        found = len(added.get('surface') or ())
        shared = self._shared_listings(record, declared, found)
        entities = []
        if source_id:
            for kind, tags in added.items():
                dimension = 2 if kind == 'surface' else 3
                listings = self._listing_tags(
                    tags, shared if kind == 'surface' else {})
                numbers = self._listing_numbers(
                    record, len(listings) if kind == 'surface' else -1)
                for local, owned in enumerate(listings):
                    identity = f'{source_id}:{kind}:{numbers[local]}'                         if numbers else f'{source_id}:{kind}:{local}'
                    self.entity_tags[identity] = {
                        'kind': kind, 'dim': dimension, 'tags': list(owned)}
                    entities.append({'entity_id': identity, 'kind': kind,
                                     'dim': dimension, 'tags': list(owned)})
        if shared:
            self.ledger.record(
                f'sharedFaces:{source_id}', len(shared), len(shared),
                note=(f'{count_text(len(shared), "face")} two solids share '
                      'imported once and answer to both listings: '
                      + ', '.join(f'{alias} = {first}' for alias, first
                                  in sorted(shared.items()))))
        if not source_id:
            status = 'unmapped'
        elif declared and declared - len(shared) != found:
            # The prepared revision named a different number of faces than
            # Gmsh made. Saying so is the difference between a scope that is
            # known to be approximate and one that quietly points elsewhere.
            status = 'partial'
        else:
            status = 'exact'
        return {
            'schema_version': int(self.job.get('entitySchemaVersion') or 1),
            'path': str(path),
            'source_id': source_id,
            'import_stage': stage,
            'surfaces': surfaces, 'volumes': volumes, 'shells': shells,
            'entities': entities,
            # DP-399. Kept so the status can be decided again later, against
            # the tags the model holds rather than the ones import made.
            'declared_surfaces': declared,
            'mapping_confidence': float(record.get('mapping_confidence', 1.0)
                                        if record else 0.0),
            'mapping_status': status,
        }

    @staticmethod
    def _shared_listings(record, declared, found) -> dict:
        """``{second listing: first listing}`` for this source's shared faces.

        DP-546. Used only when the import agrees with it: the file listed
        *declared* faces, the job says ``len(shared)`` of those are a face two
        solids share, and Gmsh added exactly the rest. Any other count means
        the import did something the prepared walk did not foresee, and the
        plain positional join -- with its ``partial`` status -- says so.
        """
        shared = {}
        for alias, first in ((record or {}).get('shared_surfaces')
                             or {}).items():
            try:
                shared[int(alias)] = int(first)
            except (TypeError, ValueError):
                return {}
        if not shared or declared - len(shared) != found:
            return {}
        return shared

    @staticmethod
    def _listing_numbers(record, listings) -> list:
        """The number each surface listing of a source goes by, in file order.

        DP-6122. MEASURED live 2026-11-01 on the CHT tubes split at their
        shared walls: the hot body's file kept `face1` and `face2` (the
        inlet and the outlet) once `face0` became the interface, and the
        identities, numbered by position, called them `:surface:0` and
        `:surface:1`. `hot_inlet` was published on the outlet, `hot_outlet`
        on a pipe end, and `cold_inlet` and `pipe_end_z0` on nothing. Empty
        -- position stands -- when the job carries no numbering or one that
        does not count the listings Gmsh made.
        """
        numbers = (record or {}).get('surface_indices') or ()
        try:
            numbers = [int(item) for item in numbers]
        except (TypeError, ValueError):
            return []
        return numbers if len(numbers) == listings else []

    @staticmethod
    def _listing_tags(tags, shared) -> list:
        """The tags each listing of one source owns, listing by listing.

        DP-546. Gmsh binds a face two solids share at its first listing and
        numbers every later face from there, so the second listing takes the
        first one's tag and spends none of its own.
        """
        if not shared:
            return [[int(tag)] for tag in tags]
        listings: list[list[int]] = []
        remaining = iter(tags)
        for local in range(len(tags) + len(shared)):
            if local in shared:
                listings.append(list(listings[shared[local]]))
            else:
                listings.append([int(next(remaining))])
        return listings

    #: DP-8324. Import surface number -> its surfaces now; ``None`` until
    #: something numbers the imported surfaces afresh.
    numbered_surfaces = None

    def retarget_entities(self, stage, successors, *, dimensions=(2,)):
        """Follow every entity identity through one topology change.

        C31-04/§4.1. Healing, classification and the farfield Boolean all
        renumber: the tags an identity was mapped to during import may be
        gone, replaced by several pieces, or consumed outright. *successors*
        is ``{old tag: [new tags]}`` for the dimensions given; an entity of
        those dimensions with no successor is recorded as consumed and its
        tag list emptied, so a control scoped to it is refused rather than
        applied to whatever now occupies that position.
        """
        moved: dict[str, dict] = {}
        for identity, record in self.entity_tags.items():
            if record['dim'] not in dimensions:
                continue
            before = list(record['tags'])
            after: list[int] = []
            for tag in before:
                after.extend(successors.get(tag, ()))
            after = sorted(set(after))
            if after != before:
                record['tags'] = after
                moved[identity] = {'from': before, 'to': after}
        if moved:
            self.topology_changes.append({'stage': stage, 'entities': moved})
        if 2 in dimensions and any(record['dim'] == 2 for record
                                   in self.entity_tags.values()):
            # DP-8324. A size on a surface names it by its import number.
            table = self.numbered_surfaces
            self.numbered_surfaces = {
                number: sorted({new for tag in tags
                                for new in successors.get(tag, ())})
                for number, tags in (
                    {tag: [tag] for tag in successors} if table is None
                    else table).items()}
        return moved

    def surfaces_of_number(self, number) -> list:
        """The surfaces that import surface *number* is now; none when it
        is gone. A model without imported identities keeps its numbers."""
        if self.numbered_surfaces is None:
            return [int(number)]
        return self.numbered_surfaces.get(int(number), [])

    def revalidate_scopes(self, stage, *, dimensions=(2, 3)):
        """Re-check every identity against the model, after it has changed.

        C31-04/§4.1: "resolve and validate mappings after every relevant
        topology change". Import, classification and the farfield cut are
        followed as they happen; this is the general re-check for a change
        made later -- a volume removed by an exclusion control is the one the
        runner performs today -- so a scope that was resolved before it is not
        still handing a later control a tag the model no longer has.

        The boundary-layer extrusion is deliberately not routed through here:
        it replaces surfaces with the rim faces that took their place, and
        ``layer_replacements`` already carries that lineage for naming.
        """
        alive = {dimension: {int(tag) for _dim, tag
                             in self.gmsh.model.getEntities(dimension)}
                 for dimension in dimensions}
        # DP-527. Per dimension: one tag-keyed map over both let a surviving
        # volume 7 keep a consumed surface 7 alive.
        moved: dict[str, dict] = {}
        for dimension in dimensions:
            moved.update(self.retarget_entities(
                stage, {tag: [tag] for tag in alive[dimension]},
                dimensions=(dimension,)))
        if not moved:
            return moved
        scoped = self.job.get('scopeEntities') or {}
        if not self.entity_tags or not (scoped.get('surfaces')
                                        or scoped.get('volumes')):
            return moved
        self.scope_surfaces, _missing = self._scopes_by_identity(
            scoped.get('surfaces') or {}, 'surface')
        self.scope_volumes, _absent = self._scopes_by_identity(
            scoped.get('volumes') or {}, 'volume')
        return moved

    def _refresh_receipt_entities(self) -> None:
        """Republish each receipt's entity tags after the topology changes.

        The receipt is written during import and read after it, so what it
        reports has to be what the model holds when the run is described --
        not the numbering the import happened to start with.
        """
        for receipt in self.import_receipts:
            for entry in receipt.get('entities') or ():
                current = self.entity_tags.get(entry['entity_id'])
                if current is not None:
                    entry['tags'] = list(current['tags'])
            # DP-399. The status used to be settled during import, before
            # healing and before the duplicate fusion, so a source that lost
            # a face to either still reported `exact` -- the one field a
            # reader would consult to ask whether the mapping held. It is the
            # same question; this is the first point at which it can be
            # answered.
            if receipt.get('mapping_status') == 'unmapped':
                continue
            declared = int(receipt.get('declared_surfaces') or 0)
            alive = sum(1 for entry in receipt.get('entities') or ()
                        if entry['kind'] == 'surface' and entry['tags'])
            receipt['mapping_status'] = (
                'exact' if not declared or declared == alive else 'partial')

    def _entity_signatures(self, dimensions=(2, 3)) -> dict:
        """Where each entity is and how big it is, keyed by tag.

        DP-410. The one thing that survives ``removeAllDuplicates``: the tag
        numbering does not, but two coincident faces have one centre of mass
        and one area between them, and that is still true of the single face
        the fusion leaves behind. Rounded, because the fused face is rebuilt
        rather than kept and the arithmetic is not bit-identical.

        DP-527. Keyed by ``(dim, tag)``, not by the tag alone. Gmsh numbers
        each dimension from 1, so surface 1 and volume 1 are two entities with
        one number, and a tag-keyed map let the volume's signature overwrite
        the surface's. MEASURED on G1 `jacketed_pipe.step`: tag 7, the jacket's
        copy of the core's cylinder, has exactly the centre and area of the
        surviving tag 1 -- but surface 1's signature had been replaced by
        volume 1's, so the fusion found "no survivor", face6 was reported as a
        name no surface carried and its scope as unresolved.
        """
        signatures: dict[tuple, tuple] = {}
        occ = self.gmsh.model.occ
        for dimension in dimensions:
            for _dim, tag in occ.getEntities(dimension):
                try:
                    centre = occ.getCenterOfMass(dimension, tag)
                    mass = occ.getMass(dimension, tag)
                except Exception:  # noqa: BLE001 - OCC raises many ways
                    continue
                signatures[(int(dimension), int(tag))] = (
                    dimension,
                    tuple(round(float(value), 9) for value in centre),
                    # Nine significant figures, not nine decimal places: the
                    # area of a large face carries its magnitude with it and
                    # an absolute rounding would compare the noise.
                    float('%.8e' % float(mass)))
        return signatures

    @staticmethod
    def _same_signature(first, second, close=1e-6) -> bool:
        """Whether two signatures are one entity's, before and after.

        DP-7021. The rounded signatures are compared as they are first; this
        is for the entity the kernel rebuilt, whose centre or size sits on a
        rounding edge and so reads one digit apart. A different entity is
        apart by a part of its own size, never by a millionth of it (*close*).
        """
        if first == second:
            return True
        if first[0] != second[0]:
            return False
        size = max(abs(first[2]), abs(second[2]))
        if abs(first[2] - second[2]) > close * size:
            return False
        reach = close * size ** (1.0 / max(int(first[0]), 1))
        return all(abs(one - other) <= reach
                   for one, other in zip(first[1], second[1]))

    def _grown_face(self, before, after, tag, successors, owners,
                    grown) -> list:
        """The one face that surface *tag* may have grown into, if any.

        DP-9451. MEASURED (Gmsh 4.15.2, two bodies of which one is longer by
        an edge that a repair took away): the fragment swallows the sliver
        beside the shared wall and its map says nothing of the wall. That one
        is there still, of the same volume, larger by the sliver. Only a face
        that no other one became is asked, and within what the map is
        believed for. The copy of the wall the other volume had is the same
        face (*grown*).
        """
        taken = {new for old, found in successors.items()
                 if (2, old) in before for new in found} - grown
        wanted = set((owners or {}).get(int(tag)) or ())
        return [key for key, signature in sorted(after.items())
                if key[0] == 2 and key[1] not in taken
                and wanted & set(self._face_volumes(key[1]))
                and self._same_signature(before[(2, tag)], signature, 1e-3)]

    def _follow_fragment(self, before, owners, out_map, inputs) -> tuple:
        """``({volume before: [now]}, {face before: [now]})`` of one fragment.

        *before* are the signatures and *owners* the volumes of each face
        from before it, *inputs* what it was given, in order.

        DP-7359. The kernel's map is right about an entity it changed and not
        about one it left whole: MEASURED (Gmsh 4.15.2, a box holding two
        sheets), it said face 13 became face 13, and face 13 was another wall
        by then; for other whole faces it said nothing. So a face or volume
        is what the map says only if that adds up to it, in size and centre;
        a whole one is found by its own signature; and one found by neither
        is left out, for the caller to refuse. Two faces in one place are
        told apart by the volume they bound (DP-5880).
        """
        after = self._entity_signatures((2, 3))
        by_signature: dict[tuple, list[tuple]] = {}
        for key, signature in after.items():
            by_signature.setdefault(signature, []).append(key)
        found = {3: {}, 2: {}}
        for dimension in (3, 2):
            mapped = face_history.children_by_input(out_map, inputs, dimension)
            for (dim, tag), signature in before.items():
                if dim != dimension:
                    continue
                wanted = {now for volume in owners.get(tag) or ()
                          for now in found[3].get(volume, ())} \
                    if dim == 2 else set()

                def bounds(face):
                    return not wanted or bool(
                        wanted & set(self._face_volumes(face)))

                pieces = mapped.get(tag) or []
                parts = [after[(dim, piece)] for piece in pieces
                         if (dim, piece) in after]
                if len(parts) > 1 and self._same_signature(
                        signature, self._sum_of(parts)) and all(
                            dim == 3 or bounds(piece) for piece in pieces):
                    found[dim][tag] = pieces
                    continue
                whole = [key[1] for key in by_signature.get(signature) or [
                    key for key, other in sorted(after.items())
                    if self._same_signature(signature, other)]
                    if dim == 3 or bounds(key[1])]
                if len(whole) == 1:
                    found[dim][tag] = whole
        return found[3], found[2]

    @staticmethod
    def _sum_of(signatures) -> tuple:
        """The signature of the entity that *signatures* are the pieces of."""
        if len(signatures) == 1:
            return signatures[0]
        size = sum(mass for _dim, _centre, mass in signatures) or 1.0
        return (signatures[0][0],
                tuple(sum(centre[axis] * mass for _dim, centre, mass
                          in signatures) / size for axis in range(3)), size)

    def _follow_duplicate_fusion(self, before: dict, owners=None,
                                 mapped=None, mapped_volumes=None,
                                 operation='duplicate-fusion') -> dict:
        """Point each identity the fusion consumed at the face that replaced it.

        DP-410. ``removeAllDuplicates`` fuses two coincident faces into one,
        which is what makes a shared interface conformal and is why it is on
        by default. It also drops one tag of the pair. ``revalidate_scopes``
        maps every *surviving* tag to itself, so the dropped one had no
        successor at all: it was recorded as consumed, the prepared name it
        carried became a name no surface held, and DP-399 refused the run.

        MEASURED on `baffled_chamber.step` in the campaign runtime: 14
        surfaces in, tag 14 out, and the survivor -- tag 13, same centre of
        mass, same area, adjacent to the same single volume -- is an external
        face that can carry exactly the boundary layer the run was refused
        for. The two tags were one face all along. So the successor is found
        by that signature and the identity follows it.

        A dropped tag that matches no survivor, or more than one, is left
        consumed: that is the case this cannot read, and guessing it would
        put a user's patch name on a face chosen by arithmetic.

        Plan 50 IP29 (DP-6324). *mapped* is ``{face before: [faces after]}``
        from the Boolean's own map. A face it covers follows its children,
        all of them: a face split in two keeps its identity on both halves,
        which the signature (neither half has the whole face's centre or
        area) could not give. Only a face it does not cover is matched by
        signature, and ``statistics['faceIdentity']`` counts both.
        *mapped_volumes* is the same for the volumes (DP-7358).
        """
        dimensions = tuple(sorted({dimension for dimension, _tag in before}))
        after = self._entity_signatures(dimensions)
        if not before:
            return {}
        by_signature: dict[tuple, list[tuple]] = {}
        for key, signature in after.items():
            by_signature.setdefault(signature, []).append(key)
        # One successor map per dimension, for the reason the signatures are
        # keyed by dimension: a surviving surface 3 is no successor for a
        # consumed volume 3.
        successors = {dimension: {tag: [tag] for dim, tag in after
                                  if dim == dimension}
                      for dimension in dimensions}
        present = {tag for dim, tag in after if dim == 2}
        followed = set()
        by_map = by_fallback = unmatched = 0
        moved_by_map = False
        for tag, children in sorted((mapped or {}).items()):
            children = sorted({int(c) for c in children if int(c) in present})
            if (2, int(tag)) not in before or not children \
                    or 2 not in successors:
                continue
            # DP-8190. The map is right about a face the kernel changed and
            # may be wrong about one it left whole (see _follow_fragment):
            # the pieces have to add up to the face.
            if not self._same_signature(
                    before[(2, int(tag))],
                    self._sum_of([after[(2, c)] for c in children]), 1e-3):
                continue
            followed.add(int(tag))
            if children == [int(tag)]:
                continue
            successors[2][int(tag)] = children
            moved_by_map = True
            by_map += 1
            if (2, int(tag)) not in after and len(children) == 1:
                self.duplicate_face_successors[int(tag)] = children[0]
        alive = {tag for dim, tag in after if dim == 3}
        cut = set()
        for tag, children in sorted((mapped_volumes or {}).items()):
            children = sorted({int(c) for c in children if int(c) in alive})
            if (3, int(tag)) not in before or not children or (
                    len(children) == 1 and self._same_signature(
                        before[(3, int(tag))], after[(3, children[0])])):
                continue                # whole: its signature still finds it
            cut.add((3, int(tag)))
            successors[3][int(tag)] = children
            moved_by_map = True
        # DP-7021. A tag that is still there is the same face only if it is
        # still in the same place. MEASURED in Gmsh 4.15.2 on one BREP of two
        # boxes that share a face (surfaces 1-6 and 7-12, tag 8 a copy of
        # tag 1): the fusion leaves 11 surfaces numbered 1-11, so tag 8 is
        # now the face that was 9, 9 the one that was 10, and so on. Read as
        # "8 survived", the name of the shared face went onto the next side
        # wall, and every name after it moved one face along. (DP-399 and
        # DP-410 measured models whose dropped copy was the last surface,
        # where nothing is renumbered.) A face the Boolean's own map placed
        # is not asked again.
        displaced = {key for key in before if key in after
                     and not (key[0] == 2 and int(key[1]) in followed)
                     and key not in cut
                     and not self._same_signature(before[key], after[key])}
        for dimension, tag in displaced:
            successors[dimension].pop(tag, None)
        grown: set = set()
        for dimension, tag in sorted((set(before) - set(after)) | displaced):
            if (dimension == 2 and int(tag) in followed) \
                    or (dimension, tag) in cut:
                continue
            candidates = by_signature.get(before[(dimension, tag)]) or [
                key for key, signature in sorted(after.items())
                if self._same_signature(before[(dimension, tag)], signature)]
            # DP-8190. No candidate: its number is no proof. A piece of
            # another face may hold it (MEASURED on two solids that overlap:
            # the round end of the one was named as the end of the other).
            if not candidates and dimension == 2 and mapped is not None:
                candidates = self._grown_face(
                    before, after, tag, successors[2], owners, grown)
                grown.update(key[1] for key in candidates)
            if len(candidates) > 1 and dimension == 2 and owners:
                # DP-5880 (Plan 49 SR5). A face kept apart from its twin has
                # the twin's signature: two coincident faces, one centre, one
                # area. MEASURED live on three boxes a|b|c, a|b fused and b|c
                # kept apart: fragmenting a with b renumbered b's x = 2 face,
                # it matched itself and c's x = 2 face, and the pair b|c lost
                # its side. The volume the face bounded (followed through the
                # fragment) tells the two apart.
                wanted = set(owners.get(int(tag)) or ())
                candidates = [key for key in candidates
                              if wanted & set(self._face_volumes(key[1]))]
            if len(candidates) != 1:
                if dimension == 2:
                    unmatched += 1
                self.ledger.record(
                    f'duplicateFusion:{tag}', tag, None, applied=False,
                    note=('the fusion consumed this entity and '
                          + ('no survivor' if not candidates
                             else f'{len(candidates)} survivors')
                          + ' share its centre of mass and size, so anything '
                            'scoped to it is refused rather than moved'))
                continue
            survivor = candidates[0][1]
            successors[dimension][tag] = [survivor]
            if dimension == 2:
                by_fallback += 1
                self.duplicate_face_successors[int(tag)] = int(survivor)
            else:
                self.duplicate_volume_successors[int(tag)] = int(survivor)
        if 2 in dimensions:
            face_history.record(
                getattr(self, 'statistics', None), operation, by_map=by_map,
                by_fallback=by_fallback, unmatched=unmatched,
                map_used=mapped is not None)
        if self.duplicate_face_successors or self.duplicate_volume_successors \
                or moved_by_map or displaced:
            for dimension in dimensions:
                self.retarget_entities('duplicate-fusion',
                                       successors[dimension],
                                       dimensions=(dimension,))
        return self.duplicate_face_successors

    def _entity_counts(self) -> dict:
        """How many entities of each dimension the model holds right now.

        Differencing this across one ``importShapes`` is what turns "the model
        has 30 surfaces" into "this file brought 6 of them".
        """
        return {dimension: len(self.gmsh.model.getEntities(dimension))
                for dimension in (2, 3)}

    def non_conformal_pairs(self) -> list:
        """The enabled coincident pairs that ask to be coupled non-conformally.

        Plan 42 SG22 Q2. Their two bodies are meshed apart.
        """
        return [pair for pair in self.job.get('interfacePairs') or ()
                if isinstance(pair, dict)
                and str(pair.get('coupling') or '') == 'non_conformal'
                and str(pair.get('transform') or 'coincident') == 'coincident']

    def check_nonconformal_contacts(self):
        """Refuse a job whose unfused contacts are not all non-conformal pairs.

        Plan 42 SG22 Q2. With fusion skipped, every pair of coincident faces
        stays two faces; each is then two boundary patches. That is what a
        non-conformal pair wants and nothing else does: a contact no pair
        covers would publish as two unnamed walls, or as a conformal pair the
        user asked for and did not get. So the job is stopped, naming the
        contact, rather than meshed as something it was not asked to be.
        """
        if not self.nonconformal_unfused:
            return
        groups: dict = {}
        for (_dim, tag), signature in self._entity_signatures((2,)).items():
            groups.setdefault(signature, []).append(int(tag))
        contacts = [sorted(tags) for tags in groups.values() if len(tags) > 1]
        sides = []
        for pair in self.non_conformal_pairs():
            master = {int(tag) for tag in self.scope_surfaces.get(
                str(pair.get('masterScope') or '')) or ()}
            slave = {int(tag) for tag in self.scope_surfaces.get(
                str(pair.get('slaveScope') or '')) or ()}
            sides.append((master, slave))
        uncovered = []
        for tags in contacts:
            if len(tags) == 2 and any(
                    (tags[0] in master and tags[1] in slave)
                    or (tags[1] in master and tags[0] in slave)
                    for master, slave in sides):
                continue
            uncovered.append(tags)
        if not uncovered:
            return
        named = '; '.join(
            ' and '.join(self.surface_patch_name(tag)[0] for tag in tags)
            for tags in uncovered)
        raise MeshFailure(
            'a non-conformal interface pair keeps its bodies apart and '
            'duplicate-face fusion (removeDuplicateFaces) is off, so the '
            f'contact at {named} would be left as unmatched walls. Turn the '
            'fusion on, or author a conformal or non-conformal pair for that '
            'contact.')

    def conformal_pairs(self) -> list:
        """The enabled coincident pairs that ask for one shared face.

        Plan 49 SR5, DP-5781. The pair drives the build: its contact is
        fragmented into one face whatever the healing switch says.
        """
        return [pair for pair in self.job.get('interfacePairs') or ()
                if isinstance(pair, dict)
                and str(pair.get('coupling') or 'conformal') == 'conformal'
                and str(pair.get('transform') or 'coincident') == 'coincident']

    @staticmethod
    def _pair_label(pair) -> str:
        return str(pair.get('name') or pair.get('pairId') or '')

    def _pair_sides(self, pair, scopes=None) -> tuple:
        scopes = self.scope_surfaces if scopes is None else scopes
        return tuple({int(tag) for tag in scopes.get(
            str(pair.get(f'{side}Scope') or '')) or ()}
            for side in ('master', 'slave'))

    def import_time_scopes(self) -> dict:
        """``{token: surface tags}`` as the model stands during the import.

        The scopes are resolved for the run in :meth:`settle_import`, after
        the fusion; the fusion itself has to know which faces a pair names
        before that. The same two routes are read (the source identity map,
        else the version-1 indices into the surfaces as imported), with no
        warning or refusal: those are :meth:`resolve_scopes`'s to make.
        """
        if self.scope_surfaces:
            return self.scope_surfaces
        scoped = self.job.get('scopeEntities') or {}
        if self.entity_tags and scoped.get('surfaces'):
            placed, _missing = self._scopes_by_identity(
                scoped.get('surfaces') or {}, 'surface')
            return placed
        tags = [tag for _dim, tag in self.gmsh.model.getEntities(2)]
        return {str(token): [tags[index] for index in indices or ()
                             if isinstance(index, int)
                             and 0 <= index < len(tags)]
                for token, indices in
                (self.job.get('scopeSurfaces') or {}).items()}

    def _coincident_contacts(self) -> list:
        """Every pair of coincident faces, as sorted ``(face, face)`` tags."""
        groups: dict = {}
        for (_dim, tag), signature in self._entity_signatures((2,)).items():
            groups.setdefault(signature, []).append(int(tag))
        return [tuple(sorted(tags)) for tags in groups.values()
                if len(tags) == 2]

    def _face_volumes(self, tag) -> list:
        try:
            upward, _down = self.gmsh.model.getAdjacencies(2, int(tag))
        except Exception:  # noqa: BLE001 - OCC raises many ways
            return []
        return [int(volume) for volume in upward]

    def _covering_pair(self, contact, pairs, scopes=None):
        first, second = contact
        for pair in pairs:
            master, slave = self._pair_sides(pair, scopes)
            if ((first in master and second in slave)
                    or (second in master and first in slave)):
                return pair
        return None

    def fuse_contacts(self, healing):
        """Make coincident faces one face, contact by contact.

        Plan 49 SR5 (DP-5781, DP-5787). Two solids that share a face import
        as two copies of it, and the volume mesher then fails with "Could not
        recover boundary mesh"; fusing the copies makes the interface
        conformal. Before Plan 49 this was one operation on the whole model
        (``removeAllDuplicates``) or none, so one non-conformal pair unfused
        every contact, and a conformal pair with the healing switch off was
        left two faces and only reported.

        Now each contact is decided on its own. A contact a conformal pair
        names is always fused; a contact a non-conformal pair names is never
        fused; any other contact follows ``removeDuplicateFaces``. Fusing a
        chosen contact is ``occ.fragment`` on the two volumes that meet there
        (MEASURED in SR0 probe 4: fragmenting B with C leaves A | B two
        faces). With no non-conformal pair and the switch on nothing is
        selective, and the old whole-model call is kept unchanged.
        """
        gmsh = self.gmsh
        nonconformal = self.non_conformal_pairs()
        conformal = self.conformal_pairs()
        fuse_rest = bool(healing.get('removeDuplicateFaces', True))
        if not nonconformal and fuse_rest:
            signatures = self._entity_signatures((2, 3))
            before = len(gmsh.model.getEntities(2))
            fused = self._fuse_whole_model(signatures)
            if fused is None:
                gmsh.model.occ.removeAllDuplicates()
                gmsh.model.occ.synchronize()
                fused = before - len(gmsh.model.getEntities(2))
                self._follow_duplicate_fusion(signatures)
            if fused:
                self.duplicate_faces_fused = fused
                self.ledger.record(
                    'gmsh/healing/removeDuplicateFaces', True, True,
                    note=f'{count_text(fused, "duplicate face")} fused')
            return
        if not nonconformal and not conformal:
            return
        if nonconformal:
            # Still read by the node weld and the tessellated route: some
            # contact in this model is meshed apart (SG22).
            self.nonconformal_unfused = True
        scopes = self.import_time_scopes()
        fuse_volumes: dict[tuple, str] = {}
        apart_volumes: dict[tuple, str] = {}
        for contact in self._coincident_contacts():
            volumes = sorted({volume for face in contact
                              for volume in self._face_volumes(face)})
            if len(volumes) != 2:
                continue
            key = tuple(volumes)
            apart = self._covering_pair(contact, nonconformal, scopes)
            joined = self._covering_pair(contact, conformal, scopes)
            if apart is not None:
                apart_volumes[key] = self._pair_label(apart)
            elif joined is not None:
                fuse_volumes[key] = self._pair_label(joined)
            elif fuse_rest:
                fuse_volumes.setdefault(key, '')
        clash = sorted(set(fuse_volumes) & set(apart_volumes))
        if clash:
            key = clash[0]
            joined = fuse_volumes[key]
            raise MeshFailure(
                f'the non-conformal interface pair {apart_volumes[key]!r} '
                f'keeps volumes {key[0]} and {key[1]} apart, and '
                + (f'the conformal pair {joined!r} asks'
                   if joined else 'duplicate-face fusion asks')
                + ' for another contact between the same two volumes to be '
                  'one face. Gmsh fragments a pair of volumes at every '
                  'contact or at none, so both cannot be built. Give both '
                  'contacts one coupling, or split a body.')
        if not fuse_volumes:
            self._record_selective_fusion(nonconformal, 0)
            return
        signatures = self._entity_signatures((2, 3))
        before = len(gmsh.model.getEntities(2))
        owners = {int(tag): set(self._face_volumes(tag))
                  for _dim, tag in gmsh.model.getEntities(2)}
        renamed: dict[int, int] = {}
        # Plan 50 IP29 (DP-6324). Every face's tags now, followed through
        # each fragment by its map; ``None`` once a fragment could not give
        # one, and the fusion is then followed by signature alone.
        lineage = ({int(tag): [int(tag)] for _dim, tag in
                    gmsh.model.getEntities(2)}
                   if face_history.FACE_HISTORY_BOOLEANS else None)
        for first, second in sorted(fuse_volumes):
            first = renamed.get(first, first)
            second = renamed.get(second, second)
            pair = [(3, first), (3, second)]
            faces = []
            if lineage is not None:
                try:
                    faces = [(2, f) for f in
                             face_history.boundary_faces(gmsh, pair)]
                except Exception:                        # noqa: BLE001
                    lineage, faces = None, []
            try:
                _out, out_map = gmsh.model.occ.fragment(pair[:1],
                                                        pair[1:] + faces)
            except Exception:                            # noqa: BLE001
                if not faces:
                    raise
                # The kernel refused the faces as inputs: the plain fragment,
                # and the fusion followed by signature as before IP29.
                lineage, faces = None, []
                _out, out_map = gmsh.model.occ.fragment(pair[:1], pair[1:])
            for (_dim, old), children in zip(pair, out_map or ()):
                volumes = [int(tag) for dim, tag in children if int(dim) == 3]
                if len(volumes) == 1 and volumes[0] != old:
                    renamed[old] = volumes[0]
            if lineage is not None:
                lineage = face_history.follow(
                    lineage, face_history.children_by_input(
                        out_map, pair + faces, 2))
            gmsh.model.occ.synchronize()
        after = len(gmsh.model.getEntities(2))

        def successor(volume):
            while volume in renamed and renamed[volume] != volume:
                volume = renamed[volume]
            return volume

        self._follow_duplicate_fusion(
            signatures, owners={face: {successor(volume) for volume in found}
                                for face, found in owners.items()},
            **({} if lineage is None else
               {'mapped': lineage, 'operation': 'contact-fusion'}))
        if after != before:
            self.duplicate_faces_fused = before - after
        self._record_selective_fusion(nonconformal, before - after)

    def _fuse_whole_model(self, signatures):
        """Fuse every coincident face, and follow each face to its pieces.

        DP-8190. ``removeAllDuplicates`` is the fragment of all the volumes
        and says nothing about what became of a face. Where solids overlap,
        or touch on a part of a face, it cuts faces, and a cut face was lost
        or its name went to the face that got its number. The same fragment
        with the faces of the volumes as further inputs gives the same model
        with the same numbers (MEASURED, Gmsh 4.15.2, on eight pairs of
        solids) and its map. Returns how many faces went into another one, or
        ``None`` when the fragment was not made.
        """
        model = self.gmsh.model
        bodies = model.getEntities(3) or model.getEntities(2)
        if len(bodies) < 2 or not face_history.FACE_HISTORY_BOOLEANS:
            return None
        owners = {int(tag): set(self._face_volumes(tag))
                  for _dim, tag in model.getEntities(2)}
        try:
            volumes, surfaces = self._fragment_followed(
                bodies[:1], bodies[1:],
                {tag: [tag] for dim, tag in signatures if dim == 3},
                {tag: [tag] for dim, tag in signatures if dim == 2})
        except Exception:  # noqa: BLE001 - the plain call says what is wrong
            return None
        claims = [piece for pieces in surfaces.values() for piece in pieces]
        self._follow_duplicate_fusion(
            signatures,
            owners={face: {piece for volume in found
                           for piece in volumes.get(volume, ())}
                    for face, found in owners.items()},
            mapped=surfaces, mapped_volumes=self._one_body_each(volumes))
        return len(claims) - len(set(claims))

    def _one_body_each(self, volumes) -> dict:
        """*volumes* (``{volume before: [pieces]}``), each piece in one body.

        DP-8190. A space two solids fill is one volume of the mesh, so its
        cells, sizes and name are of one of them: the body inside the other
        when one is, else the one imported first, and
        ``shared_volumes`` says which bodies those were.
        """
        held: dict = {}
        for body, pieces in sorted(volumes.items()):
            for piece in pieces:
                held.setdefault(piece, []).append(body)
        owner = {}
        for piece, bodies in sorted(held.items()):
            # Not a body that another one of them lies in as a whole.
            inner = [body for body in bodies if not any(
                set(volumes[other]) < set(volumes[body]) for other in bodies)]
            owner[piece] = inner[0]
            for other in inner[1:]:
                pair = (self._volume_identity(inner[0]),
                        self._volume_identity(other))
                measure = self.gmsh.model.occ.getMass
                whole = sum(float(measure(3, part)) for part
                            in set(volumes[other])) or 1.0
                self.shared_volumes[pair] = (
                    self.shared_volumes.get(pair, 0.0)
                    + 100.0 * float(measure(3, piece)) / whole)
        return {body: [piece for piece in pieces if owner[piece] == body]
                or pieces for body, pieces in volumes.items()}

    def _volume_identity(self, tag) -> str:
        """The prepared body that volume *tag* was imported as."""
        return next((identity for identity, record
                     in self.entity_tags.items()
                     if record['kind'] == 'volume'
                     and int(tag) in record['tags']), f'volume {tag}')

    def _record_selective_fusion(self, nonconformal, fused):
        names = ', '.join(repr(self._pair_label(pair))
                          for pair in nonconformal)
        self.ledger.record(
            'gmsh/healing/removeDuplicateFaces', True, bool(fused),
            applied=bool(fused),
            note=(f'{count_text(fused, "duplicate face")} fused contact by '
                  'contact'
                  + (f'; non-conformal pair {names} kept its bodies apart'
                     if names else '')))

    def check_conformal_contacts(self):
        """Refuse a conformal pair whose contact is still two faces.

        Plan 49 SR5, DP-5781. :meth:`fuse_contacts` fragments the pair's
        contact; when its two sides are still two coincident faces, the run
        stops naming the pair rather than meshing a coupling it does not
        have.
        """
        contacts = self._coincident_contacts()
        for pair in self.conformal_pairs():
            master, slave = self._pair_sides(pair)
            if not master or not slave or master & slave:
                continue
            left = [contact for contact in contacts
                    if (contact[0] in master and contact[1] in slave)
                    or (contact[1] in master and contact[0] in slave)]
            if left:
                names = '; '.join(
                    ' and '.join(self.surface_patch_name(tag)[0]
                                 for tag in contact) for contact in left)
                raise MeshFailure(
                    f'the conformal interface pair '
                    f'{self._pair_label(pair)!r} asks for one shared face, '
                    f'and its contact at {names} is still two coincident '
                    'faces after fragmenting. Check that the two bodies '
                    'touch over the whole face.')

    def import_role_sheets(self, sources):
        """Bring in the internal faces and baffles lying beside the solids.

        DP-7582. ``importShapes`` keeps the entities of the highest dimension
        only, so a sheet in one file with a solid was dropped: an internal
        face was published without its face zone, and a baffle stopped the run
        after the volume mesh. The file is read again with everything in it,
        after every file's solids so that no tag of theirs moves, and all but
        the wanted sheets is taken out again. MEASURED (4.15.2): the loose
        faces come last, in the order the prepared revision numbers them.
        """
        gmsh, occ = self.gmsh, self.gmsh.model.occ
        scoped = (self.job.get('scopeEntities') or {}).get('surfaces') or {}
        wanted = {str(identity)
                  for surface in self.role_surfaces(INTERNAL, BAFFLE)
                  for identity in
                  scoped.get(str(surface.get('scope') or '')) or ()}
        for index, item in enumerate(sources if wanted else ()):
            record = self._source_record(index, item)
            source_id = str(record.get('source_id') or '')
            loose = [f'{source_id}:surface:{int(number)}'
                     for number in record.get('loose_surfaces') or ()]
            if not wanted.intersection(loose):
                continue
            held = set(gmsh.model.getEntities())
            occ.importShapes(str(item), highestDimOnly=False)
            occ.synchronize()
            sheets = sorted(
                int(tag) for dim, tag in gmsh.model.getEntities(2)
                if (dim, tag) not in held
                and not len(gmsh.model.getAdjacencies(2, int(tag))[0]))
            # A count that does not agree names no sheet, and the run is
            # then refused for the surface it does not reach.
            placed = {identity: tag for identity, tag in zip(loose, sheets)
                      if identity in wanted} if len(sheets) == len(loose) \
                else {}
            for dim in (3, 2, 1, 0):
                rest = [(dim, tag) for _dim, tag in gmsh.model.getEntities(dim)
                        if (dim, tag) not in held
                        and not (dim == 2 and tag in placed.values())
                        and (dim == 3 or not len(
                            gmsh.model.getAdjacencies(dim, int(tag))[0]))]
                if rest:
                    occ.remove(rest, recursive=True)
                    occ.synchronize()
            receipt = self.import_receipts[index]
            for identity, tag in placed.items():
                self.entity_tags[identity] = {
                    'kind': 'surface', 'dim': 2, 'tags': [tag]}
                receipt['entities'].append({
                    'entity_id': identity, 'kind': 'surface', 'dim': 2,
                    'tags': [tag]})
            receipt['surfaces'] += len(placed)
            receipt['declared_surfaces'] += len(placed)

    def import_cad_sources(self, sources, healing):
        """Import each CAD source, heal, and fuse duplicate faces.

        The CAD half of :meth:`import_geometry`, shared with the
        resident session (Plan 48 RR, DP-4009): the run and the
        session import, heal and fuse in one place.
        """
        gmsh = self.gmsh
        left_out = self.left_out(sources, healing)     # DP-9185, 9446, 9449
        for index, item in enumerate(sources):
            before_surfaces = {tag for _dim, tag in gmsh.model.getEntities(2)}
            before_volumes = {tag for _dim, tag in gmsh.model.getEntities(3)}
            before = self._entity_counts()
            spoils = left_out[index]
            as_it_is = self.poles_spoiled(item, healing, spoils)  # DP-9448
            off = IMPORT_REPAIRS if as_it_is else spoils
            if as_it_is == EDGES:                              # DP-9451
                self.note_edges_kept(index, item)
                off, as_it_is = (*spoils, *EDGES), False
            with self.repairs_off(off):
                gmsh.model.occ.importShapes(str(item))
            gmsh.model.occ.synchronize()
            after = self._entity_counts()
            # C31-04. Which tags *this* file brought, not how many. The
            # prepared revision numbers a source's faces from zero within
            # the source, and Gmsh numbers them from wherever the previous
            # file stopped, so the join has to be made here or not at all.
            added_surfaces = sorted(
                tag for _dim, tag in gmsh.model.getEntities(2)
                if tag not in before_surfaces)
            added_volumes = sorted(
                tag for _dim, tag in gmsh.model.getEntities(3)
                if tag not in before_volumes)
            if spoils:
                self.note_not_sewn(spoils, index, item, [
                    *((2, tag) for tag in added_surfaces),
                    *((3, tag) for tag in added_volumes)])
            if as_it_is:
                self.note_not_repaired(index, item, [
                    *((2, tag) for tag in added_surfaces),
                    *((3, tag) for tag in added_volumes)], healing)
            # A CAD solid is one closed shell, so the volumes this file
            # added are the shells it contributed.
            self.import_receipts.append(self._source_receipt(
                index, item, stage='cad',
                surfaces=after[2] - before[2],
                volumes=after[3] - before[3],
                shells=after[3] - before[3],
                added={'surface': added_surfaces,
                       'volume': added_volumes}))
        self.import_role_sheets(sources)
        gmsh.model.occ.synchronize()
        # Repair the imported bodies before the assembly is made
        # conformal: a sliver face that healing would have removed is a
        # face removeAllDuplicates would otherwise try to match.
        self.heal_shapes(healing)
        self.settle_repairs(healing)                   # DP-9448, DP-9450
        # Two solids that share a face import as two copies of that face,
        # and the volume mesher then fails with "Could not recover boundary
        # mesh". Fusing the duplicates makes the interface conformal, which
        # is what a multi-region assembly needs.
        self.fuse_contacts(healing)
        # Plan 49 SR5. A free internal-face or baffle sheet, into its volume.
        self.embed_role_sheets()
        # DP-399. Both steps above can take a face away, and neither said
        # so to the identity map. MEASURED on two boxes sharing a face:
        # the fusion drops one tag of each duplicate pair and renumbers
        # nothing, so the identity whose face was the dropped one still
        # points at a tag the model no longer has -- and a prepared name
        # is then carried forward onto a dead tag, where the census, the
        # receipt and the boundary-layer scope all read over the surfaces
        # that remain, agree with each other, and are wrong. This is the
        # first point at which both are done, so it is where they are
        # followed. It costs nothing when nothing moved.
        self.revalidate_scopes('healing')

    #: DP-8906. Whether a model that is only faces may still be built on; the
    #: resident session's may (``stages.session.StageRun``).
    may_be_built_on = False
    #: What is said of such a model if nothing gives it a volume.
    without_volumes = ''

    def _is_flat(self) -> bool:
        """True when the whole model has no depth along one axis."""
        try:
            box = self.gmsh.model.getBoundingBox(-1, -1)
            spans = [box[axis + 3] - box[axis] for axis in range(3)]
            return min(spans) <= 1e-6 * max(spans)
        except Exception:                        # noqa: BLE001 - advice only
            return False

    def require_volumes(self) -> None:
        """Refuse to mesh the faces an import gave and no build step
        (extrude, 2D case, wedge) made a volume of (DP-8906), and a solid
        that was built where a section is to be meshed (DP-8932)."""
        built = self.gmsh.model.getEntities(3) if self.planar else ()
        if built:
            raise MeshFailure(
                f'Build solid made {count_text(len(built), "volume")}, and '
                'Mesh dimension asks for '
                'a mesh of a flat face, which gets its one cell of thickness '
                'when it is written. Set Mesh dimension to 3D to '
                'mesh the solid: a 2D case or a wedge is already one cell thick. '
                'Or undo the step that made the solid.')
        asked = self.without_volumes or self.job.get('geometry_build')
        if self.planar or not asked or self.gmsh.model.getEntities(3):
            return
        if self.without_volumes:
            raise MeshFailure(self.without_volumes)
        if self.job.get('geometry_build'):
            # DP-9415. There was a volume before the build, and none after.
            raise MeshFailure(
                'the model is a flat face or a set of surfaces and holds no '
                'solid, and Mesh dimension asks for a 3D mesh. Set Mesh '
                'dimension to 2D to mesh a flat face, or make a solid of it '
                'with Build solid (Extrude).')

    def settle_import(self, healing):
        """What follows an import: the checks, the farfield, the scopes.

        Shared with the resident session (Plan 48 RR, DP-4009).
        """
        gmsh = self.gmsh
        volumes = gmsh.model.getEntities(3)
        surfaces = gmsh.model.getEntities(2)
        # MEASURED: a sewn import silently has no volumes and meshes to a
        # surface. Refusing here is the difference between an error and a
        # polyMesh with no cells.
        if self.planar:
            # FC-E. The refusal below is correct for a three-dimensional job
            # and wrong for this one, so the run asks which job it is instead
            # of dropping the check. A section is a face: no volumes is what
            # a correct import looks like here, and volumes are the error.
            mode = self.dimensionality.get('mode') or 'two_d'
            # DP-9414: the throw-away solid under a model that was only
            # built is taken away before the build is replayed.
            if volumes and not self.job.get('builder_seed'):
                # DP-9189, DP-9423. Said so that a person can act on it.
                kind = ('An axisymmetric' if mode == 'axisymmetric'
                        else 'A two-dimensional')
                raise MeshFailure(
                    f'{kind} mesh needs a flat section, and this model is a '
                    f'solid ({count_text(len(volumes), "volume")}). No section '
                    'can be cut from an imported body: supply a flat CAD face '
                    '(STEP, IGES or BREP) of the flow domain with the body cut '
                    'out of it, or mesh in three dimensions. A section built '
                    'on an imported solid comes from that solid, so build the '
                    'section first and then choose the mesh dimension.')
            if not surfaces:
                raise MeshFailure(
                    f'the job asked for a {mode} mesh and the import produced '
                    'no surfaces, so there is no section to mesh.')
        elif not volumes:
            detail = ''
            if healing.get('sewFaces') and not healing.get('makeSolids'):
                detail = (' Face sewing is enabled and solid reconstruction is '
                          'not: sewing converts closed solids into face sets. '
                          'Turn sewing off, or turn on "rebuild solids" to '
                          'recover a solid from the sewn shell.')
            elif not healing.get('makeSolids'):
                detail = (' If this CAD is a surface model rather than a '
                          'solid, turn on "rebuild solids". A flat face is '
                          'meshed in 2D, or extruded into a solid with Build '
                          'solid.')
            if surfaces and self._is_flat():
                # DP-9262. A sheet is a section, so say the way to mesh it.
                detail = (' The model is flat: set Mesh dimension to 2D on '
                          'Generate, or extrude it with Build solid.')
            self.without_volumes = (
                f'the import produced {count_text(len(surfaces), "surface")} '
                f'and no volumes, so there is nothing to mesh.{detail}')
            if not surfaces or not (self.job.get('geometry_build')
                                    or self.may_be_built_on):
                raise MeshFailure(self.without_volumes)

        # DP-8364: not round what a geometry build is still to change; then
        # `domain_round_build` cuts it round the model as built.
        if (volumes and not self.job.get('domain_after_build')
                and self.build_farfield()):
            # The cut replaced every entity: the fluid domain is one new
            # volume and the body faces carry new tags. Re-read before
            # anything is measured or named off them.
            volumes = gmsh.model.getEntities(3)
            surfaces = gmsh.model.getEntities(2)

        bounds = gmsh.model.getBoundingBox(-1, -1)
        diagonal = math.dist(bounds[0:3], bounds[3:6])
        self._refresh_receipt_entities()
        self.statistics['import'] = {
            'volumes': len(volumes), 'surfaces': len(surfaces),
            'boundingBox': list(bounds), 'diagonal': diagonal,
            # WP-01 F-35, extended by C31-04. See `self.import_receipts` for
            # the schema.
            'entitySchemaVersion': int(
                self.job.get('entitySchemaVersion') or 1),
            'sources': list(self.import_receipts),
            'topologyChanges': list(self.topology_changes),
        }
        for receipt in self.import_receipts:
            if not receipt['surfaces'] and not receipt['volumes']:
                self.warnings.append(
                    f'{receipt["path"]} contributed no geometry to the model')
        self.resolve_scopes(surfaces, volumes)
        self.check_nonconformal_contacts()
        self.check_conformal_contacts()
        census = self.describe_surfaces([tag for _dim, tag in surfaces])
        self.statistics['import'].update(census['statistics'])
        self.reporter.emit(
            'progress', 'import', 0.15,
            f'imported {count_text(len(volumes), "volume")}, '
            f'{count_text(len(surfaces), "surface")}{census["message"]}',
            {'diagonal_m': round(diagonal, 6), **census['details']})
