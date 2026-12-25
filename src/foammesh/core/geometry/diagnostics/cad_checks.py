"""Lazy native CAD findings used alongside tessellation diagnostics."""
from __future__ import annotations

from foammesh.core.quantities import agreeing, count_text

from .checks import Finding, Severity


#: A boolean intersection of two solids that merely touch comes back with a
#: shell but no volume. Measured on OCCT 7.8.1: two unit cubes sharing a face
#: give a common volume of 0.0, the same pair overlapped by half give
#: 0.4999999999999999, and two cubes a unit apart give 0.0 as well, with a
#: distance of 1.0. So the distance alone cannot tell contact from
#: interpenetration -- it is 0.0 for both -- and the shared volume can.
#: The fraction below is the sliver a contact is allowed to report before it
#: counts as interpenetration: a shared volume under a billionth of the
#: smaller body is boolean noise on a curved contact patch, not one body
#: growing into another. On annulus_shell.step, whose two solids share an
#: interface, the shared volume is exactly 0.0 and the whole measurement
#: costs 15 ms.
_CONTACT_VOLUME_FRACTION = 1e-9


def _volume_of(shape) -> float:
    from OCC.Core.BRepGProp import brepgprop
    from OCC.Core.GProp import GProp_GProps
    props = GProp_GProps()
    brepgprop.VolumeProperties(shape, props)
    return abs(float(props.Mass()))


def _shared_volume(left, right):
    """Volume the two solids have in common, or ``None`` if OCCT refused.

    ``None`` is not "the bodies do not overlap" -- it is "the boolean did
    not answer", and the caller keeps such a pair on the overlapping side,
    which is where this check put every contacting pair before the shared
    volume was measured at all.
    """
    from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Common
    common = BRepAlgoAPI_Common(left, right)
    common.Build()
    if not common.IsDone():
        return None
    return _volume_of(common.Shape())


def _overlap_floor(tolerance: float, volumes) -> float:
    """The smallest shared volume that still means interpenetration."""
    smallest = min((value for value in volumes if value > 0.0), default=0.0)
    return max(float(tolerance) ** 3, _CONTACT_VOLUME_FRACTION * smallest)


def _lies_in(shared, floor, left, right):
    """0 or 1, the body that is whole in the other one, or ``None``.

    DP-8375. A bed from wall to wall of a hall shares all of its own volume
    with it and has no part outside: it is cut out of the hall, as the same
    two bodies are when they come as two surfaces. The same body twice, and
    bodies with a part outside each other, are no such pair.
    """
    if shared is None or shared <= floor or abs(left - right) <= floor:
        return None
    smaller = 0 if left < right else 1
    # Measured on curved walls, a volume is right to about a millionth.
    slack = max(floor, 1e-6 * min(left, right))
    return smaller if min(left, right) - shared <= slack else None


def _body_pairs(bodies, *, tolerance, pair_limit, intersection_limit):
    """Sort the body pairs that are not apart into overlaps and contacts.

    The distance is the cheap screen: pairs that stand apart never reach the
    boolean. Pairs that do not stand apart are then separated by the volume
    they share, because a conjugate assembly is exactly a set of bodies that
    touch and share no volume, and routing one to a wrap fuses the regions
    the user named into a single one. A body that lies whole in another one
    stands with the contacts, and its pair says which it is in ``inside``.
    """
    from OCC.Core.BRepExtrema import BRepExtrema_DistShapeShape
    overlaps, contacts, evaluated, intersections = [], [], 0, 0
    own_volume: dict[int, float] = {}
    for left in range(len(bodies)):
        for right in range(left + 1, len(bodies)):
            if evaluated >= pair_limit:
                break
            evaluated += 1
            distance = BRepExtrema_DistShapeShape(bodies[left], bodies[right])
            distance.Perform()
            if not (distance.IsDone() and float(distance.Value()) <= tolerance):
                continue
            pair = {'body_a': left, 'body_b': right,
                    'distance': float(distance.Value())}
            if intersections >= intersection_limit:
                # Out of boolean budget. The pair is known to be in contact
                # and unknown beyond that, and unknown stays on the side the
                # check used to report for every contact.
                pair['shared_volume'] = None
                overlaps.append(pair)
                continue
            intersections += 1
            for index in (left, right):
                if index not in own_volume:
                    own_volume[index] = _volume_of(bodies[index])
            shared = _shared_volume(bodies[left], bodies[right])
            pair['shared_volume'] = shared
            floor = _overlap_floor(
                tolerance, (own_volume[left], own_volume[right]))
            inside = _lies_in(
                shared, floor, own_volume[left], own_volume[right])
            if inside is not None:
                pair['inside'] = (left, right)[inside]
                contacts.append(pair)
            elif shared is None or shared > floor:
                overlaps.append(pair)
            else:
                contacts.append(pair)
        if evaluated >= pair_limit:
            break
    complete = evaluated < pair_limit and intersections < intersection_limit
    return overlaps, contacts, evaluated, complete


def small_features_advice(told: dict, wanted: dict | None = None
                          ) -> tuple[tuple[str, ...], str]:
    """The repairs that take small faces and edges away, and what to say.

    DP-8065. *told* is what the repairs did when they were tried on the part;
    *wanted* the faces of each boundary that is never removed. A repair that
    would leave everything as it is gets no name here.
    """
    gone, kept = set(), set()
    for part in told.get('parts') or ():
        missed = {name for name, faces in (wanted or {}).items()
                  if set(faces) & set(part)
                  and set(faces) <= gone | set(part)}
        kept |= missed
        if not missed:
            gone |= set(part)
    actions, said = [], []
    if told.get('edges'):
        actions.append('cad.fix_wireframe')
        said.append('"Repair edges and vertices" joins short edges to the '
                    'ones beside them.')
    if gone:
        actions.append('cad.remove_small_faces')
        said.append('"Remove faces too small to mesh" takes away '
                    f"{count_text(len(gone), 'face')}.")
    if kept:
        names = sorted(kept)
        said.append(
            f"A repair keeps {', '.join(names[:6])}"
            + (f' and {len(names) - 6} more' if len(names) > 6 else '')
            + ', because a boundary with a name or a type of its own is '
            'never removed.')
    elif not actions:
        said.append('No repair takes them away'
                    + (', because the part would not stay whole without '
                       'them.' if told.get('not_whole') else '.'))
    return tuple(actions), ' '.join(said)


def _small_features(backend, shape, census: dict) -> dict:
    """What each repair does to the small faces and edges of *shape*."""
    size = census['small_size']
    told = {'size': size, 'edges': False, 'parts': [], 'not_whole': 0}
    # A repair OCCT gives up on takes nothing away; it raises many kinds.
    try:
        if census['small_edges']:
            _output, done = backend.run(
                shape, 'cad.fix_wireframe', {'tolerance': size})
            told['edges'] = (done['metrics_after']['small_edges']
                             < done['metrics_before']['small_edges'])
    except Exception:  # noqa: BLE001
        pass
    try:
        told.update(backend.small_faces_gone(shape, size))
    except Exception:  # noqa: BLE001
        pass
    return told


def check_cad(shape, *, tolerance: float | None = None, pair_limit: int = 200,
              intersection_limit: int = 64, unit_factor: float = 1.0,
              bounds=None):
    """Native CAD findings for *shape*.

    DP-530. *unit_factor* is metres per unit of the shape's coordinates
    (0.001 for a STEP or IGES read). A *tolerance* given is in metres and is
    converted into those units for OCCT; left out, the check runs at OCCT's
    own confusion scale in the shape's units. The census the findings carry
    is in metres either way -- it is what the Repair plan suggests a
    tolerance from, and its edge length is reported under the unit ``m``.

    DP-8065. *bounds* are the part's, in metres: its small faces and edges
    are then counted at the tolerance the Repair plan suggests.
    """
    from foammesh.core.geometry.cad.healing_pipeline import OcctHealingBackend, _analyze
    backend = OcctHealingBackend(unit_factor)
    tolerance = backend.applied_tolerance({'tolerance': tolerance})
    census = _analyze(shape, tolerance, backend.unit_factor, bounds)
    free = census['free_closed_wires'] + census['free_open_wires']
    invalid = int(not census['valid'])
    validity_count = invalid + free
    findings = [Finding(
        'cad_validity', validity_count,
        Severity.ERROR if validity_count else Severity.OK,
        ('CAD B-Rep is valid and has no free wires.' if not validity_count else
         f"CAD B-Rep has {count_text(free, 'free wire')}; "
         f"valid={census['valid']}."),
        repairable_by=('cad.fix_shape', 'cad.sew', 'cad.fix_wireframe'),
        engine_impact={'snappy': 'Invalid or unsewn B-Rep creates a leaking tessellation.'},
        details={'census': census})]
    bodies = backend.split_bodies(shape, loose_faces=False)
    overlaps, contacts, evaluated, complete = [], [], 0, True
    if len(bodies) > 1:
        overlaps, contacts, evaluated, complete = _body_pairs(
            bodies, tolerance=tolerance, pair_limit=pair_limit,
            intersection_limit=intersection_limit)
    small = census['small_faces'] + census['small_edges']
    message = (f"{count_text(census['small_faces'], 'small CAD face')}, "
               f"{count_text(census['small_edges'], 'small edge')}")
    details, repairs = {'census': census}, ()
    if small:
        # DP-8065. Tried on the part, after the bodies are compared: a repair
        # may write into the shape it is given.
        told = _small_features(backend, shape, census)
        message += f" at the tolerance of {census['small_size']:.4g} m"
        details['small_features'] = {**told, 'message': message}
        repairs, advice = small_features_advice(told)
        message += f'. {advice}'
    else:
        message += '.'
    findings.append(Finding(
        'cad_small_features', small,
        Severity.WARNING if small else Severity.OK,
        message,
        # DP-223. This reported whichever of a face area and an edge
        # length was the smaller number, which weighs a square metre
        # against a metre and is not a quantity at all. The length is
        # the one a column can state; the area stays in the census.
        characteristic_size=census['edge_length_min'],
        characteristic_unit='m',
        repairable_by=repairs,
        engine_impact={'snappy': 'Sub-cell CAD details can produce noisy surface refinement.'},
        details=details))

    counts = {'pairs_evaluated': evaluated, 'pair_limit': pair_limit,
              'intersection_limit': intersection_limit}
    findings.append(Finding(
        'overlapping_shells', len(overlaps),
        Severity.ERROR if overlaps else Severity.OK,
        f"{count_text(len(overlaps), 'interpenetrating CAD body pair')}.",
        repairable_by=(), evaluated=complete,
        engine_impact={
            'snappy': 'Interpenetrating bodies are a canonical wrap candidate.'},
        details={'pairs': overlaps[:50], **counts}))
    held = len({pair['inside'] for pair in contacts if 'inside' in pair})
    touching = sum('inside' not in pair for pair in contacts)
    said = []
    if touching or not held:
        said.append(f"{count_text(touching, 'CAD body pair')} "
                    f"{agreeing(touching, 'touches', 'touch')} without "
                    'interpenetrating.')
    if held:
        said.append(f"{count_text(held, 'CAD body', 'CAD bodies')} "
                    f"{agreeing(held, 'lies', 'lie')} whole inside another.")
    findings.append(Finding(
        'touching_shells', len(contacts),
        Severity.INFO if contacts else Severity.OK,
        ' '.join(said),
        repairable_by=(), evaluated=complete,
        engine_impact={
            'gmsh': 'Touching bodies are a conjugate assembly: the shared '
                    'face is an interface between named regions, not a defect.'},
        details={'pairs': contacts[:50], **counts}))
    return findings
