"""Job construction and the supervised launch of the Gmsh runner.

The runner is deliberately a subprocess. Gmsh aborts the process on some bad
geometry, and an abort inside the GUI would take the whole application with it.
Licensing does not require the separation (see plan 22 D1); crash isolation
does.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
import json
import logging
import re
import uuid

from foammesh.core.engine.base import StageRun
from foammesh.core.mesh.zone_names import region_word, told_apart, zone_words
from foammesh.support.error_words import error_words

from .manifest import RunBuilder, RunLayout
from .plan_derivation import (
    HEXAHEDRAL_ON_CURVES, JobIntent, PlanDerivationError,
    companion_export_formats,
    derive_from_native,
)

JOB_SCHEMA_VERSION = 1

#: C31-04. The version of the source-aware entity identity written into the
#: job and echoed back in the runner's per-source import receipt. Version 1 is
#: the source-local integer index that shipped before this: it is still
#: written, and still read by a runner that has nothing better, but it cannot
#: name an entity once a case holds more than one imported file.
ENTITY_SCHEMA_VERSION = 2


class ExecutionError(RuntimeError):
    def __init__(self, message='', *, details: dict | None = None):
        super().__init__(message)
        #: Plan 49 SR7. Structured refusal for the facade (``surface_intent_
        #: refused`` and its issues); empty for every other refusal.
        self.details = dict(details or {})


logger = logging.getLogger(__name__)

#: Plan 50 IP23 (DP-6253). What reading a configuration raises when the list
#: or the field is simply not there: ``KeyError`` from a dict and simple_db,
#: and simple_db's own ``LookupError``. Anything else is a read that failed.
_ABSENT = (LookupError,)


def _unreadable(what: str, error: BaseException) -> ExecutionError:
    """Log a failed read and make it the job preparation's refusal."""
    logger.warning('the %s could not be read: %s: %s', what,
                   type(error).__name__, error)
    return ExecutionError(
        f'the {what} could not be read from the project, so the Gmsh job '
        f'was not written: {error_words(error)}')


def _configuration_rows(db, path: str, what: str) -> dict:
    """The rows of list *path*; ``{}`` only when the project has none.

    DP-6253. ``data()`` is read first (the whole document, no copy), then
    ``getElements``; an absent list is empty, a read that fails is raised
    as an :class:`ExecutionError` naming *what*.
    """
    rows = None
    content = getattr(db, 'data', None)
    if callable(content):
        try:
            document = content() or {}
            rows = document.get(path) if '/' not in path else None
        except _ABSENT:
            rows = None
        except Exception as error:                  # noqa: BLE001 - re-raised
            raise _unreadable(what, error) from error
    if isinstance(rows, dict):
        return rows
    getter = getattr(db, 'getElements', None)
    if getter is None:
        return {}
    try:
        return dict(getter(path) or {})
    except _ABSENT:
        return {}
    except Exception as error:                      # noqa: BLE001 - re-raised
        raise _unreadable(what, error) from error


def _row_field(row, key, default, what: str):
    """One field of a configuration row; *default* only when it is absent."""
    if isinstance(row, dict):
        value = row.get(key, default)
    else:
        try:
            value = row.value(key)
        except _ABSENT:
            return default
        except Exception as error:                  # noqa: BLE001 - re-raised
            raise _unreadable(what, error) from error
    return getattr(value, 'value', value)


def assembly_layer_refusal(volumes: int) -> str:
    """Word for word what ``runner_v1`` says, said before the run starts.

    DP-52/DP-53. The runner is a standalone script executed inside WSL and
    cannot import this package, so the sentence necessarily exists twice;
    `test_the_seam_refuses_in_the_words_the_runner_would_have_used`
    reconstructs the runner's copy from its source and compares the two, so
    the pair cannot drift into two explanations of one refusal.

    Plan 50 IP28 (DP-6437). The runner grows layers in every volume a
    selection names, so a selection spanning volumes is no longer refused.
    What is still refused is a selection made only of faces two volumes
    share: nothing says which side the layer is for. *volumes* is how many
    volumes those faces all bound.
    """
    return ('the boundary layer was asked for on surfaces that bound '
            f'{volumes} volumes and on nothing else, so there '
            'is no way to tell which side of the interface it belongs '
            'on. Name a patch that bounds only the volume the layer '
            'is for as well, or set which of them is a solid on the '
            'Structure page.')


#: The section modes: Gmsh meshes a face and extrudes it one cell thick.
PLANAR_MODES = ('two_d', 'axisymmetric')


#: DP-7217. The highest order Gmsh 4.15.2 can raise a prism to.
PRISM_HIGHEST_ORDER = 2


def high_order_prism_refusal(order, layers_enabled, mode='three_d') -> str:
    """The refusal a 3D run above order 2 with boundary layers gets, or ``''``.

    DP-7217. MEASURED on ERE-1 (Gmsh 4.15.2, OpenFOAM13Runtime): sphere.step
    at 0.15 m, order 3, layers on (the default) ended with SIGABRT inside
    ``gmsh.model.mesh.generate(3)``, after "Done meshing order 3": "Error :
    FaceClosureFull not implemented for prisms of order 3", then "terminate
    called". The same job with layers off wrote its order-3 mesh. Plain Gmsh
    gives the same answer with no FoamMesh call at all: a box swept into
    prisms aborts at orders 3, 4 and 5 (and 10: "No MSH type found for P10
    prism"), and meshes at order 2; hexahedra mesh at 3 and 4; and
    ``setOrder(3)`` after a first-order mesh writes the prisms but
    ``getElementQualities`` on them then raises the same error. The layer is
    what grows the prisms, so the run is refused before it starts rather than
    crashed. A section grows no layer, so it is not refused.
    """
    try:
        order = int(float(getattr(order, 'value', order) or 1))
    except (TypeError, ValueError):
        return ''
    mode = str(getattr(mode, 'value', mode) or '').split('.')[-1].strip()
    if order <= PRISM_HIGHEST_ORDER or not layers_enabled or (
            mode in PLANAR_MODES):
        return ''
    return (f'element order {order} cannot be made with boundary layers on: '
            'the layer is built of prisms, and Gmsh 4.15.2 stops with a crash '
            f'when it raises a prism above order {PRISM_HIGHEST_ORDER}, so the '
            'run would write no mesh. Turn boundary layers off for this order, '
            'or choose order 1 or 2.')


#: DP-7730. The settings of Mesh.HighOrderOptimize that run Gmsh's elastic
#: smoother: elastic+optimization and elastic.
ELASTIC_SMOOTHING = (2, 3)


def elastic_order_refusal(order, smoothing, mode='three_d') -> str:
    """The refusal a 3D run above order 2 with elastic smoothing gets, or
    ``''``.

    DP-7730. MEASURED (Gmsh 4.15.2, a box of 30 tetrahedra and more, with and
    without a hole): settings 2 and 3 do not end at orders 3 and 4, and end
    in 0.4 s at order 2. Settings 1 and 4 end at every order, and so does a
    section.
    """
    def number(value, default):
        try:
            return int(float(getattr(value, 'value', value) or default))
        except (TypeError, ValueError):
            return default
    order = number(order, 1)
    mode = str(getattr(mode, 'value', mode) or '').split('.')[-1].strip()
    if order <= 2 or number(smoothing, 0) not in ELASTIC_SMOOTHING or (
            mode in PLANAR_MODES):
        return ''
    return (f'element order {order} cannot be smoothed with the elastic '
            'settings (2 and 3) of High order optimize: Gmsh 4.15.2 never '
            'ends on a volume mesh above order 2. Set High order optimize '
            'to 1 (optimization), 4 (fast curving) or 0 (none), or choose '
            'order 2.')


#: DP-7209. What Gmsh 4.15.2 prints just before it aborts on an element it
#: cannot raise to the asked-for order. MEASURED on ERE-1 (OpenFOAM13Runtime):
#: prisms abort at orders 3, 4 and 5 with the first and at order 10 with the
#: second; pyramids and hexahedra at orders 3 and 4 do not abort.
_HIGH_ORDER_ABORTS = (
    re.compile(r'not implemented for (?P<kind>[a-z]+) of order (?P<order>\d+)'),
    re.compile(r'No MSH type found for P(?P<order>\d+) (?P<kind>[a-z]+)'),
)


def high_order_crash_reason(log_text) -> str:
    """DP-7209. Why the run died, when Gmsh said it cannot raise an element.

    DP-7217 refuses the one case known before the run (order above 2 with
    boundary layers). Prisms from any other source -- a swept or extruded
    structure, a transfinite volume with five faces, a built model -- are
    only known once Gmsh has made them, and Gmsh then aborts (SIGABRT, no
    result file). Its log says why in one line; this turns that line into
    the reason the run result, the status line and the last-run note give,
    in place of "Gmsh itself crashed" and its thread-count advice, which do
    not apply: the same job crashes at one thread too.
    """
    text = str(log_text or '')
    for pattern in _HIGH_ORDER_ABORTS:
        found = pattern.search(text)
        if found is None:
            continue
        kind = found.group('kind').lower()
        if not kind.endswith('s'):
            kind += 's'
        order = int(found.group('order'))
        return (f'Gmsh cannot raise {kind} to order {order}; use order 2 or '
                f'1. Gmsh 4.15.2 stopped with a crash ("{found.group(0)}") '
                'and wrote no mesh. The mesh holds '
                f'{kind}, from boundary layers or a swept or structured '
                'volume, and Gmsh raises those only to order 2.')
    return expression_crash_reason(text)


def expression_crash_reason(log_text) -> str:
    """DP-8262. Why Gmsh ended on the expression of a size field.

    Said for the one case nothing before the mesh can know: a division by
    zero at a point that is no corner of the geometry. A wrong text is
    refused before (``resources/gmsh/expression_text.py``).
    """
    found = re.search(r'Error \[(?:eval|mathex::\w+\(\))\]: '
                      r'(?:Error \[\w+(?:\(\))?\]: )?(.+)',
                      str(log_text or ''))
    if found is None:
        return ''
    said = found.group(1).strip()
    if 'division by zero' in said:
        return ('the expression of a size field divides by zero at a point of '
                'the mesh, and Gmsh ends there without a mesh. Add a small '
                'number to the divisor, as in 0.1/(x + 1e-6).')
    return ('Gmsh could not read the expression of a size field and ended '
            f'without a mesh ("{said}"). Correct it on the size fields page.')


def session_crash_reason(log_text) -> str:
    """What the last lines of a session say about its end, or ``''``."""
    said = re.findall(r'what\(\):\s*(\S.*)', str(log_text or ''))
    return high_order_crash_reason(log_text) or (
        f'Gmsh stopped on an error of its own: {said[-1].strip()}'
        if said else '')


def planar_solid_refusal(mode: str, volumes: int) -> str:
    """Word for word what the runner's import says when a section job is
    given a solid (``stages/geometry.py`` ``settle_import``), said before the
    run starts.

    DP-7086. wedge.step meshed in two dimensions: the runner refused it after
    WSL had started and the geometry had been imported, and the Generate page
    said nothing beforehand. The prepared revision already counted the
    volumes, so the refusal is made here, from the same words.
    """
    count = int(volumes)
    noun = 'volume' if count == 1 else 'volumes'
    kind = 'An axisymmetric' if mode == 'axisymmetric' else 'A two-dimensional'
    return (f'{kind} mesh needs a flat section, and this model is a '
            f'solid ({count:,} {noun}). No section '
            'can be cut from an imported body: supply a flat CAD face '
            '(STEP, IGES or BREP) of the flow domain with the body cut '
            'out of it, or mesh in three dimensions. A section built '
            'on an imported solid comes from that solid, so build the '
            'section first and then choose the mesh dimension.')


def built_solid_refusal(volumes: int) -> str:
    """DP-8932. Word for word what the runner (``stages/geometry.py``
    ``require_volumes``) says of a section job whose build made a solid."""
    count = int(volumes)
    noun = 'volume' if count == 1 else 'volumes'
    return (f'Build solid made {count:,} {noun}, and Mesh dimension asks for '
            'a mesh of a flat face, which gets its one cell of thickness '
            'when it is written. Set Mesh dimension to 3D to '
            'mesh the solid: a 2D case or a wedge is already one cell thick. '
            'Or undo the step that made the solid.')


def section_refusal(prepared_geometry, mode, case_path=None) -> str:
    """The refusal a section job (*mode* ``two_d`` / ``axisymmetric``) on
    *prepared_geometry* gets, or ``''``. An uncounted revision refuses
    nothing: the runner still checks. With *case_path* the solids built on
    the import are counted too (DP-8932)."""
    mode = str(getattr(mode, 'value', mode) or '').split('.')[-1].strip()
    if mode not in PLANAR_MODES:
        return ''
    refusal = _imported_solid_refusal(prepared_geometry, mode, case_path)
    if refusal or case_path is None or not geometry_build_steps(case_path):
        return refusal
    from .geometry_build import built_volumes

    built = len(built_volumes(case_path))
    return built_solid_refusal(built) if built else ''


def built_face_refusal(case_path, mode) -> str:
    """DP-9415. Word for word what the runner (``require_volumes``) says of
    a 3D job whose model was only built and holds no solid, or ``''``."""
    mode = str(getattr(mode, 'value', mode) or 'three_d').split('.')[-1]
    if mode.strip() in PLANAR_MODES or not is_only_a_build(case_path):
        return ''
    # What has no extent one way holds no solid; the runner judges the rest.
    bounds = built_bounds(case_path)
    extents = [bounds[at + 1] - bounds[at] for at in (0, 2, 4)] \
        if bounds else [1.]
    if min(extents) > 1e-6 * max(extents):
        return ''
    return ('the model is a flat face or a set of surfaces and holds no '
            'solid, and Mesh dimension asks for a 3D mesh. Set Mesh '
            'dimension to 2D to mesh a flat face, or make a solid of it '
            'with Build solid (Extrude).')


def _imported_solid_refusal(prepared_geometry, mode, case_path=None) -> str:
    """The refusal of a section job for the solids that were imported.

    DP-9414. A model made only with Build solid stands on a throw-away box
    (:func:`seed_builder_only_case`), which the run removes: it is no solid
    of the person's, and a face built in such a case was refused for it."""
    mode = str(getattr(mode, 'value', mode) or '').split('.')[-1].strip()
    if mode not in PLANAR_MODES:
        return ''
    volumes, counted_by = prepared_volume_count(prepared_geometry)
    if counted_by == 'unknown' or volumes <= 0 or (
            case_path is not None and is_only_a_build(case_path)):
        return ''
    return planar_solid_refusal(mode, volumes)


def holed_volume_layer_refusal(volumes: int, name: str = '') -> str:
    """A selection over several volumes, one of which has a hole.

    Plan 50 IP28 (DP-6437). The runner grows layers in several volumes at
    once only where each is bounded by one shell, and refuses otherwise
    naming the volume (``stages/layers.py``). Before the run the volume
    cannot be named where only the topology records the void -- it does not
    say which domain holds it -- so that is the runner's sentence with the
    name left out.

    DP-6678. Where the prepared regions say which volume holds another
    (:func:`holed_volumes`), *name* is that volume and the sentence is the
    runner's own, word for word; *volumes* is then how many volumes the
    selection grows layers in, as the runner counts them.
    """
    if name:
        return (f'boundary layers were asked for in {volumes} volumes at '
                f'once, and volume {name} has a hole in it (its boundary is '
                'more than one shell): layers are grown in several volumes '
                'at once only where each is bounded by one shell. Name the '
                'patches of that volume alone, or of the others alone.')
    return (f'boundary layers were asked for in {volumes} volumes at once, '
            'and one of them has a hole in it (its boundary is more than one '
            'shell): layers are grown in several volumes at once only where '
            'each is bounded by one shell. Name the patches of one volume '
            'alone.')


def nothing_chosen_layer_refusal() -> str:
    """Layers on, the ticks are the answer, and nothing is ticked.

    Plan 37 F3d. ``runner_v1`` refuses this after WSL has booted and the
    geometry has been imported ("boundary layers are switched on and no
    surface was chosen to grow them"), and the Boundary layers page has said
    since Plan 33 section 1.1 that the run will be refused. Nothing it needs
    is only known inside the run, so it is refused at run start, in the same
    terms, before anything is written.
    """
    return ('boundary layers are switched on and no surface was chosen to '
            'grow them, so no layer could be grown and the mesh would have '
            'no near-wall resolution at all. Tick the surfaces a layer '
            'stands on, ask for every eligible wall, or turn boundary layers '
            'off.')


def prepared_volume_count(prepared_geometry) -> tuple[int, str]:
    """How many volumes the prepared revision recorded, and who counted them.

    The count is read rather than recomputed: `ensure_prepared` wrote it at
    prepare time from whichever route imported the geometry, and re-running
    the classifier here would put a cold read of a large STL in front of
    every run. ``unknown`` is returned for a revision prepared before this
    was recorded, and an unknown count refuses nothing.
    """
    topology = (prepared_manifest(prepared_geometry).get('preparation')
                or {}).get('topology') or {}
    source = str(topology.get('volumes_source') or 'unknown')
    try:
        volumes = int(topology.get('volumes') or 0)
    except (TypeError, ValueError):
        return 0, 'unknown'
    return volumes, source


def runner_path() -> Path:
    """Where the runner script lives on the host filesystem."""
    from resources import resource

    return Path(resource.file('gmsh/runner_v1.py')).resolve()


def _native_section(db) -> dict:
    """The ``gmsh`` section, with its periodic pairs read from the relations.

    DP-641 joined the Geometry page's cyclic pairs in here, the one reader
    every Gmsh plan, scope check and job goes through. Plan 49 SR5 (DP-5805)
    reads every translation or rotation pair from the relation store instead
    -- SR3 made each of them, from either page, a periodic relation -- and
    keeps only the affine rows of the section's own ``periodicPairs``, which
    have no relation (DP-5832). As copies: the project is not rewritten by
    reading it.
    """
    return _with_relation_periodic_pairs(_gmsh_section(db), db)


def _gmsh_section(db) -> dict:
    """Read the ``gmsh`` configuration section out of the project database.

    MEASURED: ``SimpleDB.getValue`` resolves leaf scalars only and raises
    ``LookupError`` for a section path, and SimpleDB has neither ``toDict`` nor
    ``asDict``. Reading the section through those accessors therefore returned
    ``{}`` for every real database, so a run started from the GUI discarded
    every Gmsh control the user had set and then failed deriving a size it
    could have read. ``data()`` is SimpleDB's own accessor for the content
    tree, so it is tried first and the rest are kept only as adapter fallbacks
    for the injected doubles used in unit tests.
    """
    if db is None:
        return {}
    content = getattr(db, 'data', None)
    if callable(content):
        try:
            section = (content() or {}).get('gmsh')
        except Exception:
            section = None
        if isinstance(section, dict):
            return section
    for accessor in ('getValue', 'get'):
        method = getattr(db, accessor, None)
        if method is None:
            continue
        try:
            value = method('gmsh')
        except Exception:
            continue
        if isinstance(value, dict):
            return value
    snapshot = getattr(db, 'toDict', None) or getattr(db, 'asDict', None)
    if snapshot is not None:
        try:
            return dict((snapshot() or {}).get('gmsh') or {})
        except Exception:
            return {}
    return {}


_FACE_NAME = re.compile(r'^face(\d+)$')


def group_surface_indices(group, *, read_only: bool = False) -> list[int]:
    """The imported surface indices one prepared group covers.

    WP-01 F-01. There is one producer of this ordering -- the geometry store,
    which records a ``source_ref`` per CAD face -- and this is the one reader
    of it. Nothing in the application ever wrote ``surface_indices`` or
    ``surface_index``, so a map that looked only for those keys was empty for
    every real prepared revision: MEASURED on ``duct.step``, six groups and
    ``scope_surface_map() == {}``, which silently scoped every Distance field,
    Threshold, curve control and periodic pair to nothing.

    Plan 28 names a CAD face's staged solid ``face<N>`` where ``N`` counts
    faces across the whole shape, which is the order Gmsh numbers surfaces in.
    ``face_index`` counts within one body and therefore repeats on a
    multi-body import, so the name wins where the store recorded one.

    DP-6994. Gmsh counts the faces of the solids first, so where a file holds
    faces beside them the store records Gmsh's own number (``gmsh_index``) and
    that wins over the name. *read_only* leaves out the faces Gmsh does not
    read (``gmsh_reads: false``), which have a number and no surface.
    """
    if not isinstance(group, dict):
        return []
    indices = group.get('surface_indices')
    if indices is None and group.get('surface_index') is not None:
        indices = [group['surface_index']]
    if indices:
        return [int(item) for item in indices]
    derived: list[int] = []
    for reference in group.get('source_refs') or ():
        if not isinstance(reference, dict):
            continue
        if read_only and reference.get('gmsh_reads') is False:
            continue
        place = reference.get('gmsh_index')
        if isinstance(place, int) and not isinstance(place, bool):
            derived.append(place)
            continue
        match = _FACE_NAME.match(str(reference.get('original_name') or ''))
        if match is not None:
            derived.append(int(match.group(1)))
            continue
        index = reference.get('face_index')
        if isinstance(index, int) and not isinstance(index, bool):
            derived.append(index)
            continue
        # DP-58. A tessellated file holding one `solid` block has no face to
        # index: the group is the whole file, and the store records
        # `face_index: null` beside the body it came from. Reading only the
        # two CAD keys made that group cover nothing, so it produced neither
        # an entity identity nor a legacy name.
        #
        # MEASURED across every prepared group manifest under `test_cases`: a
        # null face index appears on exactly one shape, 90 single-group STL
        # files, and on no STEP, IGES or OBJ source and no file that more than
        # one group names -- the multi-solid STL carries face indices 0 and 1.
        # The body index is the surface index there and nowhere else.
        body = reference.get('body_index')
        if isinstance(body, int) and not isinstance(body, bool):
            derived.append(body)
    return derived


def region_volume_indices(region) -> list[int]:
    """The imported volume indices one prepared region covers.

    Same fault as ``group_surface_indices``: the store writes ``solid_index``
    inside the region's ``source_ref`` and never a ``volume_indices`` key, so
    every volume control resolved to nothing.
    """
    if not isinstance(region, dict):
        return []
    indices = region.get('volume_indices')
    if indices is None and region.get('volume_index') is not None:
        indices = [region['volume_index']]
    if indices:
        return [int(item) for item in indices]
    derived: list[int] = []
    for reference in region.get('source_refs') or ():
        if not isinstance(reference, dict):
            continue
        for key in ('solid_index', 'body_index'):
            index = reference.get(key)
            if isinstance(index, int) and not isinstance(index, bool):
                derived.append(index)
                break
    return derived


def entity_id(source_id: str, kind: str, key) -> str:
    """The stable identity of one imported entity: which file, and which of it.

    C31-04. ``face0``, ``Part_1`` and ``volume0`` are labels, and the integer
    beside them is an index into *one* source file. MEASURED on a case holding
    ``duct.step`` and ``pipe.step`` prepared together: ``scope_surface_map``
    returned index ``0`` for the duct's ``face0`` and index ``0`` again for
    the pipe's, ``scope_volume_map`` returned volume index ``0`` for both
    bodies, and ``surface_names`` collapsed to six entries -- the pipe's three
    names overwriting the duct's first three -- for a model with nine
    surfaces. The runner then indexed those into one global tag list, so a
    control authored on the pipe was applied to the duct and nothing said so.

    The identity is the source's ``geometry_id`` (which the prepared revision
    already assigns and stages every file under), the kind of entity, and the
    entity's key *within that source* -- the same number as before, but no
    longer pretending to be global.
    """
    return f'{source_id}:{kind}:{key}'


def _source_of(record) -> str:
    """The ``geometry_id`` a prepared group or region belongs to."""
    if not isinstance(record, dict):
        return ''
    return str(record.get('geometry_id') or '').strip()


def group_surface_entities(group) -> list[str]:
    """The source-aware entity IDs one prepared group covers.

    Empty for a manifest with no ``geometry_id`` -- a hand-built test double,
    or a revision written before the prepared schema carried one -- which
    leaves the caller on the source-local integer path rather than inventing
    an identity that cannot be checked.
    """
    source_id = _source_of(group)
    if not source_id:
        return []
    return [entity_id(source_id, 'surface', index)
            for index in group_surface_indices(group)]


def region_volume_entities(region) -> list[str]:
    """The source-aware entity IDs one prepared region covers."""
    source_id = _source_of(region)
    if not source_id:
        return []
    return [entity_id(source_id, 'volume', index)
            for index in region_volume_indices(region)]


def shared_surface_aliases(prepared_geometry) -> dict:
    """Source id -> ``{second listing: first listing}`` of one shared face.

    DP-546. The CAD import walks each solid's faces in turn, so a face two
    solids share -- one ``TopoDS_Face`` in both shells, which is what a
    fragmented assembly is -- is listed twice: once per solid. Gmsh binds it
    once, at the first listing, and numbers every later face from there, so
    the second listing has no surface of its own. MEASURED on G6
    ``tee_with_plug.brep`` (audit 0924): eight listings, seven surfaces;
    ``body0_face2`` and ``body1_face4`` are the plug's end face seen from each
    body, and the positional join left ``body1_face4`` and its scope
    ``640cae55...`` pointing at a ninth surface that does not exist.

    The import marks such a listing as its own interface twin
    (``interface_patch_uuid == patch_uuid``: "one face, both solids"). Two
    such listings in one source are the same face when they measure the same
    area and border the same faces -- every edge of one is an edge of the
    other, so each lists the other as a neighbour. A listing that matches no
    earlier listing, or more than one, is left alone rather than guessed at.
    """
    manifest = _group_manifest(prepared_geometry)
    shared: dict[str, list[tuple]] = {}
    for group in manifest.get('groups') or ():
        if not isinstance(group, dict):
            continue
        uuid_ = str(group.get('patch_uuid') or '').strip()
        if not uuid_ or str(group.get('interface_patch_uuid') or '').strip() \
                != uuid_:
            continue
        indices = group_surface_indices(group)
        try:
            area = float(group.get('area'))
        except (TypeError, ValueError):
            continue
        if len(indices) != 1:
            continue
        rim = frozenset(str(item) for item in
                        group.get('adjacent_patch_uuids') or ()) | {uuid_}
        shared.setdefault(_source_of(group), []).append(
            (int(indices[0]), area, rim))
    aliases: dict[str, dict[int, int]] = {}
    for source, listings in shared.items():
        listings.sort(key=lambda item: item[0])
        for position, (index, area, rim) in enumerate(listings):
            partners = [earlier for earlier, other_area, other_rim
                        in listings[:position]
                        if other_rim == rim
                        and abs(other_area - area) <= 1e-9 * max(abs(area),
                                                                 1e-30)]
            if len(partners) == 1:
                first = aliases.get(source, {}).get(partners[0], partners[0])
                aliases.setdefault(source, {})[index] = first
    return aliases


def import_surface_position(aliases: dict, index: int) -> int:
    """Where listing *index* lands among the surfaces Gmsh imports, from 0.

    DP-546. A shared face's second listing is the first listing's surface,
    and every listing after a skipped one moves down by one.
    """
    first = int((aliases or {}).get(int(index), int(index)))
    return first - sum(1 for alias in (aliases or {}) if int(alias) < first)


def _with_relation_periodic_pairs(section: dict, db) -> dict:
    """*section* with ``periodicPairs`` = its affine rows + the valid periodic
    relations (``surface_roles.periodic_relation_rows``).

    A translation or rotation row of the section is not read: its relation
    is. A relation that is not valid is not lowered; ``check_job`` refuses
    the run with its name and reason.
    """
    from .surface_roles import periodic_relation_rows

    existing = section.get('periodicPairs') or {}
    lowered, _refused = periodic_relation_rows(db)
    if isinstance(existing, dict):
        items = list(existing.items())
    else:
        items = list(enumerate(existing))
    affine = [(key, row) for key, row in items if isinstance(row, dict)
              and str(row.get('transform') or '') == 'affine']
    if not lowered and len(affine) == len(items):
        return section
    section = dict(section)
    if isinstance(existing, dict) or not existing:
        merged = dict(affine)
        for row in lowered:
            merged[f'relation-{row.get("relationId") or row["name"]}'] = row
    else:
        merged = [row for _key, row in affine] + list(lowered)
    section['periodicPairs'] = merged
    return section


def job_interface_pairs(db, intent) -> list[dict]:
    """The ``interfacePairs`` a job carries: the Geometry page's rows and,
    Plan 49 SR5, the region-interface relations of the SR1 store (one pair
    per coupling; see ``surface_roles.relation_interface_pairs``)."""
    from .surface_roles import relation_interface_pairs
    rows = interface_pair_rows(db)
    block = getattr(intent, 'surface_intent', None) or {}
    if not block:
        return rows
    return relation_interface_pairs(block, rows)


def interface_pair_rows(db) -> list[dict]:
    """The enabled ``interfacePairs`` rows, in the job's shape.

    DP-548. The Geometry page's pair editor saves a row, the snappy route
    reads it (``CaseBuilder.interface_pairs``), and the Gmsh job never carried
    it: MEASURED on G6 ``tee_with_plug.brep`` (audit 0924), whose H5 held
    ``tee_plug_contact`` while ``job.json`` and ``result.json`` named no pair,
    so nothing could say whether the 36-face interface came from the pair or
    from the face the two solids share. The runner acts on none of these; it
    is given them so it can say, pair by pair, what the mesh did there.
    """
    # Plan 50 IP23 (DP-6253). Any error used to read as "no pairs", so a
    # project whose pairs could not be read meshed as one that had none.
    what = 'interface pairs'
    rows = _configuration_rows(db, 'interfacePairs', what)

    def field(row, key, default=None):
        return _row_field(row, key, default, what)

    pairs = []
    for key, row in sorted((rows or {}).items(), key=lambda item: str(item[0])):
        if not bool(field(row, 'enabled', True)):
            continue
        master = str(field(row, 'masterScopeToken', '') or '').strip()
        slave = str(field(row, 'slaveScopeToken', '') or '').strip()
        name = str(field(row, 'name', '') or '').strip()
        try:
            tolerance = float(field(row, 'matchTolerance', 1e-6))
        except (TypeError, ValueError):
            tolerance = 1e-6
        transform = str(field(row, 'transform', 'coincident') or '')
        entry = {
            'pairId': name or str(key),
            'name': name or str(key),
            'coupling': str(field(row, 'coupling', 'conformal') or ''),
            'transform': transform,
            'masterScope': master,
            'slaveScope': slave,
            'matchTolerance': tolerance,
        }
        if transform != 'coincident':
            # DP-641. The values a transformed pair is built from; dropped
            # here, the transform could not reach the job at all.
            def vector(stem, default):
                values = []
                for axis, fallback in zip('XYZ', default):
                    try:
                        values.append(float(field(row, f'{stem}{axis}',
                                                  fallback)))
                    except (TypeError, ValueError):
                        values.append(fallback)
                return values
            try:
                angle = float(field(row, 'rotationAngleDegrees', 0.0) or 0.0)
            except (TypeError, ValueError):
                angle = 0.0
            entry.update({
                'translation': vector('translation', (0.0, 0.0, 0.0)),
                'rotationCentre': vector('rotationCentre', (0.0, 0.0, 0.0)),
                'rotationAxis': vector('rotationAxis', (0.0, 0.0, 1.0)),
                'rotationAngleDegrees': angle})
        pairs.append(entry)
    return pairs


def seed_point(prepared_geometry):
    """The fluid seed the prepared revision recorded, in metres, or ``None``.

    Plan 30 WP-06a/b. The runner reads ``seedPoint`` to decide which shell of
    a tessellated import is the domain.

    DP-6540. This is the *fallback* only (:func:`current_seed_point` reads
    the Region page first). The revision's seed is frozen when it is
    prepared: the automatic preparation records the first region's point,
    the window's Prepare records none, and a region added or moved later
    never reaches it until the geometry itself changes. So it is not "the
    user's point"; it is what the revision saw, or the import's own
    fluid-seed diagnosis.
    """
    manifest = prepared_manifest(prepared_geometry)
    values = manifest.get('fluid_seed')
    if not values:
        return None
    try:
        seed = [float(value) for value in values]
    except (TypeError, ValueError):
        return None
    return seed if len(seed) == 3 else None


#: DP-6540. ``build_job``'s default: write the prepared revision's seed.
PREPARED_SEED = object()


def current_seed_point(db, prepared_geometry, *, farfield: bool = False):
    """The job's ``seedPoint``: the Region page's point as it is now.

    DP-6540. snappy reads every current region point each time it writes
    its dictionary (``CaseBuilder._fluid_seeds``); the Gmsh job read the
    seed frozen on the prepared revision, so after moving the region onto an
    inner shell snappy followed and Gmsh meshed the old (or the
    depth-alternation) shell. The runner takes one seed, the point whose
    innermost enclosing shell is meshed as fluid, so the rule is the one
    snappy applies to a single region: the first fluid region in Region page
    order (a row with no type is a fluid), else the first region. With no
    readable region the prepared revision's seed is the fallback.

    With a generated farfield (``farfield``) there is no seed (``None``,
    nesting decides). The seed is matched against the *imported* shells
    (``shell_topology.apply_roles``), and the farfield is not one of them:
    on CAD it is cut after the import and the seed is not read at all, and
    on a tessellated import the runner builds none. The region point of an
    external flow is outside the body, so it would name no shell and the
    runner would refuse the run ("outside every shell"); the prepared seed
    is no better, as the automatic preparation records the same point.
    """
    if farfield:
        return None
    getter = getattr(db, 'getElements', None)
    regions = {}
    if getter is not None:
        try:
            regions = dict(getter('region') or {})
        except Exception:  # noqa: BLE001 - a case without the list
            regions = {}

    def order(key):
        text = str(key)
        return (0, int(text), '') if text.isdigit() else (1, 0, text)

    readable = []
    for key in sorted(regions, key=order):
        region = regions[key]
        try:
            point = [float(value) for value in region.vector('point')]
        except Exception:  # noqa: BLE001 - an unreadable point seeds nothing
            continue
        if len(point) != 3:
            continue
        try:
            kind = region.value('type')
        except Exception:  # noqa: BLE001 - a row without a type is a fluid
            kind = None
        kind = str(getattr(kind, 'value', kind) or 'fluid').lower()
        readable.append((kind, point))
    for kind, point in readable:
        if kind == 'fluid':
            return point
    if readable:
        return readable[0][1]
    return seed_point(prepared_geometry)


def typed_solid_regions(db) -> set:
    """Prepared region UUIDs the user typed solid and left included.

    The prepared manifest keeps the type a region was imported with; applying
    "how many regions?" types the volume control instead, so the runner could
    not tell a solid nested in the fluid from a hole (G10).
    """
    getter = getattr(db, 'getElements', None)
    if getter is None:
        return set()
    try:
        rows = dict(getter('gmsh/volumeControls') or {})
    except Exception:  # noqa: BLE001 - a case without the list
        return set()
    from foammesh.core.mesh.cad_solids import typing_of

    return {token for token, item in typing_of(rows).items()
            if item.get('included', True)
            and str(item.get('type') or '').lower() == 'solid'}


def _regions_by_file(prepared_geometry) -> dict[str, list[str]]:
    """``{geometry id: the prepared regions of that file}``."""
    found: dict[str, list[str]] = {}
    for region in _group_manifest(prepared_geometry).get('regions') or ():
        if isinstance(region, dict) and region.get('region_uuid'):
            found.setdefault(str(region.get('geometry_id') or ''),
                             []).append(str(region['region_uuid']))
    return found


def cell_zone_region_names(db, prepared_geometry) -> dict:
    """Prepared region UUID -> tree name, for each body that is a cell zone
    inside a region and has a file of its own.

    DP-6738. Only a multi-body CAD import stamps its bodies with the region
    each stands for (``regionUuid``). A cylinder imported as its own file
    has none, so nothing tied the body typed *Cell zone* to the volume Gmsh
    makes of it. MEASURED: the cylinder of a CAD file published as
    ``Part_1_87930a5c`` and the one of an STL file was cut out as a hole,
    and the export then found no cells in a cell zone ``rotor``. The file is
    the link: where it holds one region, that region is the body.

    DP-8034. A body whose surfaces are internal faces (porous, or turning
    with its cells) has no interface relation and is a cell zone too.
    MEASURED: its six STL sides were embedded in the volume around it, whose
    cells were one zone, and the mesh had no ``cellZones``.
    """
    from foammesh.core.gmsh.surface_roles import _document
    from foammesh.core.geometry.zone_bodies import (
        zone_interfaces, zones_of_internal_faces)

    document = _document(db)
    if not document:
        return {}
    bodies = {**zones_of_internal_faces(document),
              **{item.zone_volume: item.zone_name
                 for item in zone_interfaces(document)}}
    if not bodies:
        return {}
    by_source = _regions_by_file(prepared_geometry)
    rows = [(str(key), row) for key, row in
            (document.get('geometry') or {}).items()
            if isinstance(row, dict)
            and str(getattr(row.get('gType'), 'value', row.get('gType')))
            == 'volume']
    files = [str(row.get('geometryId') or '') for _key, row in rows]
    names: dict[str, str] = {}
    for key, row in rows:
        if key not in bodies:
            continue
        own = str(row.get('regionUuid') or '').strip()
        source = str(row.get('geometryId') or '')
        found = by_source.get(source) or []
        if own:
            names[own] = bodies[key]
        elif len(found) == 1 and files.count(source) == 1:
            names[found[0]] = bodies[key]
    return names


def body_zone_words(db, prepared_geometry) -> dict:
    """Published volume name -> the word of its cell zone, for each body
    typed Cell zone.

    DP-8944. A mesh of one region has no ``cellZones``: the region is the
    mesh. It is a zone all the same when its body is one, and the setting
    that acts on it looks for its cells by that word.
    """
    from foammesh.core.gmsh.surface_roles import _document
    from foammesh.core.quality.asked_zones import asked

    document = _document(db)
    words = {item['name']: item['zone'] for item in asked(document or {})}
    if not words:
        return {}
    by_source = _regions_by_file(prepared_geometry)
    tokens = {}
    for row in document['geometry'].values():
        def text(name):
            return str(getattr(row.get(name), 'value', row.get(name)) or '')

        if text('gType') != 'volume' or text('cfdType') != 'cellZone' \
                or text('name') not in words:
            continue
        found = by_source.get(text('geometryId')) or []
        token = text('regionUuid') or (found[0] if len(found) == 1 else '')
        if token:
            tokens[token] = words[text('name')]
    return {name: item['type'] for name, item in volume_types(
        prepared_geometry, tokens, {
            **region_display_names(db, prepared_geometry),
            **cell_zone_region_names(db, prepared_geometry)}).items()}


def shell_roles(prepared_geometry, solid_regions=(),
                zone_regions=()) -> dict:
    """Staged file stem -> the role its shell was declared to have.

    Only geometries that say something appear here: the runner infers a role
    from nesting for every shell it is told nothing about, and that inference
    is what a box with an obstacle in it needs. A geometry whose regions are
    all excluded is a hole, one whose regions are all solid is a body, and
    the shells of a file that holds several are numbered ``stem#1``, ``#2``
    -- which a whole-file declaration does not name, so the runner reports it
    as unmatched rather than silently applying it to one of them.

    DP-6738. A source whose every region is a cell zone inside a region
    (``zone_regions``) is meshed too: left to nesting, it is a hole.
    """
    manifest = prepared_manifest(prepared_geometry)
    roles: dict[str, str] = {}
    for record in manifest.get('sources') or ():
        if not isinstance(record, dict):
            continue
        role = str(record.get('shell_role') or '').strip().lower()
        name = str(record.get('prepared_name') or '')
        if not role or not name:
            continue
        roles[Path(name).stem] = role
    # A source whose every region the user typed solid is a body, not a hole.
    by_source: dict[str, list[str]] = {}
    for region in _group_manifest(prepared_geometry).get('regions') or ():
        if isinstance(region, dict) and region.get('included', True):
            by_source.setdefault(str(region.get('geometry_id') or ''),
                                 []).append(
                str(region.get('region_uuid') or ''))
    for source, tokens in by_source.items():
        if (source and source not in roles and tokens
                and all(token in set(solid_regions) for token in tokens)):
            roles[source] = 'solid'
        elif (source and source not in roles and tokens
                and all(token in set(zone_regions) for token in tokens)):
            roles[source] = 'fluid'
    return roles


def zone_shells(prepared_geometry, zone_regions=()) -> list[str]:
    """The staged file stems whose every region is a cell zone inside a
    region: the runner makes a hole of a body inside one (DP-8034)."""
    zones = set(zone_regions or ())
    if not zones:
        return []
    by_source: dict[str, list[str]] = {}
    for region in _group_manifest(prepared_geometry).get('regions') or ():
        if isinstance(region, dict) and region.get('included', True):
            by_source.setdefault(str(region.get('geometry_id') or ''),
                                 []).append(
                str(region.get('region_uuid') or ''))
    return sorted(source for source, tokens in by_source.items()
                  if source and all(token in zones for token in tokens))


def scope_surface_map(prepared_geometry) -> dict:
    """Prepared scope token -> imported surface indices.

    Gmsh numbers surfaces in import order, and the prepared geometry records
    the same order when it stages the CAD, so an index is a stable handle.
    A scope this cannot place is simply absent, and the runner reports it as
    unresolved rather than refining nothing and calling it done.
    """
    if prepared_geometry is None:
        return {}
    manifest = _group_manifest(prepared_geometry)
    groups = manifest.get('groups') or ()
    # DP-546. The index a group records is its listing in the face walk; the
    # index Gmsh gives it skips every second listing of a shared face.
    shared = shared_surface_aliases(prepared_geometry)
    mapping: dict[str, list[int]] = {}
    for group in groups:
        if not isinstance(group, dict):
            continue
        token = str(group.get('patch_uuid') or '').strip()
        if not token:
            continue
        indices = group_surface_indices(group, read_only=True)
        if not indices:
            continue
        aliases = shared.get(_source_of(group)) or {}
        mapping[token] = [import_surface_position(aliases, index)
                          for index in indices]
    return mapping


def scope_volume_map(prepared_geometry) -> dict:
    """Prepared region token -> imported volume indices.

    Volume controls scope to regions, not surfaces, so they resolve against a
    separate map. Without it every volume control silently matches nothing.
    """
    if prepared_geometry is None:
        return {}
    manifest = _group_manifest(prepared_geometry)
    mapping: dict[str, list[int]] = {}
    for region in manifest.get('regions') or ():
        if not isinstance(region, dict):
            continue
        token = str(region.get('region_uuid') or '').strip()
        if not token:
            continue
        indices = region_volume_indices(region)
        if indices:
            mapping[token] = indices
    return mapping


def region_display_names(db, prepared_geometry=None) -> dict:
    """Prepared region UUID -> the name the project tree shows for that body.

    DP-419. A Gmsh cell zone was named from the prepared region record alone,
    which is written once at import from whatever the CAD file called its
    solid and is never rewritten. The snappy branch names the same thing from
    the *volume row in the tree*, which the user can rename and type a
    CellZone on. MEASURED on all four models this campaign meshed on both
    engines: Gmsh published `Part_1_solid_1_11ff99c5` where snappy published
    `coaxial_ducts_core`, for the same model and the same two regions. Two
    stores with nothing between them.

    The volume row now carries the region it stands for, so this is the link.
    A row with no `regionUuid` -- every row a project saved before DP-419, and
    every volume the tree composed rather than read -- simply is not here, and
    the region keeps the name it always had.

    DP-8908. A body imported as a file of its own has no `regionUuid` either,
    and renaming it did not rename its cell zone. With *prepared_geometry* the
    file is the link, where it holds one region and one body.
    """
    # Plan 50 IP23 (DP-6253). Any error used to read as "no volume rows",
    # so the zones published under the importer's names and nothing said why.
    what = 'volume rows of the project tree'
    rows = _configuration_rows(db, 'geometry', what)

    def field(row, key):
        return str(_row_field(row, key, '', what) or '').strip()

    names: dict[str, str] = {}
    for row in (rows or {}).values():
        if field(row, 'gType') != 'volume':
            continue
        token = field(row, 'regionUuid')
        label = field(row, 'name')
        if token and label:
            names[token] = label
    names.update(typed_region_names(db))
    if prepared_geometry is None:
        return names
    by_source = _regions_by_file(prepared_geometry)
    bodies = [(field(row, 'geometryId'), field(row, 'name'),
               field(row, 'regionUuid')) for row in (rows or {}).values()
              if field(row, 'gType') == 'volume']
    files = [source for source, _label, _own in bodies]
    held = {region_word(label).lower() for label in names.values()}
    for source, label, own in bodies:
        found = by_source.get(source) or []
        if own or not label or len(found) != 1 or files.count(source) != 1 \
                or found[0] in names:
            continue
        # The export knows the typed regions only, and looks for their plain
        # words: this body is the one that is told apart from them.
        word = region_word(label)
        names[found[0]] = label if word.lower() not in held \
            else told_apart(word[:39], found[0])
    return names


def typed_region_names(db) -> dict:
    """Prepared region UUID -> the name "how many regions?" applied to it.

    DP-865. On Gmsh a region is a solid (Plan 36 RP11), and applying one
    types the solid's volume control (``volumeType``) under the name the user
    gave it. The tree's volume row was the only name this module read, and a
    case built without the tree -- the facade, the CLI, the campaign --
    has no such row, so MEASURED on jacketed_pipe and shell_and_tube the
    zones published as ``Part_1_solid_1``/``_2`` while the regions applied
    were ``fluid``/``jacket`` and ``shell``/``tube``. A typed control is the
    region; its name is what the zone is called. An untyped control is a
    sizing control and names nothing.
    """
    getter = getattr(db, 'getElements', None)
    if getter is None:
        return {}
    try:
        rows = dict(getter('gmsh/volumeControls') or {})
    except _ABSENT:  # a case without the list
        return {}
    except Exception as error:                      # noqa: BLE001 - re-raised
        # Plan 50 IP23 (DP-6253): unreadable is not absent.
        raise _unreadable('region names of the volume controls',
                          error) from error
    from foammesh.core.mesh.cad_solids import typing_of

    names: dict[str, str] = {}
    for token, item in typing_of(rows).items():
        label = str(item.get('name') or '').strip()
        if token and label and item.get('type'):
            names[token] = label
    return names


def _patch_labels(manifest) -> set:
    """Every name the surfaces of this revision publish under.

    DP-419. A Gmsh model holds its physical surfaces and its physical volumes
    in one namespace, so a region cannot take a name a patch already has. The
    region's own ``solver_name`` was disambiguated against exactly this set
    when it was prepared; a name read off the tree has not been, so it is
    checked here before it is taken.
    """
    labels = set()
    for group in (manifest or {}).get('groups') or ():
        label = str((group or {}).get('solver_name')
                    or (group or {}).get('name') or '').strip()
        if label:
            labels.add(label)
    return labels


def _own_names(manifest, words) -> set:
    """What the regions of this revision nobody named are published under."""
    return {str(region.get('solver_name') or region.get('name') or '').strip()
            for region in (manifest or {}).get('regions') or ()
            if isinstance(region, dict)
            and str(region.get('region_uuid') or '').strip() not in words}


def _chosen_name(region, words: dict, taken: set | None = None) -> str:
    """What the region publishes under: the tree's word for it, or its own.

    DP-419. The tree's name is a display name -- the user may have typed a
    space into it -- so it is written as the word ``zone_words`` makes of it
    (*words*). A region the tree has no name for keeps the name it was
    prepared with.

    DP-7743. A word OpenFOAM reserves, or one a patch of the same revision
    publishes under, is told apart as two regions of one word are. The region
    used to fall back on the name the CAD file gave it, and the export, which
    looks for the name the person gave it, refused the mesh.
    """
    from foammesh.core.geometry.patches.ops import RESERVED_NAMES
    from foammesh.core.mesh.zone_names import told_apart

    own = str((region or {}).get('solver_name')
              or (region or {}).get('name') or '').strip()
    token = str((region or {}).get('region_uuid') or '').strip()
    word = str((words or {}).get(token) or '') if token else ''
    if not word:
        return own
    if word in RESERVED_NAMES or word in (taken or set()):
        return told_apart(word, token)
    return word


def volume_names(prepared_geometry, chosen: dict | None = None) -> dict:
    """Imported volume tag (1-based, as a string) -> region name."""
    if prepared_geometry is None:
        return {}
    manifest = _group_manifest(prepared_geometry)
    words = zone_words(chosen or {})
    taken = _patch_labels(manifest) | _own_names(manifest, words)
    names: dict[str, str] = {}
    for region in manifest.get('regions') or ():
        if not isinstance(region, dict):
            continue
        indices = region_volume_indices(region)
        label = _chosen_name(region, words, taken)
        if not label:
            continue
        for index in indices:
            names[str(int(index) + 1)] = label
    return names


def solid_volume_names(prepared_geometry, solid_regions=(),
                       chosen: dict | None = None) -> list:
    """DP-6739. The published names of the regions that are solid.

    A region is solid when the prepared manifest says so (``region_type``,
    a FoamCAD body or an import) or the person typed it solid
    (:func:`typed_solid_regions`). Named as :func:`volume_names` names them,
    so the runner finds each in ``volumeNames``.
    """
    if prepared_geometry is None:
        return []
    manifest = _group_manifest(prepared_geometry)
    words = zone_words(chosen or {})
    taken = _patch_labels(manifest) | _own_names(manifest, words)
    typed = {str(token) for token in solid_regions or ()}
    found = set()
    for region in manifest.get('regions') or ():
        if not isinstance(region, dict):
            continue
        kind = str(region.get('region_type') or '').strip().lower()
        token = str(region.get('region_uuid') or '').strip()
        if kind != 'solid' and not (token and token in typed):
            continue
        label = _chosen_name(region, words, taken)
        if label:
            found.add(label)
    return sorted(found)


def volume_types(prepared_geometry, types: dict | None,
                 chosen: dict | None = None) -> dict:
    """Published volume name -> ``{'type', 'region_type'}``, for the typed.

    Plan 36 RP11. *types* maps a prepared ``region_uuid`` to ``fluid`` or
    ``solid`` -- the Gmsh volume controls' ``volumeType``. The name is the one
    ``volume_names`` publishes the region under, so the publisher's region
    metadata (looked up by physical name) finds it. An untyped region is not
    here and publishes as it always did.
    """
    if prepared_geometry is None or not types:
        return {}
    manifest = _group_manifest(prepared_geometry)
    words = zone_words(chosen or {})
    taken = _patch_labels(manifest) | _own_names(manifest, words)
    out: dict[str, dict] = {}
    for region in manifest.get('regions') or ():
        if not isinstance(region, dict):
            continue
        token = str(region.get('region_uuid') or '').strip()
        kind = str((types or {}).get(token) or '').strip()
        if not token or not kind:
            continue
        label = _chosen_name(region, words, taken)
        if label:
            out[label] = {'type': kind, 'region_type': kind}
    return out


def volume_fallback_names(prepared_geometry,
                          chosen: dict | None = None) -> dict:
    """Source ID -> what to call a volume of that source no region claimed.

    DP-423. An imported surface that closes into more than one volume gets
    one region record, not one per volume: the feature-angle split path
    writes ``regions = [{...'solid_index': 0}]`` at ``geometry/store.py:975``
    whatever the file turns out to hold. So only the first volume is ever
    named, and the runner called the rest after the Gmsh tag they happened to
    get. MEASURED on six meshes: ``box_with_cavity`` named 1 of 8 zones,
    ``venturi`` 1 of 8, ``heat_exchanger`` 1 of 11, ``manifold`` 1 of 12,
    ``centrifugal_impeller`` 1 of 49, ``finned_tube`` 1 of 52 -- 134 of 140
    zones carrying a name with no relation to the model.

    The volumes are not unattributed, though. The runner knows which file
    produced each one and in what order (``{source}:volume:{n}``), and the
    user named that file once. So an unclaimed volume is named after the
    region that file prepared, with its position appended -- and the first
    volume, which the region already names, is left exactly as it was.

    Only where the file prepared exactly one region. Where it prepared
    several there is no telling which of them an unclaimed volume belongs to,
    and naming it after whichever came first would be a guess presented as a
    fact. That is not a narrow escape: all six models above prepare one
    region per source, including the two-source ``centrifugal_impeller``.
    """
    manifest = _group_manifest(prepared_geometry)
    words = zone_words(chosen or {})
    taken = _patch_labels(manifest) | _own_names(manifest, words)
    counted: dict[str, int] = {}
    labels: dict[str, str] = {}
    for region in manifest.get('regions') or ():
        if not isinstance(region, dict):
            continue
        source = _source_of(region)
        if not source:
            continue
        counted[source] = counted.get(source, 0) + 1
        labels[source] = _chosen_name(region, words, taken)
    return {source: label for source, label in labels.items()
            if counted.get(source) == 1 and label}


def scope_entity_map(prepared_geometry) -> dict:
    """Prepared scope token -> the source-aware entity IDs it covers.

    C31-04. This is the map the runner resolves against; ``scope_surface_map``
    and ``scope_volume_map`` remain beside it as the version-1 form, read only
    by a runner or a fixture that has no entity map, and correct only while a
    case holds a single imported file.
    """
    manifest = _group_manifest(prepared_geometry)
    surfaces: dict[str, list[str]] = {}
    for group in manifest.get('groups') or ():
        token = str((group or {}).get('patch_uuid') or '').strip()
        entities = group_surface_entities(group)
        if token and entities:
            surfaces[token] = entities
    volumes: dict[str, list[str]] = {}
    for region in manifest.get('regions') or ():
        token = str((region or {}).get('region_uuid') or '').strip()
        entities = region_volume_entities(region)
        if token and entities:
            volumes[token] = entities
    return {'surfaces': surfaces, 'volumes': volumes}


def entity_name_map(prepared_geometry, chosen: dict | None = None) -> dict:
    """Entity ID -> the solver name its group or region publishes under.

    The same collision as the scopes: ``surface_names`` keys on a global tag
    computed from a source-local index, so on the two-source duct/pipe case it
    lost three of the duct's six names to the pipe's three and never mentioned
    surfaces 7-9 at all.
    """
    manifest = _group_manifest(prepared_geometry)
    surfaces: dict[str, str] = {}
    for group in manifest.get('groups') or ():
        label = str((group or {}).get('solver_name')
                    or (group or {}).get('name') or '').strip()
        if not label:
            continue
        for identity in group_surface_entities(group):
            surfaces[identity] = label
    volumes: dict[str, str] = {}
    words = zone_words(chosen or {})
    taken = set(surfaces.values()) | _own_names(manifest, words)
    for region in manifest.get('regions') or ():
        label = _chosen_name(region, words, taken)
        if not label:
            continue
        for identity in region_volume_entities(region):
            volumes[identity] = label
    return {'surfaces': surfaces, 'volumes': volumes}


def body_label_map(prepared_geometry) -> dict:
    """Entity ID of a volume -> the name the pages show for that body.

    DP-8535. A message said "edge2 (solid 1)" where the Layers list said
    "Part 1 solid 1".
    """
    return {identity: str(region.get('display_name') or '').strip()
            for region in _group_manifest(prepared_geometry).get('regions')
            or () if isinstance(region, dict)
            for identity in region_volume_entities(region)}


def surface_volume_map(prepared_geometry) -> dict:
    """Entity ID of a face -> that of the one volume the import found it on.

    DP-8318. Two bodies of one file that touch on a part of a wall: the run
    joins them, and the face of the small one then bounds both. Whose face
    was ticked is known here only. A face two bodies carry as one is of both,
    so it is left out.
    """
    manifest = _group_manifest(prepared_geometry)
    partners = _interface_partners(manifest)
    twins = set(partners) | set(partners.values())
    bodies: dict[str, set] = {}
    for region in manifest.get('regions') or ():
        volumes = region_volume_entities(region)
        for uuid in (region or {}).get('boundary_patch_uuids') or ():
            bodies.setdefault(str(uuid).strip(), set()).add(
                volumes[0] if len(volumes) == 1 else '')
    found = {}
    for group in manifest.get('groups') or ():
        uuid = str((group or {}).get('patch_uuid') or '').strip()
        own = bodies.get(uuid, set()) - {''}
        if len(own) == 1 == len(bodies[uuid]) and uuid not in twins:
            for identity in group_surface_entities(group):
                found[identity] = next(iter(own))
    return found


def source_identity_records(prepared_geometry) -> list[dict]:
    """One record per staged source, in the order the job lists its geometry.

    The runner receives a list of paths and has no way to tell which prepared
    source each one is; this is that join, and it is what turns "the surfaces
    this file added" into entity IDs the scopes are keyed on. ``confidence``
    is the weakest mapping confidence the prepared revision recorded for the
    source's own groups, carried so the receipt can say how much the mapping
    is worth rather than implying it is exact.
    """
    manifest = prepared_manifest(prepared_geometry)
    groups = _group_manifest(prepared_geometry).get('groups') or ()
    shared = shared_surface_aliases(prepared_geometry)
    confidence: dict[str, float] = {}
    counted: dict[str, int] = {}
    numbered: dict[str, set] = {}
    loose: dict[str, set] = {}
    for group in groups:
        source_id = _source_of(group)
        if not source_id:
            continue
        value = float((group or {}).get('mapping_confidence', 1.0) or 0.0)
        confidence[source_id] = min(confidence.get(source_id, 1.0), value)
        indices = group_surface_indices(group, read_only=True)
        counted[source_id] = counted.get(source_id, 0) + len(indices)
        numbered.setdefault(source_id, set()).update(indices)
        loose.setdefault(source_id, set()).update(
            set(group_surface_indices(group)) - set(indices))
    records = []
    for index, record in enumerate(manifest.get('sources') or ()):
        if not isinstance(record, dict):
            continue
        source_id = str(record.get('geometry_id') or '').strip()
        records.append({
            'index': index,
            'source_id': source_id,
            'prepared_name': str(record.get('prepared_name') or ''),
            'display_name': str(record.get('display_name') or ''),
            'source_format': str(record.get('source_format') or ''),
            'declared_surfaces': counted.get(source_id, 0),
            'mapping_confidence': confidence.get(source_id, 1.0),
            # DP-546. Listings of a face two solids share, second -> first:
            # Gmsh imports that face once, so the runner must not spend an
            # imported surface on the second listing.
            'shared_surfaces': {
                str(alias): int(first) for alias, first in sorted(
                    (shared.get(source_id) or {}).items())},
            # DP-6122. The number each listing of the file goes by, in file
            # order. A body the interface split cut keeps its solids' own
            # numbers -- `face1`, `face2` once `face0` became the interface --
            # and the runner, which numbered listings by position, gave
            # `face1`'s name to the second listing.
            'surface_indices': sorted(numbered.get(source_id) or ()),
            # DP-7582. The faces that lie beside the file's solids. Gmsh
            # leaves them out of a plain import; the runner brings in the
            # ones an internal face or a baffle is on.
            **({'loose_surfaces': sorted(loose[source_id])}
               if loose.get(source_id) else {}),
        })
    return records


def _group_manifest(prepared_geometry) -> dict:
    """The prepared group manifest, however the caller carries it.

    The facade passes ``prepared.reference`` -- a ``PreparedGeometryRef``,
    which holds ``group_manifest_path`` and *not* the manifest itself. Reading
    only the in-memory attribute therefore found nothing on the single code
    path that matters, so every derived name came back empty and every Gmsh
    patch published as ``face_<tag>``. MEASURED on the finned heat sink: 132 of
    132 patches unrated for fidelity.
    """
    if isinstance(prepared_geometry, dict):
        # R60/R152. `geometry.prepared.current` hands the GUI plain JSON, not
        # a `PreparedGeometryRef`, so a page asking which patch is surface 2
        # got `{}` from every getattr below and had nothing to show but the
        # bare index the dialog already displayed.
        manifest = prepared_geometry.get('group_manifest')
        if isinstance(manifest, dict) and manifest:
            return manifest
        if 'groups' in prepared_geometry or 'regions' in prepared_geometry:
            return prepared_geometry
        return {}
    manifest = getattr(prepared_geometry, 'group_manifest', None)
    if manifest:
        return manifest
    path = getattr(prepared_geometry, 'group_manifest_path', None)
    if path is None:
        return {}
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def surface_tag_offsets(prepared_geometry) -> dict:
    """Source id -> how many surfaces were imported before that source.

    DP-470. `group_surface_indices` counts within one file, and the two
    readers of it below turned a source-local index into a Gmsh tag by adding
    one -- which is right for a single source and wrong for every source after
    the first. Two single-solid STLs both yield index 0, both claim tag 1, and
    the DP-58 rule then drops the tag rather than let one name the other's
    surface. Correct, and it means no multi-source model can offer a boundary
    to size at all: MEASURED on `tube_bundle`, whose prepared geometry holds
    two named groups and answered zero names.

    What was missing when DP-58 was written is now on the record. C31-04 added
    the source table, and each entry carries `declared_surfaces` and the
    `index` the job lists its geometry in -- which is the same order Gmsh
    imports in, and so is the offset. `tube_bundle` declares one surface and
    `tube_bundle_farfield` declares one, so their tags are 1 and 2 rather than
    1 and 1.

    Empty when the table cannot carry the arithmetic -- a source declaring no
    surfaces leaves every source after it unplaceable -- and an empty answer
    puts both readers back on the source-local path, where the DP-58 rule
    still protects them.
    """
    records = source_identity_records(prepared_geometry)
    if not records:
        return {}
    offsets: dict[str, int] = {}
    running = 0
    for record in sorted(records, key=lambda item: int(item.get('index') or 0)):
        source = str(record.get('source_id') or '').strip()
        declared = int(record.get('declared_surfaces') or 0)
        if not source or declared < 1:
            return {}
        offsets[source] = running
        # DP-546. What the file adds to the model, not what it lists.
        running += declared - len(record.get('shared_surfaces') or {})
    return offsets


def _global_surface_rows(prepared_geometry) -> list:
    """One `(token, label, source, tags)` per prepared group.

    The single place the source-local index is turned into a Gmsh tag, so the
    map from tag to name and the map from tag back to boundary cannot disagree
    -- and they must not, because a row is authored by tag and stamped with
    the boundary that tag stands for at that moment.

    `group_surface_indices` is the reader of the store's ordering. Without the
    `source_refs` fallback it holds, the lookup found nothing for every real
    manifest, the runner fell back to `face_<tag>`, and every published patch
    failed the identity join -- so no Gmsh mesh could carry a per-section
    fidelity verdict (Plan 23 §4). MEASURED on the heat sink: 132/132 unrated.
    """
    manifest = _group_manifest(prepared_geometry)
    offsets = surface_tag_offsets(prepared_geometry)
    shared = shared_surface_aliases(prepared_geometry)
    rows = []
    for group in manifest.get('groups') or ():
        if not isinstance(group, dict):
            continue
        source = _source_of(group)
        base = offsets.get(source, 0) if offsets else 0
        aliases = shared.get(source) or {}
        tags = [import_surface_position(aliases, index) + 1 + base
                for index in group_surface_indices(group, read_only=True)]
        rows.append((str(group.get('patch_uuid') or '').strip(),
                     str(group.get('solver_name') or group.get('name')
                         or '').strip(),
                     source, tags))
    return rows


def surface_categories(prepared_geometry) -> dict:
    """Solver patch name -> the prepared boundary category it publishes with.

    DP-867. The publish step types a patch from this category (a group with
    none is a wall); the runner, which reads "every eligible wall" off the
    surface names alone, read an importer name such as ``face0`` as
    unclassified -- so a STEP nobody had named had no eligible wall and grew
    no layer, although every one of its faces publishes as ``wall``.
    """
    if prepared_geometry is None:
        return {}
    categories: dict[str, str] = {}
    for group in _group_manifest(prepared_geometry).get('groups') or ():
        if not isinstance(group, dict):
            continue
        name = str(group.get('solver_name') or group.get('name') or '').strip()
        if name:
            categories[name] = str(group.get('category') or 'wall').strip()
    return categories


#: Plan 49 SR5. The roles whose surface is no wall a layer may grow on.
def role_surface_categories(categories: dict, surface_intent) -> dict:
    """*categories* with each role surface given the category it is.

    Plan 49 SR5. "Every eligible wall" is read off ``surfaceCategories``;
    an internal face, a baffle or a region interface is no wall to grow a
    layer on, and a surface authored as a symmetry plane is a symmetry plane
    whatever its prepared category says.
    """
    result = dict(categories or {})
    for surface in (surface_intent or {}).get('surfaces') or ():
        if not isinstance(surface, dict) \
                or surface.get('state', 'valid') != 'valid':
            continue
        name = str(surface.get('name') or '')
        if not name:
            continue
        # Plan 49 SR7 (DP-5789). One rule with the snappy layers page.
        from foammesh.core.geometry.boundary_roles import role_category
        category = role_category(result.get(name, ''), surface.get('role'),
                                 surface.get('meshPatchType'))
        if category:
            result[name] = category
    return result


def surface_names(prepared_geometry) -> dict:
    """Imported surface index (as a string tag) -> solver patch name."""
    if prepared_geometry is None:
        return {}
    names: dict[str, str] = {}
    # DP-58. This map is keyed by the *global* Gmsh surface tag, and the
    # body-index fallback in `group_surface_indices` counts within one file:
    # two single-solid STLs both yield index 0, so both claim tag 1 and one
    # names the other's surface. That is the collapse `entity_id` above
    # already records for a two-STEP case, and the fallback would recreate it
    # for tessellated imports -- MEASURED, 12 prepared manifests across the
    # six farfield models.
    #
    # DP-470. `_global_surface_rows` applies the per-source offset when the
    # source table can carry it, so those two STLs now claim 1 and 2 and
    # neither is dropped. The guard below stays for the manifests where it
    # cannot -- a source declaring no surfaces leaves the ones after it
    # unplaceable -- and there a tag two sources claim is still dropped
    # rather than guessed.
    owner: dict[str, str] = {}
    poisoned: set[str] = set()
    for _token, label, source, tags in _global_surface_rows(prepared_geometry):
        if not label:
            continue
        for tag in tags:
            key = str(tag)
            if key in poisoned:
                continue
            if key in owner and owner[key] != source:
                poisoned.add(key)
                names.pop(key, None)
                continue
            if key in names:
                # DP-546. Both listings of a shared face land on one tag; the
                # surface publishes under the first, as the runner names it.
                continue
            owner[key] = source
            names[key] = label
    return names


def build_job(intent: JobIntent, *, geometry, outputs: dict,
              prepared_geometry=None, run_id: str = '',
              profile=None, surface_output=None,
              region_names: dict | None = None, solid_regions=(),
              zone_regions=(), interface_pairs=(), execution: dict | None = None,
              seed=PREPARED_SEED) -> dict:
    """Assemble the immutable job the runner consumes.

    DP-6540. ``seed`` is the job's ``seedPoint`` as the callers read it off
    the live Region page (:func:`current_seed_point`); ``None`` writes no
    seed (the runner then infers the roles from nesting). Left out, the
    prepared revision's recorded seed is written, as before.

    Paths are written in the runtime's own namespace when a WSL profile is
    given, so the runner never has to translate anything itself.

    WP-01 F-35. ``geometry`` is a *list* of every staged source in prepared
    manifest order. The runner has always accepted a list and imported each
    entry, but the job only ever carried ``sources[0]``, so a case assembled
    from more than one imported file meshed the first file and silently
    dropped the rest. A single path is still accepted here and written as a
    one-entry list, because the job schema now has exactly one shape.
    """
    def translate(path):
        return (profile.translate_host_path(path) if profile is not None
                else str(Path(path)))

    sources = ([geometry] if isinstance(geometry, (str, Path))
               else list(geometry))
    if not sources:
        raise ExecutionError('a Gmsh job needs at least one geometry source')

    job = {
        'schema_version': JOB_SCHEMA_VERSION,
        'engine_id': 'gmsh',
        'units': 'm',
        'run_id': run_id,
        'job_digest': intent.digest,
        'geometry': [translate(item) for item in sources],
        'intent': intent.to_dict(),
        # C31-04. The source-aware identity, and the source table the runner
        # needs to build it: which staged file is which prepared source, in
        # the order `geometry` above lists them. The four version-1 maps below
        # stay for a runner that predates this and for a single-source case,
        # where a source-local index and a global one are the same number.
        'entitySchemaVersion': ENTITY_SCHEMA_VERSION,
        'sources': source_identity_records(prepared_geometry),
        'scopeEntities': scope_entity_map(prepared_geometry),
        'entityNames': entity_name_map(prepared_geometry, region_names),
        'bodyLabels': body_label_map(prepared_geometry),
        'surfaceVolumes': surface_volume_map(prepared_geometry),
        'scopeSurfaces': scope_surface_map(prepared_geometry),
        'scopeVolumes': scope_volume_map(prepared_geometry),
        'surfaceNames': surface_names(prepared_geometry),
        # DP-867. The category each patch publishes with, so "every eligible
        # wall" is judged in the runner by what the patch *is*, not by what
        # an importer name like `face0` fails to say.
        'surfaceCategories': role_surface_categories(
            surface_categories(prepared_geometry),
            getattr(intent, 'surface_intent', None)),
        'volumeNames': volume_names(prepared_geometry, region_names),
        # DP-423. What to call a volume the maps above do not name, per
        # source, so an artifact that closed into eight volumes publishes
        # eight zones of its own name rather than seven Gmsh tag numbers.
        'volumeFallback': volume_fallback_names(prepared_geometry,
                                                region_names),
        # WP-06a's shell topology, wired: the seed decides which shell is the
        # domain and a declared role overrides what nesting would infer.
        # Absent means "infer", which is what every job carried until now.
        'seedPoint': (seed_point(prepared_geometry)
                      if seed is PREPARED_SEED
                      else (list(seed) if seed is not None else None)),
        'shellRoles': shell_roles(prepared_geometry, solid_regions,
                                  zone_regions),
        # DP-6739. The regions that are solid, by published name: under
        # every eligible wall, a wall only a solid bounds grows no layer.
        'solidVolumes': solid_volume_names(prepared_geometry, solid_regions,
                                           region_names),
        # DP-548. Every enabled interface pair the user authored, so the
        # result can say what became of each one.
        'interfacePairs': [dict(pair) for pair in interface_pairs or ()],
        'output': {key: translate(value) for key, value in outputs.items()},
        # DP-133. Where to leave the surface pass of a 3D run. Separate from
        # `output` because it is not an export: nothing asked for it, it is
        # not offered as a format, and the round-trip identity check that
        # guards an export does not apply to a mesh that is deliberately
        # half-built. A runner that meshes a section writes nothing here --
        # for a 2D case the surface pass *is* the mesh.
        'surfaceOutput': translate(surface_output) if surface_output else '',
        # DP-678. The CPU cap this run was given and the threads it used.
        # The runner reads threads from `intent.parallel`; this is the record
        # of where that number came from, so a case says what it was capped at.
        'execution': dict(execution or {}),
    }
    zones = zone_shells(prepared_geometry, zone_regions)
    if zones:
        # DP-8034. Only where there is one: any other job reads as before.
        job['zoneShells'] = zones
    return job


def _size_preset(db):
    """Plan 40 UXA1: the Mesh size choice, or None when it cannot be read."""
    try:
        return db.getValue('mesh/sizePreset')
    except Exception:                                       # noqa: BLE001
        return None


def _with_automatic_field(intent, db, case_path, profile):
    from dataclasses import replace

    from foammesh.core.sizing import background, service

    if not background.is_on(db):
        return intent
    found = service.field_status(db, case_path)
    try:
        block = background.block(
            case_path, True, found['state'],
            profile.translate_host_path if profile is not None else None,
            found.get('geometry') or '', flat=bool(found.get('reason')))
    except background.AutomaticFieldRefusal as error:
        raise ExecutionError(str(error)) from None
    if found.get('reason'):                                     # DP-8939
        return replace(intent, warnings=(*intent.warnings, found['reason']))
    return replace(intent, automatic_field=block)


def _not_without_the_field(intent):
    """DP-9609. Gmsh cannot run the row of the automatic size field, and the
    run said the mesh is made without it, also while the field FoamMesh
    computed is the background of that mesh."""
    from dataclasses import replace

    from .field_catalogue import with_the_field_of_foammesh as kept

    if not intent.automatic_field:
        return intent
    fields = intent.native_fields
    return replace(intent, warnings=kept(intent.warnings),
                   native_fields=replace(fields,
                                         warnings=kept(fields.warnings)))


def _domain_sizes(db, case_path) -> dict:
    """DP-7715. What the growth of cells to an outer domain needs to know,
    and how much the bodies hold when it is asked for (DP-8875)."""
    from foammesh.core.sizing import service

    from . import layer_room, section_body
    try:
        return {'layer_sides': lambda layers: layer_room.sides(
                    case_path, layers),
                'section_body': lambda: section_body.of_case(case_path),
                'bodies': lambda: (None if has_built_model(case_path)
                                   else service.bodies_hold(case_path)),
                'proposed_size': service.target_is_proposed(db, case_path),
                'field_gradation': service.growing_gradation(db)}
    except Exception:                                       # noqa: BLE001
        logger.warning('who set the target size could not be read; it is '
                       'kept as it is', exc_info=True)
        return {}


def derive_page_intent(db, bbox, case_path, *, prepared_geometry=None,
                       profile=None, run_id: str = '',
                       only=None, without=()) -> JobIntent:
    """The intent every Gmsh execution path starts from (Plan 48 GM3).

    ``write_job`` (the batch run) and the resident session's page controls
    both call this, so a control on a page has one meaning whichever way the
    mesh is made. Nothing here depends on which path is asking.

    *only* names the sections to read, the others being as if untouched: what
    a look at the model needs when another section is refused (DP-8351).
    *without* names sections the asking path never reads.
    """
    from foammesh.core.engine.gmsh import execution_policy
    from foammesh.core.engine.registry import configured_target_solver

    native = _native_section(db)
    if only is not None:
        native = {key: value for key, value in native.items() if key in only}
    native = {key: value for key, value in native.items()
              if key not in without}
    bbox = bbox_with_build(case_path, bbox)
    intent = derive_from_native(
        native, bbox=bbox,
        target_solver=configured_target_solver(db),
        size_preset=_size_preset(db),
        # Plan 33 W-G1. Per-surface size rows name a prepared boundary; which
        # Gmsh tag that is belongs to the revision being written, not to the
        # saved row.
        prepared_geometry=prepared_geometry,
        # DP-6469. The thread count comes from Mesh setup's execution policy,
        # as the Sizing page says it does. Without it the stored default of 1
        # reached Gmsh on every run the window, the local API or the session
        # started, while the page said "Mesh setup (4 threads)".
        resource_policy=execution_policy(db),
        metadata={'engine_id': 'gmsh', 'run_id': run_id},
        **_domain_sizes(db, case_path))
    # DP-7836. A row picked before a surface was embedded in its solid; the
    # derivation above does not know the project, which says so.
    from .picked_bodies import moved_by_a_sheet
    moved = moved_by_a_sheet(native, prepared_geometry, db)
    if moved:
        raise PlanDerivationError(moved)
    # Plan 49 SR5 (DP-5783). The surface roles and relations of the patches
    # this revision prepared, in the intent so the digest covers them.
    from .surface_roles import lowered_surface_intent, window_surface_names
    block = lowered_surface_intent(db, prepared_geometry)
    if block:
        intent = replace(intent, surface_intent=block)
    # DP-6472. A layer set on the name the window shows (the tree's
    # `left_surface`) reaches the surface the run imports (`left`); the job
    # carries the imported names only.
    if intent.layers.patches or intent.layers.stacks:
        renamed = intent.layers.named_as_imported(
            window_surface_names(db, prepared_geometry))
        if renamed != intent.layers:
            intent = replace(intent, layers=renamed)
    # Plan 41 GN25f. The automatic size field as the background field: a
    # field that is switched on and cannot be used refuses here, with the
    # reason, rather than meshing without it.
    if only is not None:
        return intent
    return _not_without_the_field(
        _with_automatic_field(intent, db, case_path, profile))


def _outer_domain_on(db) -> bool:
    from foammesh.core.mesh import snappy_farfield

    return snappy_farfield.active(db) is not None


#: DP-8364. The presets that make a slab or a wedge one cell thick.
_ONE_CELL_THICK = ('case_2d', 'axisymmetric_wedge')


def built_farfield_refusal(enabled, case_path) -> str:
    """DP-8364. Why there can be no outer domain round what Build solid
    made, or ``''``: said before the mesh is started."""
    if not enabled or case_path is None:
        return ''
    steps = geometry_build_steps(case_path)
    kinds = {step['kind'] for step in steps}
    if 'farfield' in kinds:
        return ('This model has an outer domain already: the Farfield step of '
                'Build solid made one. Turn off Outer domain on Geometry, '
                'or remove that step.')
    if kinds & set(_ONE_CELL_THICK):
        return ('An outer domain goes round a solid body, and Build solid '
                'made a model one cell thick, for a 2D or an axisymmetric '
                'case. Turn off Outer domain on Geometry, or remove that '
                'step.')
    if any(step['params'].get('kernel') == 'geo' for step in steps
           if step['kind'] != 'parameter'):
        return ('An outer domain is cut round the model by OpenCASCADE, and '
                'Build solid made this model with the built-in kernel. '
                'Build it with OpenCASCADE, or turn off Outer domain on '
                'Geometry.')
    return ''


def built_layers_refusal(enabled, patch_mode, patches, geometry,
                         case_path) -> str:
    """DP-8477. Layers on every wall of a surface mesh and of a solid the
    built-in kernel made beside it, or ``''``: said before the mesh starts.

    The runner judges walls chosen by name, and a build that deletes.
    """
    from .layer_targets import MODE_SELECTED, normalise_mode

    if (not enabled or case_path is None
            or not sources_are_tessellated(geometry)
            or normalise_mode(patch_mode) == MODE_SELECTED
            or (not normalise_mode(patch_mode) and patches)):
        return ''

    def solid(step):
        values = step['params']
        return values.get('kernel') == 'geo' and (
            step['kind'] in ('volume', 'volume_from_surfaces')
            or (step['kind'] in ('extrude', 'twist') and any(
                int(entity[0]) == 2
                for entity in values.get('entities') or ())))

    steps = geometry_build_steps(case_path)
    if any(step['kind'] == 'delete' for step in steps) or not any(
            solid(step) for step in steps):
        return ''
    return ('Gmsh cannot grow boundary layers both on an imported surface '
            'mesh (STL, OBJ, PLY) and on a solid made with the built-in '
            'kernel. Make the solid with the OpenCASCADE kernel, choose the '
            'walls of one of the two, or turn boundary layers off.')


def gate_target(intent) -> str:
    """The target a Gmsh job's outputs are judged for (Plan 49 SR7)."""
    export = getattr(intent, 'export', None)
    if getattr(export, 'writes_su2', False):
        return 'su2'
    if getattr(export, 'publishes_poly_mesh', False):
        return 'openfoam'
    return 'native'


def surface_intent_gate(db, intent, prepared_geometry, geometry,
                        case_path=None) -> None:
    """Raise :class:`ExecutionError` when the surface intent blocks a run."""
    from foammesh.core.engine import surface_capabilities
    from .surface_roles import _prepared_mapping
    try:
        surface_capabilities.gate(
            db, case_path, 'gmsh', gate_target(intent), stage='run',
            prepared=_prepared_mapping(prepared_geometry),
            geometry=[str(item) for item in geometry or ()],
            dimensionality=getattr(getattr(intent, 'dimensionality', None),
                                   'mode', None))
    except surface_capabilities.SurfaceIntentRefused as refusal:
        raise ExecutionError(str(refusal),
                             details=refusal.details()) from refusal


def check_job(db, intent, prepared_geometry, geometry,
              case_path=None) -> None:
    """Refuse, before anything is written or imported, a job the runner
    would refuse (Plan 48 RR). ``write_job`` and ``session_job`` call it."""
    from foammesh.core.engine.registry import configured_target_solver

    # Plan 49 SR7. The surface intent first, judged by the one capability
    # table the surface dialog and the export read (plan D7: an unresolved
    # surface or relation, an unmeasured or failed periodic pair, a role or
    # type this target cannot carry). The checks below stay as the route's
    # own second line.
    # DP-6084: the case path lets the gate read the geometry store, which
    # says which typed solid each body a region interface names is.
    surface_intent_gate(db, intent, prepared_geometry, geometry, case_path)

    # DP-7086. A section job given a solid is refused by the runner's import,
    # after WSL has started; the prepared revision counted the volumes.
    refusal = _imported_solid_refusal(
        prepared_geometry,
        getattr(getattr(intent, 'dimensionality', None), 'mode', None),
        case_path)
    if refusal:
        raise ExecutionError(refusal)

    # DP-7217. Gmsh itself aborts raising a layer's prisms above order 2.
    refusal = high_order_prism_refusal(
        getattr(getattr(intent, 'export', None), 'element_order', 1),
        bool(getattr(getattr(intent, 'layers', None), 'enabled', False)),
        getattr(getattr(intent, 'dimensionality', None), 'mode', None))
    if refusal:
        raise ExecutionError(refusal)

    # DP-7730. Gmsh's elastic smoother never ends on a volume above order 2.
    refusal = elastic_order_refusal(
        getattr(getattr(intent, 'export', None), 'element_order', 1),
        getattr(getattr(intent, 'quality', None), 'high_order_optimize', 0),
        getattr(getattr(intent, 'dimensionality', None), 'mode', None))
    if refusal:
        raise ExecutionError(refusal)

    # DP-52/DP-53. The runner refuses this, and it refuses it after WSL has
    # booted and the geometry has been imported -- MEASURED at 71 s on
    # `annulus_shell`, and graded against the geometry rather than against
    # the request. Everything that grading needs is already on the prepared
    # revision, so the same refusal is made for free, here, before anything
    # is written.
    #
    # DP-123. Including the case the R118 wording of this comment claimed
    # and the code did not do: asking for the whole boundary of an assembly
    # is a selection that spans volumes, and naming every patch is asking
    # for the whole boundary. MEASURED on `two_solid_block`, whose two
    # ticked patches passed the old "is a patch named" test and were then
    # refused 76 s into the run by the runner, which grades which volume
    # each named patch bounds. Anything this cannot place is still left to
    # the runner rather than guessed at.
    refusal = layer_selection_refusal(
        prepared_geometry, intent.layers.enabled, intent.layers.patches,
        intent.layers.patch_mode, typed_solid_regions(db))
    if refusal:
        raise ExecutionError(refusal)
    refusal = generated_farfield_refusal(
        getattr(getattr(intent, 'farfield', None), 'enabled', False),
        getattr(getattr(intent, 'farfield', None), 'shape', 'box'), geometry)
    if refusal:
        raise ExecutionError(refusal)
    refusal = built_farfield_refusal(
        getattr(getattr(intent, 'farfield', None), 'enabled', False),
        case_path)
    if refusal:
        raise ExecutionError(refusal)
    refusal = built_layers_refusal(
        intent.layers.enabled, intent.layers.patch_mode,
        intent.layers.patches, geometry, case_path)
    if refusal:
        raise ExecutionError(refusal)
    # Plan 42 SG22 Q2. A pair was authored before the engine was chosen with
    # an intent; if Gmsh cannot honour it, the run is refused here with the
    # reason rather than meshed as the other coupling.
    from foammesh.core.engine.interface_intent import intent_refusal

    pairs = job_interface_pairs(db, intent)
    refusal = intent_refusal('gmsh', configured_target_solver(db), pairs)
    if not refusal:
        # Plan 49 SR5 (DP-5805). Every periodic relation, measured again where
        # its verdict is stale; one that is not valid is refused by name.
        from .surface_roles import (
            affine_periodic_refusal, periodic_relation_rows)
        _lowered, refused = periodic_relation_rows(db, prepared_geometry)
        refusal = '; '.join(refused)
        if not refusal:
            export = getattr(intent, 'export', None)
            refusal = affine_periodic_refusal(
                _gmsh_section(db),
                publishes_poly_mesh=bool(getattr(
                    export, 'publishes_poly_mesh', False)),
                writes_su2=bool(getattr(export, 'writes_su2', False)))
    if not refusal:
        # Plan 49 SR5. A role the Gmsh route cannot build for this target.
        from .surface_roles import surface_intent_refusal
        refusal = surface_intent_refusal(
            getattr(intent, 'surface_intent', None) or {},
            target_solver=configured_target_solver(db),
            geometry=[str(item) for item in geometry],
            dimensionality_mode=getattr(
                getattr(intent, 'dimensionality', None), 'mode', 'three_d'))
    if not refusal and any(str(pair.get('coupling')) == 'non_conformal'
                           for pair in pairs):
        # The two bodies of a pair are kept apart by not fusing the copies of
        # their shared CAD face. A surface mesh has no such copies to keep
        # apart (its coincident triangles are one merged triangulation), so
        # the intent cannot be honoured and is refused rather than dropped.
        tessellated = [Path(str(item)).name for item in geometry
                       if Path(str(item)).suffix.lower()
                       in ('.stl', '.obj', '.ply')]
        if tessellated:
            from foammesh.core.engine.surface_capabilities import KEPT_APART
            refusal = (
                'a non-conformal interface pair is met on the Gmsh route by '
                'meshing its two solids apart, and ' + ', '.join(tessellated)
                + ' ' + ('is a surface mesh' if len(tessellated) == 1
                         else 'are surface meshes') + ', which has no solids '
                'to keep apart. ' + KEPT_APART)
        else:
            refusal = ' '.join(pairs_that_do_not_touch(
                prepared_geometry, pairs, (getattr(
                    intent, 'surface_intent', None) or {}).get('surfaces')))
    if refusal:
        raise ExecutionError(refusal)


def pairs_that_do_not_touch(prepared_geometry, pairs, surfaces=()) -> list:
    """Why the non-conformal pairs whose walls do not lie on each other are
    refused; *surfaces* have the names of the walls.

    DP-8253. FoamMesh up to 1.1.18 paired a cube's top with a side wall of the
    box standing on it; the run then ended well with the two bodies apart and
    nothing coupled. A pair that cannot be measured is left to the run.
    """
    from foammesh.core.geometry.interface_contact import (
        face_triangles, prepared_in_full)
    from foammesh.core.geometry.touching_walls import lie_on_each_other

    prepared, refused = None, []
    known = {str(row.get('scope')): str(row.get('name') or '')
             for row in surfaces or ()}
    for pair in pairs or ():
        if (str(pair.get('coupling')) != 'non_conformal'
                or str(pair.get('transform') or 'coincident')
                != 'coincident'):
            continue
        sides = [str(pair.get(f'{side}Scope') or '')
                 for side in ('master', 'slave')]
        if not all(sides) or sides[0] == sides[1]:
            continue
        try:
            prepared = prepared or prepared_in_full(prepared_geometry) or {}
            walls = [face_triangles(prepared, side)[0] for side in sides]
            if any(wall is None for wall in walls) \
                    or lie_on_each_other(*walls):
                continue
        except (OSError, ValueError, TypeError) as error:
            logger.info('interface pair not measured: %s', error)
            continue
        names = [known.get(side) or 'a wall' for side in sides]
        refused.append(
            f'{names[0]} and {names[1]} are paired as a non-conformal '
            'interface, but they do not lie on each other, so nothing would '
            'be coupled there. Choose the wall that touches '
            f'{names[0]} as its partner on the Geometry page, or make both '
            'external boundaries.')
    return refused


def _hexahedra_are_swept(steps, intent) -> bool:
    """True when the hexahedra come from a sweep with layers or a structured
    row rather than from subdividing tetrahedra (DP-6146)."""
    for step in steps or ():
        params = step.get('params') or {}
        if params.get('layers') or params.get('layer_counts'):
            return True
    return any(getattr(op, 'enabled', True)
               and op.kind in ('transfiniteVolume', 'transfiniteAutomatic')
               for op in getattr(intent.structure, 'ops', ()))


BUILDER_SEED_MARK = 'foammesh/builder_seed.json'
_SEED_PATH = (Path(__file__).resolve().parents[3] / 'resources' / 'gmsh'
              / 'builder_seed.step')


def seed_builder_only_case(case_path) -> None:
    """Import the built-in seed solid into a case that has only a build.

    DP-6151. The seed is a throw-away box: the runner removes everything the
    import made before the build is replayed (``job['builder_seed']``), so
    the model is what the person built and nothing else.

    DP-8044. Its entry is marked: it is no geometry of the case, and it goes
    when one is imported (``GeometryArtifactStore._save``). It has the bounds
    of what was built."""
    from foammesh.core.geometry.store import GeometryArtifactStore, STAND_IN

    case_path = Path(case_path)
    seed = _SEED_PATH
    store = GeometryArtifactStore(case_path)
    store.standing_in = True
    entry = dict(store.import_file(seed), **{STAND_IN: True},
                 name='Build solid')
    entry['bbox'] = built_bounds(case_path) or entry['bbox']
    store.write_back([entry])
    mark = case_path / BUILDER_SEED_MARK
    mark.parent.mkdir(parents=True, exist_ok=True)
    mark.write_text('{"seed": "builder_seed.step"}', encoding='utf-8')


def stand_for_build(case_path, engine_id: str = 'gmsh') -> bool:
    """Give a model made only with Build solid the solid that stands for it.

    DP-8044. Preparation, and every step after it, reads a geometry of the
    case; the run gave such a model one (DP-6151) and the steps before the run
    did not, so a person could not get past the first. It goes again when the
    build is undone or the case is meshed by snappyHexMesh, which would mesh
    it. True when either was done.
    """
    from foammesh.core.geometry.store import GeometryArtifactStore, STAND_IN

    store = GeometryArtifactStore(case_path)
    entries = store.entries()
    if any(not entry.get(STAND_IN) for entry in entries):
        return False
    wanted = engine_id == 'gmsh' and has_built_model(case_path)
    if wanted == bool(entries):
        return False
    if wanted:
        seed_builder_only_case(case_path)
    else:
        store.write_back([])
    return True


def has_built_model(case_path) -> bool:
    """DP-8105. Whether Build solid has made anything: a named value alone
    (the ``parameter`` step) is no model."""
    return any(step['kind'] != 'parameter'
               for step in geometry_build_steps(case_path))


def is_only_a_build(case_path) -> bool:
    """DP-8105. Whether the model of the case is what Build solid made and
    nothing else: no geometry was imported beside it."""
    from foammesh.core.geometry.store import GeometryArtifactStore, STAND_IN

    return has_built_model(case_path) and all(
        entry.get(STAND_IN)
        for entry in GeometryArtifactStore(case_path).entries())


def built_bounds(case_path) -> list | None:
    """The bounds of the model after its last Build solid step (VTK order),
    or ``None`` where the step did not keep them."""
    from .session import read_op_log

    steps = [entry for entry in read_op_log(case_path)
             if entry.get('op') == 'session.build']
    bounds = steps[-1].get('bounds') if steps else None
    return list(bounds) if bounds and len(bounds) == 6 else None


def bounds_with_build(case_path, imported=None) -> list | None:
    """DP-8367. The bounds (VTK order) of all that is meshed: what Build solid
    made and, beside it, the imported geometry, whose own are *imported*.
    ``None`` with nothing built, or where the step did not keep them.

    The bounds a step keeps are those of the model it was made on. Before the
    geometry is prepared that model does not hold the import, and the outer
    domain was drawn round the built body alone. A step made on the import
    speaks for both: it may have cut or moved it.
    """
    built = built_bounds(case_path)
    if (built is None or imported is None or is_only_a_build(case_path)
            or _built_on_the_import(case_path)):
        return built
    pairs = list(zip(built, imported))
    return [min(pair) if at % 2 == 0 else max(pair)
            for at, pair in enumerate(pairs)]


def bbox_with_build(case_path, bbox):
    """*bbox* of the imported geometry, with what Build solid made beside it.

    DP-8364: the outer domain goes round the model as built. DP-8595: so does
    every size that is worked out from the size of the model."""
    from foammesh.core.geometry.bbox import BBox

    if case_path is None or not has_built_model(case_path):
        return bbox
    built = bounds_with_build(
        case_path, None if bbox is None else bbox.to_tuple())
    return BBox.from_bounds(built) if built else bbox


def build_stands_alone(case_path) -> bool:
    """DP-8595. Whether what Build solid made can be made without the import:
    no step was given a body, a face or an edge while one was in the model.

    A solid added beside the import is the same without it; a cut of the
    import is not there before the geometry is prepared."""
    from .geometry_build import OPERATIONS
    from .session import read_op_log

    held = False
    for entry in read_op_log(case_path):
        op, args = entry.get('op'), entry.get('args') or []
        if entry.get('again') == 'seed' or op in (
                'clear', 'session.clear_model', 'session.restart_model'):
            held = False
        elif op == 'session.stage_import':
            held = bool(len(args) > 1 and args[1])
        elif op == 'session.import':
            held = True
        elif op == 'session.build' and held and entry.get('again') is None:
            kind, given = str(args[0]), entry.get('kwargs') or {}
            made = next((op for op in OPERATIONS if op.id == kind), None)
            if made is None or kind == 'farfield' or any(
                    given.get(field.name) for field in made.fields
                    if field.kind == 'entities'):
                return False
    return has_built_model(case_path)


def _built_on_the_import(case_path) -> bool:
    """Whether the model of the last Build solid step held the geometry as it
    is prepared now."""
    from .session import read_op_log
    from .session_generate import geometry_paths_from_prepared

    def named(paths):
        return tuple(tuple(str(path).replace('\\', '/').split('/')[-3:])
                     for path in paths)

    held, on = (), ()
    for entry in read_op_log(case_path):
        op, args = entry.get('op'), entry.get('args') or []
        if op in ('clear', 'session.clear_model', 'session.restart_model'):
            held = ()
        elif op == 'session.stage_import' and len(args) > 1:
            held = tuple(args[1] or ())
        elif op == 'session.import' and args:
            held = (*held, args[0])
        elif op == 'session.build':
            on = held
    return bool(on) and named(on) == named(
        geometry_paths_from_prepared(case_path))


def stands_for_build(prepared) -> Path | None:
    """The case whose Build solid model *prepared* only stands for, or
    ``None`` for a geometry of its own."""
    reference = getattr(prepared, 'reference', None) or prepared
    root = getattr(reference, 'root', None)
    if not root or len(Path(root).parents) < 4:
        return None
    case_path = Path(root).parents[3]
    return case_path if only_the_seed(
        case_path, prepared_geometry_paths(reference, case_path)) else None


def only_the_seed(case_path, geometry) -> bool:
    """True when the one source the run imports is the built-in seed, so a
    case that later imports real geometry is never cleared (DP-6151)."""
    if not (Path(case_path) / BUILDER_SEED_MARK).exists() or not geometry:
        return False
    seed = _SEED_PATH
    try:
        import hashlib
        # A large file of the person's own is told by its size, not read.
        if any(Path(p).stat().st_size != seed.stat().st_size
               for p in geometry):
            return False
        want = hashlib.sha256(seed.read_bytes()).hexdigest()
        return all(hashlib.sha256(Path(p).read_bytes()).hexdigest() == want
                   for p in geometry)
    except (OSError, ValueError):
        return False


def write_job(db, bbox, case_path, *, prepared_geometry=None, profile=None,
              run_id: str = '', formats=('msh',)) -> dict:
    """Derive and persist one run's job. Returns the created run manifest."""
    case_path = Path(case_path)
    geometry = prepared_geometry_paths(prepared_geometry, case_path)
    if not geometry:
        raise ExecutionError(
            'Finish Preparation first: Gmsh meshes the prepared CAD.')

    # Plan 48 GM3. The one derivation: the step-by-step session reads its page
    # controls from the same function, so the two paths start from one intent.
    intent = derive_page_intent(
        db, bbox, case_path, prepared_geometry=prepared_geometry,
        profile=profile, run_id=run_id)
    # Plan 48 RR (DP-4009). The refusals below are shared with the resident
    # session's job (``session_job``): one set of checks for both paths.
    check_job(db, intent, prepared_geometry, geometry, case_path)
    # DP-8932. Here and not in `check_job`: the window still shows the model,
    # so that the step can be undone, and refuses to mesh it.
    refusal = section_refusal(
        prepared_geometry,
        getattr(getattr(intent, 'dimensionality', None), 'mode', None),
        case_path) or built_face_refusal(
            case_path, getattr(getattr(intent, 'dimensionality', None),
                               'mode', None))
    if refusal:
        raise ExecutionError(refusal)
    if intent.export.mesh_format == 'su2' and 'su2' not in formats:
        # A second-order mesh only survives in Gmsh's own SU2 file, so the run
        # has to be given somewhere to write it.
        formats = (*formats, 'su2')
    # Plan 31 FC-A, row `export-formats-unexposed`. A companion format is an
    # addition and never a replacement: the MSH is what the polyMesh
    # publisher, the element census and the geometry-fidelity check all read,
    # so a run asked for a MED alone would finish having written nothing this
    # application can open. What may be asked for is checked against what was
    # measured to round-trip, rather than passed to a writer whose output
    # nothing here could re-identify.
    companion_export_formats(formats)
    if 'msh' not in formats:
        formats = ('msh', *formats)
    run_id = run_id or f'gmsh-{uuid.uuid4().hex[:16]}'
    builder = RunBuilder(case_path)
    layout = RunLayout(builder.root(run_id))
    zones = cell_zone_region_names(db, prepared_geometry)
    job = build_job(
        intent, geometry=geometry, outputs=layout.outputs(formats),
        prepared_geometry=prepared_geometry, run_id=run_id, profile=profile,
        surface_output=layout.surface,
        # DP-419. What the user called each body, where the tree knows.
        region_names={
            **region_display_names(db, prepared_geometry), **zones},
        solid_regions=typed_solid_regions(db),
        zone_regions=tuple(zones),
        interface_pairs=job_interface_pairs(db, intent),
        execution=_execution_record(db, intent.parallel.threads),
        # DP-6540. The region point as it is now, not as it was prepared.
        seed=current_seed_point(db, prepared_geometry,
                                farfield=intent.farfield.enabled))
    # Plan 48 GM5 (DP-4165). What the window's Geometry builder made, so a
    # batch run rebuilds it on the runner's `geometry` stage.
    steps = geometry_build_steps(case_path)
    warnings = list(intent.warnings)
    if _hexahedra_are_swept(steps, intent):
        # DP-6146. The caution is about hexahedra made by subdividing
        # tetrahedra; a sweep with layers or a transfinite volume makes them
        # directly, so on those meshes the sentence was untrue.
        warnings = [w for w in warnings if w != HEXAHEDRAL_ON_CURVES]
    if steps:
        job['geometry_build'] = steps
        job['referenceOutput'] = (                           # DP-8559
            profile.translate_host_path(layout.reference)
            if profile is not None else str(layout.reference))
        if only_the_seed(case_path, geometry):
            job['builder_seed'] = True
        with_build_roles(job, case_path)
        note = build_replaced_layer_note(case_path, intent)
        if note:
            warnings.append(note)
    else:
        with_groups_note(job, case_path)
    try:
        script = runner_path()
    except Exception:
        script = None
    manifest = builder.create(run_id, job=job, profile=profile,
                              runner_path=script)
    return {
        'run_id': run_id,
        'job': job,
        'manifest': manifest.document,
        'job_path': str(layout.job),
        'run_path': str(layout.root),
        'warnings': warnings,
    }


#: The intent sections the shared stage functions read (Plan 48 RR). A change
#: to one of them changes what a stage did to the model, and a stage cannot be
#: taken back, so the session starts the model again (as for an entity control).
STAGE_INTENT_KEYS = ('healing', 'farfield', 'layers', 'periodic',
                     'curveControls', 'volumeControls', 'structuring',
                     'dimensionality', 'sizeFields', 'geometry')
#: The job keys that name what a stage acts on, rather than say how.
STAGE_JOB_KEYS = ('entitySchemaVersion', 'sources', 'scopeEntities',
                  'entityNames', 'surfaceVolumes', 'scopeSurfaces',
                  'scopeVolumes',
                  'surfaceNames', 'surfaceCategories', 'volumeNames',
                  'volumeFallback', 'seedPoint', 'shellRoles', 'zoneShells',
                  'interfacePairs', 'solidVolumes', 'domain_after_build')


def stage_inputs(job: dict) -> dict:
    """What of *job* the shared stages read, for comparing two jobs.

    The recombination stage reads ``algorithms.recombine`` and the code; the
    point-size stage ``sizing.fromPoints``. Everything else in the intent is
    set on the model by the session at any time and needs no new import.
    """
    intent = job.get('intent') or {}
    algorithms = intent.get('algorithms') or {}
    sizing = intent.get('sizing') or {}
    picked = {key: intent.get(key) for key in STAGE_INTENT_KEYS}
    layers = picked['layers']
    if isinstance(layers, dict):
        from .layer_targets import MODE_ALL_WALLS, normalise_mode
        if normalise_mode(layers.get('patchMode')) == MODE_ALL_WALLS:
            # DP-8510. The list is only a record there: the page fills it in
            # after an import, which was then read a second time for it.
            picked['layers'] = {**layers, 'patches': []}
    picked['algorithms'] = {
        'recombine': algorithms.get('recombine'),
        'recombinationCode': algorithms.get('recombinationCode')}
    picked['sizing'] = {'fromPoints': sizing.get('fromPoints')}
    return {'intent': picked,
            'job': {key: job.get(key) for key in STAGE_JOB_KEYS}}


def session_job(db, bbox, case_path, *, prepared_geometry=None,
                profile=None, intent=None) -> dict:
    """The job the resident session's stages read (Plan 48 RR, DP-4009).

    The very job ``write_job`` would write for a batch run of the same
    project -- the same intent, scope maps, names and pairs, built by the
    same ``build_job`` after the same refusals -- but not persisted: no run
    directory, no manifest, no output paths. The stage functions of
    ``resources/gmsh/stages`` read it in the session exactly as they read it
    in the runner, which is what makes a stage mean one thing on both paths.
    """
    case_path = Path(case_path)
    geometry = prepared_geometry_paths(prepared_geometry, case_path)
    if not geometry and is_only_a_build(case_path):
        # DP-8164: the model is what was built, prepared or not
        geometry = (_SEED_PATH,)
    if not geometry:
        raise ExecutionError(
            'Finish Preparation first: Gmsh meshes the prepared CAD.')
    if intent is None:
        intent = derive_page_intent(
            db, bbox, case_path, prepared_geometry=prepared_geometry,
            profile=profile)
    check_job(db, intent, prepared_geometry, geometry, case_path)
    zones = cell_zone_region_names(db, prepared_geometry)
    job = build_job(
        intent, geometry=geometry, outputs={},
        prepared_geometry=prepared_geometry, profile=profile,
        region_names={
            **region_display_names(db, prepared_geometry), **zones},
        solid_regions=typed_solid_regions(db),
        zone_regions=tuple(zones),
        interface_pairs=job_interface_pairs(db, intent),
        execution=_execution_record(db, intent.parallel.threads),
        # DP-6540. The region point as it is now, not as it was prepared.
        seed=current_seed_point(db, prepared_geometry,
                                farfield=intent.farfield.enabled))
    return with_build_roles(job, case_path)


def with_build_roles(job: dict, case_path) -> dict:
    """DP-5717. *job* with the categories of the patches a geometry-build
    preset declared (front/back ``empty``) in ``surfaceCategories``, so
    "every eligible wall" of a built model never grows a layer on them, and
    the built surfaces' names in ``builtSurfaceNames`` (DP-5725)."""
    from . import geometry_build

    declared = geometry_build.role_categories(
        geometry_build.load_roles(case_path))
    if declared:
        job['surfaceCategories'] = {
            **dict(job.get('surfaceCategories') or {}), **declared}
    # DP-5725: the built surfaces as the window names them, so a rename in
    # the physical-group table reaches the run (it names a built model from
    # the build's own groups otherwise)
    built = geometry_build.built_surface_names(case_path)
    if built and geometry_build_steps(case_path):
        job['builtSurfaceNames'] = built
        # DP-7986: which surface each name was given to; the run names no
        # surface by its number alone
        job['builtSurfaces'] = geometry_build.built_surface_rows(case_path)
        # DP-8143: what the Layers page takes each surface for
        job['builtCategories'] = geometry_build.model_surfaces(
            case_path, job.get('surfaceCategories'))[1]
    farfield = (job.get('intent') or {}).get('farfield') or {}
    if farfield.get('enabled') and has_built_model(case_path):
        # DP-8364: the outer domain goes round the model as built
        job['domain_after_build'] = True
    if geometry_build_steps(case_path):
        # DP-8064: and the regions a person named in that table
        volumes = geometry_build.own_volume_rows(case_path)
        if volumes:
            job['builtVolumes'] = volumes
    return with_groups_note(job, case_path)


def with_groups_note(job: dict, case_path) -> dict:
    """DP-8064. *job* with what the run warns of: the groups a person made
    that its mesh cannot carry, and why."""
    from . import geometry_build

    note = geometry_build.own_groups_note(case_path)
    if note:
        job['groupsNote'] = note
    return job


def build_replaced_layer_note(case_path, intent) -> str:
    """DP-5716. The note for ticked layer walls the geometry build took
    away, or ``''``. The run drops them (``stages.build_follow``); it never
    grows them on a new surface that took the old tag. DP-8143: under every
    eligible wall none is dropped, the walls are the ones of the model."""
    from . import geometry_build
    from .layer_targets import MODE_ALL_WALLS, normalise_mode

    layers = getattr(intent, 'layers', None)
    if layers is None or not getattr(layers, 'enabled', False) \
            or normalise_mode(getattr(layers, 'patch_mode', '')) \
            == MODE_ALL_WALLS:
        return ''
    return geometry_build.replaced_layer_note(
        list(getattr(layers, 'patches', ()) or ()),
        geometry_build.load_replaced(case_path))


def geometry_build_steps(case_path) -> list:
    """The Geometry-module operations of the project, as the job carries them.

    ``[{'kind': <session.build kind>, 'params': {...}}, ...]`` read from the
    session op log (the ``session.build`` entries, kernel inside ``params``
    when it is not OpenCASCADE). Empty without a log or without builds.
    The copies a re-import made again (marked ``again``, DP-5738) are not
    steps of their own.
    """
    from .session import read_op_log

    steps = []
    for entry in read_op_log(case_path):
        if entry.get('op') != 'session.build' or 'again' in entry:
            continue
        args = entry.get('args') or []
        if not args:
            continue
        steps.append({'kind': str(args[0]),
                      'params': dict(entry.get('kwargs') or {})})
    return steps


def _execution_record(db, threads: int) -> dict:
    """DP-678. The execution cap read off ``db`` and the threads the job got."""
    from foammesh.core.engine.gmsh import execution_policy
    from foammesh.core.execution.resources import execution_record

    return execution_record(execution_policy(db), effective=threads,
                            unit='threads')


def prepared_manifest(prepared_geometry) -> dict:
    """The prepared-geometry manifest, however the caller carries it.

    A ``PreparedGeometryRef`` holds only ``manifest_path``; the GUI is handed
    the manifest itself as plain JSON. Both have to reach the same reader, or
    the job that the facade writes and the job the pages describe disagree.
    """
    if prepared_geometry is None:
        return {}
    if isinstance(prepared_geometry, dict):
        manifest = prepared_geometry.get('manifest')
        if isinstance(manifest, dict) and manifest:
            return manifest
        return prepared_geometry if 'sources' in prepared_geometry else {}
    manifest = getattr(prepared_geometry, 'manifest', None)
    if isinstance(manifest, dict) and manifest:
        return manifest
    path = getattr(prepared_geometry, 'manifest_path', None)
    if path is None:
        return {}
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def prepared_source_names(prepared_geometry) -> tuple[str, ...]:
    """The staged file name of every prepared source, in manifest order."""
    manifest = prepared_manifest(prepared_geometry)
    return tuple(
        str(record['prepared_name'])
        for record in (manifest.get('sources') or ())
        if isinstance(record, dict) and record.get('prepared_name'))


def measured_faces(manifest) -> dict:
    """Patch name -> what the CAD import measured about that face.

    DP-92, and DP-123 which moved it here. Three answers, keyed by the name
    the user sees: `planar`, the `adjacent` patches it shares an edge with,
    and `interface`, the name the mesher will know this face by where the
    file carries an interface as two coincident faces. Empty for a revision
    written before the import measured them, and for the STL route.
    """
    groups = [group for group in (manifest or {}).get('groups') or ()
              if isinstance(group, dict)]
    names, orders = {}, {}
    for group in groups:
        uuid = str(group.get('patch_uuid') or '').strip()
        name = str(group.get('solver_name') or group.get('name') or '').strip()
        if uuid and name:
            names[uuid] = name
            orders[uuid] = group.get('face_order')

    def keeper(uuid, twin):
        """Healing merges a coincident pair and keeps the earlier face."""
        here, there = orders.get(uuid), orders.get(twin)
        if here is None or there is None:
            return uuid
        return uuid if int(here) <= int(there) else twin

    measured = {}
    for group in groups:
        uuid = str(group.get('patch_uuid') or '').strip()
        name = names.get(uuid)
        if not name or group.get('planar') is None:
            continue
        twin = str(group.get('interface_patch_uuid') or '').strip()
        measured[name] = {
            'planar': bool(group.get('planar')),
            'adjacent': [names[str(other)] for other in
                         group.get('adjacent_patch_uuids') or ()
                         if str(other) in names],
            'interface': (names.get(keeper(uuid, twin), name)
                          if twin in names or twin == uuid else ''),
        }
    return measured


def canonical_patch_names(manifest) -> dict:
    """Patch name -> the name the mesher will know it by."""
    return {name: (fact['interface'] or name)
            for name, fact in measured_faces(manifest).items()}


def prepared_regions(manifest) -> list:
    """``(volume label, [patch names])`` for each prepared region.

    DP-88. The runner grades a layer selection by the volume its bases bound
    and refuses one that spans two, and the membership it grades against is
    already on the prepared revision: every region lists the patch uuids of
    its own boundary. MEASURED on `annulus_shell.step`: region `Part 1 solid
    1` owns annulus_shell_wall1/2/3 and `Part 1 solid 2` owns wall4/5/6/7.

    DP-123. The wrapped-STL route lists no boundary uuids at all -- MEASURED
    on `two_solid_block`, where both regions carry `boundary_patch_uuids:
    []` -- so a region with none falls back to the `geometry_id` its patches
    were imported under. That link is only unambiguous while one geometry
    yields one region, so a geometry_id claimed by two regions is left
    ungraded rather than guessed at.
    """
    manifest = manifest or {}
    names, by_geometry = {}, {}
    for group in manifest.get('groups') or ():
        if not isinstance(group, dict):
            continue
        uuid = str(group.get('patch_uuid') or '').strip()
        name = str(group.get('solver_name') or group.get('name') or '').strip()
        if uuid and name:
            names[uuid] = name
        geometry_id = str(group.get('geometry_id') or '').strip()
        if geometry_id and name:
            by_geometry.setdefault(geometry_id, []).append(name)
    canonical = canonical_patch_names(manifest)
    canonical = {name: canonical.get(name, name) for name in names.values()}
    claims: dict = {}
    for region in manifest.get('regions') or ():
        if isinstance(region, dict):
            claims.setdefault(
                str(region.get('geometry_id') or '').strip(), []).append(region)
    regions = []
    for region in manifest.get('regions') or ():
        if not isinstance(region, dict):
            continue
        label = str(region.get('display_name')
                    or region.get('solver_name') or '').strip()
        # DP-92. The merged-away half of an interface is listed here by its
        # own uuid, so without this the volume it bounds looks as though it
        # does not bound the face the mesher actually has.
        members, held = [], set()
        for uuid in region.get('boundary_patch_uuids') or ():
            name = canonical.get(names.get(str(uuid)))
            if name and name not in held:
                held.add(name)
                members.append(name)
        geometry_id = str(region.get('geometry_id') or '').strip()
        if not members and geometry_id and len(claims.get(geometry_id, ())) == 1:
            for name in by_geometry.get(geometry_id, ()):
                name = canonical.get(name, name)
                if name and name not in held:
                    held.add(name)
                    members.append(name)
        if label and members:
            regions.append((label, members))
    return regions


def regions_by_patch(regions) -> dict:
    """Patch name -> the set of volumes that patch bounds."""
    owners: dict = {}
    for label, members in regions:
        for name in members:
            owners.setdefault(name, set()).add(label)
    return owners


def grade_layer_selection(selected, owners) -> tuple:
    """Which volume a selection bounds, by the rule the runner applies.

    DP-88. `volume_the_layer_grows_into` intersects the volumes each base
    bounds: one volume left means a core can be carved, more than one means
    every base is a shared interface and nothing says which side the layer is
    for, none means the selection spans volumes.
    """
    known = [name for name in selected if name in owners]
    if not known:
        return 'ungraded', []
    common = set(owners[known[0]])
    for name in known[1:]:
        common &= owners[name]
    if len(common) == 1:
        return 'single', sorted(common)
    if common:
        return 'shared', sorted(common)
    return 'spanning', []


#: The two states :func:`grade_layer_selection` returns for a selection the
#: runner will not grow layers on.
#: Plan 50 IP28 (DP-6437): a spanning selection is grown volume by volume.
REFUSED_LAYER_GRADES = ('shared',)


def shells_by_source(topology) -> dict:
    """Source name -> ``(domain shells, void shells)`` the import classified.

    DP-123. `preparation.topology` names every closed shell the prepared
    revision found and suffixes `#N` when one source file contributed more
    than one of them. That suffix is the only record anywhere on the revision
    that a patch covers more than one shell: the group manifest lists one
    patch and one region per *file*, so on `two_solid_block` it reads as one
    patch on one volume while the file itself holds a box inside a box.
    """
    counts: dict = {}
    for key, index in (('domains', 0), ('voids', 1)):
        for shell in topology.get(key) or ():
            base = str(shell).split('#')[0].strip()
            if not base:
                continue
            tally = counts.setdefault(base, [0, 0])
            tally[index] += 1
    return {name: (tally[0], tally[1]) for name, tally in counts.items()}


def sources_that_span_volumes(prepared_geometry) -> frozenset:
    """The prepared patch names whose faces cannot all bound one volume.

    A void is a hole in whichever domain encloses it, so a source that
    contributed a domain shell *and* anything else names faces of that domain
    and of the domain it sits inside. MEASURED on `two_solid_block`, whose
    single `two_solid_block.stl` yields `two_solid_block#1` -- a void in the
    farfield -- and `two_solid_block#2`, a domain of its own: the runner reads
    surfaces 3-18 as one patch, intersects the volumes they bound to nothing
    and refuses. The group manifest cannot say this, and the patch/volume
    grading below cannot either: one patch has one entry in `owners`, and one
    entry can never intersect to nothing.

    A source of nothing but voids may still be several holes in one domain,
    which the topology does not record either way, so it is left to the
    runner rather than refused on a guess.
    """
    topology = (prepared_manifest(prepared_geometry).get('preparation')
                or {}).get('topology') or {}
    return frozenset(
        name for name, (domains, voids) in shells_by_source(topology).items()
        if domains and domains + voids > 1)


def patches_by_source(prepared_geometry) -> dict:
    """Source display name -> the prepared patch names imported from it.

    DP-365. :func:`sources_that_span_volumes` names *sources*; a layer
    selection names *patches*, and the pre-flight compared the two with a set
    intersection. Where a source yields exactly one surface group the two
    strings coincide -- `two_solid_block` is both the file and its only patch
    -- so DP-123's own fixture matched and the check read as working. A source
    that yields several groups gets them suffixed, `two_cubes_one_file_wall1`
    and `_wall2`, and no patch name has equalled a source name since.

    The link that does hold is the one the prepared revision writes down: each
    group carries the ``geometry_id`` it was imported under, and each entry in
    ``sources`` carries that id and the file's display name.
    """
    manifest = prepared_manifest(prepared_geometry)
    named_by_geometry = {}
    for source in manifest.get('sources') or ():
        if not isinstance(source, dict):
            continue
        geometry_id = str(source.get('geometry_id') or '').strip()
        name = str(source.get('display_name') or '').strip()
        if geometry_id and name:
            named_by_geometry[geometry_id] = name
    held: dict = {}
    for group in (_group_manifest(prepared_geometry) or {}).get('groups') or ():
        if not isinstance(group, dict):
            continue
        name = str(group.get('solver_name') or group.get('name') or '').strip()
        source = named_by_geometry.get(
            str(group.get('geometry_id') or '').strip())
        if name and source:
            held.setdefault(source, set()).add(name)
    return held


def selection_covers_a_spanning_source(prepared_geometry, named) -> bool:
    """Whether *named* holds every patch of a source that spans volumes.

    DP-365. The topology records how many shells a file contributed but not
    which of the file's patches sits on which shell, so a selection naming
    *some* of them cannot be graded here and is left to the runner -- guessing
    would refuse a mesh that works. A selection naming *all* of them needs no
    guess: the patches between them cover every triangle the file contributed,
    those triangles lie on more than one shell, and a layer grown on them is
    therefore grown on more than one volume.
    """
    spanning = sources_that_span_volumes(prepared_geometry)
    if not spanning:
        return False
    for source, patches in patches_by_source(prepared_geometry).items():
        if source in spanning and patches and patches <= named:
            return True
    return False


def solid_labels(manifest, solid_regions=()) -> set:
    """The volumes that are solid, imported or typed (*solid_regions*), by
    the name :func:`prepared_regions` gives them."""
    typed = {str(token) for token in solid_regions or ()}
    return {str(row.get('display_name') or row.get('solver_name')
                or '').strip()
            for row in (manifest or {}).get('regions') or ()
            if isinstance(row, dict)
            and (str(row.get('region_uuid')) in typed or str(
                row.get('region_type') or '').strip().lower() == 'solid')}


def flow_labels(manifest) -> set:
    """DP-8310. The volumes that alone have an inlet or an outlet."""
    from .layer_targets import boundary_category, is_flow_category

    owners = regions_by_patch(prepared_regions(manifest))
    found = set()
    for group in (manifest or {}).get('groups') or ():
        if not isinstance(group, dict):
            continue
        name = str(group.get('solver_name') or group.get('name') or '').strip()
        own = owners.get(name, set())
        if len(own) == 1 and is_flow_category(
                boundary_category(name, group.get('category') or '')):
            found |= own
    return found


def side_of_shared_patches(manifest, volumes, solid_regions=()) -> str:
    """Which of *volumes* the layer of the patches they share grows into, or
    ``''``: the runner's rule (``side_of_a_shared_wall``, DP-8310)."""
    from .layer_targets import side_of_a_shared_wall

    return side_of_a_shared_wall(
        volumes, solid_labels(manifest, solid_regions), (),
        flow_labels(manifest)) or ''


def _region_faces(manifest) -> list:
    """``(volume, {patch: group})`` with the names the mesher knows; two
    faces that are one interface keep what each has in its own volume."""
    groups = {str(group.get('patch_uuid') or '').strip(): group
              for group in (manifest or {}).get('groups') or ()
              if isinstance(group, dict)}
    known = canonical_patch_names(manifest)
    found = []
    for region in (manifest or {}).get('regions') or ():
        if not isinstance(region, dict):
            continue
        faces = {}
        for uuid in region.get('boundary_patch_uuids') or ():
            group = groups.get(str(uuid).strip())
            name = str((group or {}).get('solver_name')
                       or (group or {}).get('name') or '').strip()
            if name:
                faces[known.get(name, name)] = group
        found.append((str(region.get('display_name')
                          or region.get('solver_name') or '').strip(), faces))
    return found


def volumes_giving_way(manifest, selected, solid_regions=(),
                       every=False) -> dict:
    """``{volume: (the other volume, patch)}``: the volumes that go without
    layers for a curved wall they share with another layered one.

    The runner's rule (``volumes_yielding_a_curved_interface``, DP-6685) on
    what the import measured, so the page names them before the run (DP-8318).
    Empty where nothing was measured (the STL route).
    """
    from .layer_targets import side_of_a_shared_wall

    regions = _region_faces(manifest)
    faces_of = dict(regions)
    owners = regions_by_patch(regions)
    chosen = [name for name in dict.fromkeys(
        name for _label, faces in regions for name in faces)
        if name in set(selected)]
    solid = solid_labels(manifest, solid_regions)
    flow = flow_labels(manifest) if every else set()
    grown = {next(iter(owners[name])) for name in chosen
             if len(owners[name]) == 1}
    gone: dict = {}
    for name in chosen:
        pair = sorted(owners[name] & grown - set(gone))
        group = faces_of[pair[0]][name] if pair else {}
        if len(pair) != 2 or len(owners[name]) != 2 \
                or group.get('planar') is not False:
            continue
        side = side_of_a_shared_wall(pair, solid, (), flow)
        if side is None:
            try:
                share = {label: float(group['area']) / sum(
                    float(face['area'])
                    for face in faces_of[label].values()) for label in pair}
            except (KeyError, TypeError, ValueError, ZeroDivisionError):
                continue
            side = max(pair, key=lambda label: share[label])
        gone[next(label for label in pair if label != side)] = (side, name)
    return gone


def layers_ending_on_a_curve(manifest, selected, volumes=None) -> list:
    """``[([walls], [curved patches])]`` for each of *volumes* where a
    ticked wall meets a curved patch that grows no layer.

    The runner's rule (``walls_beside_curved_bare_patches``, DP-6439): the
    walls of that boundary are meshed without a layer. A curved patch behind
    a flat one is not in the way (DP-8318). A face beside a ticked wall that
    a body without layers shares grows one too (``keep_shared_surfaces``).
    """
    chosen, known, found = set(selected), canonical_patch_names(manifest), []
    names = {str(group.get('patch_uuid') or '').strip(): known.get(name, name)
             for group in (manifest or {}).get('groups') or ()
             if isinstance(group, dict)
             for name in [str(group.get('solver_name')
                              or group.get('name') or '').strip()]}
    regions = _region_faces(manifest)
    for label, faces in regions:
        if volumes is not None and label not in volumes:
            continue
        shared = {name for other, held in regions
                  if volumes is not None and other not in volumes
                  for name in held} & set(faces)
        beside = {name: {names.get(str(other)) for other
                         in group.get('adjacent_patch_uuids') or ()} & set(faces)
                  for name, group in faces.items()}
        layered = chosen | {name for name in shared if beside[name] & chosen}
        curved = {name for name, group in faces.items()
                  if group.get('planar') is False and name not in layered
                  and beside[name] & layered}
        reached, todo = set(), sorted(curved)
        while todo:
            name = todo.pop()
            if name not in reached:
                reached.add(name)
                todo.extend(beside[name])
        if curved:
            found.append((sorted(chosen & reached), sorted(curved)))
    return found


def layer_selection_refusal(prepared_geometry, enabled, patches,
                            patch_mode=None, solid_regions=()) -> str:
    """The sentence the run refuses a layer selection with, or ``''``.

    DP-123. The pre-flight used to read "a patch is named" as "graded", so
    `two_solid_block` passed it with both of its patches ticked and was
    refused 76 s later by the runner, which had graded *which volume each
    named patch bounds*. Everything that grading needs is on the prepared
    revision, so it is done here instead -- once, for the page that shows the
    selection, the button that starts the run, and the job writer.

    Unknown refuses nothing, in both of its forms: a revision that never
    counted its volumes, and one that records no membership for the patches
    named. Guessing either way would refuse a mesh that works.

    Plan 37 F3d. ``patch_mode`` is the choice the selection is read with.
    ``selected`` with nothing named grows on nothing, which the runner
    refuses on any geometry; ``None`` (not known) and an unset mode, which
    the migration reads as every eligible wall when nothing is named, add
    no refusal.

    DP-8310. *solid_regions* are the regions typed solid. Where they or an
    inlet say which side of the shared patches the layer is for, it grows
    there.
    """
    if not enabled:
        return ''
    if _grows_on_nothing(patch_mode, patches):
        return nothing_chosen_layer_refusal()
    volumes, counted_by = prepared_volume_count(prepared_geometry)
    if counted_by != 'unknown' and volumes > 2:
        # DP-6678. Asked before "no patch is named": every eligible wall
        # names its walls itself, and on a model of three volumes or more
        # those can be the walls of a volume with another inside it.
        holed = holed_selection_refusal(prepared_geometry, patches,
                                        patch_mode)
        if holed:
            return holed
    if counted_by == 'unknown' or volumes <= 1 or not patches:
        # Plan 50 IP28 (DP-6437). An assembly with every eligible wall, a
        # selection spanning volumes, or one covering a source with several
        # shells is grown volume by volume by the runner: a wall two layered
        # volumes share is left bare and named there, not refused here.
        return ''
    owners = regions_by_patch(prepared_regions(_group_manifest(prepared_geometry)))
    state, common = grade_layer_selection(patches, owners)
    if state in REFUSED_LAYER_GRADES:
        if side_of_shared_patches(_group_manifest(prepared_geometry), common,
                                  solid_regions):
            return ''
        return assembly_layer_refusal(len(common))
    # Plan 50 IP28 (DP-6437). Grown in both volumes of a two-volume model
    # that records a void: the void is a hole in one of the two, and the
    # runner refuses a holed volume when several are layered. With more
    # volumes the void may sit in one that grows nothing, so it is left to
    # the runner rather than refused on a guess.
    named = set(patches)
    spans = (state == 'spanning'
             or bool(named & sources_that_span_volumes(prepared_geometry))
             or selection_covers_a_spanning_source(prepared_geometry, named))
    if spans and volumes == 2 and _recorded_voids(prepared_geometry):
        return holed_volume_layer_refusal(volumes)
    # DP-6678. The same rule on three volumes or more, where it is certain:
    # every volume grows a layer on a wall it bounds alone, no ticked patch
    # is shared (so none gives its layer up, DP-6685), and a void is a hole
    # in one of them.
    if (state == 'spanning' and volumes > 2
            and _recorded_voids(prepared_geometry)
            and all(len(owners.get(name, ())) == 1 for name in named)
            and len({label for name in named
                     for label in owners.get(name, ())}) == volumes):
        return holed_volume_layer_refusal(volumes)
    return ''


def _interface_partners(manifest) -> dict:
    """Patch uuid -> the uuid of the patch on the other side of its interface.

    DP-6678. Read off what the prepared groups record: the coincident twin
    the CAD import measured (``interface_patch_uuid``) and the region
    interface a surface was authored as (its valid relations). A periodic
    pair is no interface: its two sides do not lie on one another.
    """
    partners: dict = {}
    for group in (manifest or {}).get('groups') or ():
        if not isinstance(group, dict):
            continue
        uuid = str(group.get('patch_uuid') or '').strip()
        if not uuid:
            continue
        twin = str(group.get('interface_patch_uuid') or '').strip()
        if twin and twin != uuid:
            partners[uuid] = twin
        intent = group.get('intent')
        for relation in ((intent.get('relations') or ())
                         if isinstance(intent, dict) else ()):
            if not isinstance(relation, dict) \
                    or str(relation.get('state') or 'valid') != 'valid' \
                    or 'interface' not in str(relation.get('kind') or '').lower():
                continue
            other = str(relation.get('partner_patch_uuid') or '').strip()
            if other and other != uuid:
                partners[uuid] = other
    return partners


def _regions_by_uuid(manifest) -> dict:
    """Patch uuid -> the volumes it bounds, an interface's other side included.

    ``None`` where a region does not list its own boundary (the wrapped-STL
    route, DP-123): nothing is then known patch by patch.
    """
    owners: dict = {}
    for region in (manifest or {}).get('regions') or ():
        if not isinstance(region, dict):
            continue
        label = str(region.get('display_name')
                    or region.get('solver_name') or '').strip()
        listed = [str(patch).strip() for patch
                  in region.get('boundary_patch_uuids') or () if str(patch).strip()]
        if not label or not listed:
            return None
        for patch in listed:
            owners.setdefault(patch, set()).add(label)
    partners = _interface_partners(manifest)
    for patch, other in partners.items():
        if patch in owners and other in owners:
            both = owners[patch] | owners[other]
            owners[patch], owners[other] = set(both), set(both)
    return owners


def holed_volumes(prepared_geometry) -> dict:
    """``{volume: [the volumes that sit inside it]}``, where the regions say.

    DP-6678. MEASURED on the FoamCAD model ``rotor_cht`` (a tank with a
    rotating body inside it and a solid block beside it): the CAD route
    records no voids, so nothing said the tank's boundary is two shells, and
    the default layers (the walls of the tank and of the block) were refused
    by the run 14 minutes into the walk. What the prepared regions do record
    is enough: a volume whose every boundary patch is one side of an
    interface with one other volume lies inside that volume, and the volume
    around it is bounded by its own shell and by the inner one.

    Two volumes that each read as inside the other (one patch name covering
    both shells, DP-123) are not told apart here and neither is returned.
    """
    manifest = _group_manifest(prepared_geometry) or {}
    owners = _regions_by_uuid(manifest)
    if not owners:
        return {}
    partners = _interface_partners(manifest)
    boundary: dict = {}
    for region in manifest.get('regions') or ():
        if isinstance(region, dict):
            label = str(region.get('display_name')
                        or region.get('solver_name') or '').strip()
            boundary[label] = [str(patch).strip() for patch
                               in region.get('boundary_patch_uuids') or ()
                               if str(patch).strip()]
    inside: dict = {}
    for label, listed in boundary.items():
        around = set()
        for patch in listed:
            others = owners.get(patch, set()) - {label}
            if patch not in partners or len(others) != 1:
                around = set()
                break
            around |= others
        if len(around) == 1:
            inside[label] = next(iter(around))
    holed: dict = {}
    for label, holder in inside.items():
        if inside.get(holder) == label:
            continue
        holed.setdefault(holder, []).append(label)
    return {holder: sorted(held) for holder, held in holed.items()}


def layer_wall_names(prepared_geometry, patches, patch_mode=None) -> tuple:
    """The patches the run grows layers on, read as the runner reads them.

    DP-6678. Under every eligible wall the runner ignores the stored names
    and judges each surface by the category it publishes with -- a region
    interface is no wall (Plan 49 SR5) -- so the same is done here from the
    role each prepared group records. Under ``selected`` the names are the
    answer.
    """
    from .layer_targets import (MODE_ALL_WALLS, eligible_wall_names,
                                normalise_mode, patch_names)

    named = tuple(patch_names(patches))
    mode = normalise_mode(patch_mode) if patch_mode is not None else None
    if mode != MODE_ALL_WALLS and not (mode == '' and not named):
        return named
    from foammesh.core.geometry.boundary_roles import role_category

    canonical = canonical_patch_names(_group_manifest(prepared_geometry))
    pairs = []
    for group in (_group_manifest(prepared_geometry) or {}).get('groups') or ():
        if not isinstance(group, dict):
            continue
        name = str(group.get('solver_name') or group.get('name') or '').strip()
        if not name or canonical.get(name, name) != name:
            continue
        intent = group.get('intent') if isinstance(group.get('intent'), dict) \
            else {}
        valid = str(intent.get('state') or 'valid') == 'valid'
        pairs.append((name, role_category(
            str(group.get('category') or 'wall').strip(),
            intent.get('role') if valid else '',
            intent.get('mesh_patch_type') if valid else '')))
    return tuple(eligible_wall_names(pairs))


def layered_volumes(prepared_geometry, patches, patch_mode=None):
    """The volumes a selection grows layers in, or ``None`` where unknown.

    DP-6678. The runner's rule (``layer_cores``): a volume is carved when a
    chosen surface bounds it alone. Unknown -- and unknown refuses nothing --
    where the regions do not list their boundaries, and where a chosen
    curved patch lies between two such volumes, because one of them then
    gives its layer up (DP-6685) and which one is measured by the run.
    """
    manifest = _group_manifest(prepared_geometry) or {}
    owners = _regions_by_uuid(manifest)
    if not owners:
        return None
    by_name: dict = {}
    flat: dict = {}
    for group in manifest.get('groups') or ():
        if not isinstance(group, dict):
            continue
        name = str(group.get('solver_name') or group.get('name') or '').strip()
        uuid = str(group.get('patch_uuid') or '').strip()
        if name and uuid in owners:
            by_name.setdefault(name, set()).update(owners[uuid])
            flat[name] = flat.get(name, True) and group.get('planar') is True
    chosen = [name for name in layer_wall_names(
        prepared_geometry, patches, patch_mode) if name in by_name]
    carved = {next(iter(by_name[name])) for name in chosen
              if len(by_name[name]) == 1}
    for name in chosen:
        if len(by_name[name] & carved) > 1 and not flat.get(name):
            return None
    return carved


def holed_selection_refusal(prepared_geometry, patches, patch_mode=None) -> str:
    """The runner's refusal of layers in several volumes, one with a hole.

    DP-6678. Said before the run on a model of any number of volumes, with
    the volume named, where the prepared regions say which volume holds
    another; ``''`` where they do not or the selection is not refused.
    """
    holed = holed_volumes(prepared_geometry)
    if not holed:
        return ''
    carved = layered_volumes(prepared_geometry, patches, patch_mode)
    if not carved or len(carved) < 2:
        return ''
    named = sorted(label for label in carved if label in holed)
    if not named:
        return ''
    return holed_volume_layer_refusal(len(carved), named[0])


def default_layer_walls_beside_a_holed_volume(prepared_geometry) -> list:
    """The walls the default grows on where every eligible wall is refused.

    DP-6678. Every eligible wall of ``rotor_cht`` is the walls of the tank
    and of the solid block, and the tank has the rotating body inside it,
    so the run refuses them together. A solid needs no boundary layer: the
    default is the walls of the fluid volumes, and where the regions do not
    say which is fluid, or those are refused as well, the walls of the
    volume with the hole alone. ``[]`` where this rule has nothing to say
    (no volume is known to hold another, or no such set is accepted).
    """
    from .layer_targets import MODE_ALL_WALLS, MODE_SELECTED

    holed = holed_volumes(prepared_geometry)
    if not holed:
        return []
    manifest = _group_manifest(prepared_geometry) or {}
    owners = _regions_by_uuid(manifest) or {}
    by_name: dict = {}
    for group in manifest.get('groups') or ():
        if isinstance(group, dict):
            name = str(group.get('solver_name') or group.get('name')
                       or '').strip()
            uuid = str(group.get('patch_uuid') or '').strip()
            if name and uuid in owners:
                by_name.setdefault(name, set()).update(owners[uuid])
    walls = [name for name in layer_wall_names(
        prepared_geometry, (), MODE_ALL_WALLS)
        if len(by_name.get(name, ())) == 1]
    kinds = {}
    for region in manifest.get('regions') or ():
        if isinstance(region, dict):
            label = str(region.get('display_name')
                        or region.get('solver_name') or '').strip()
            kinds[label] = str(region.get('region_type') or '').strip().lower()
    candidates = []
    if 'fluid' in kinds.values() and 'solid' in kinds.values():
        candidates.append([name for name in walls
                           if kinds.get(next(iter(by_name[name]))) == 'fluid'])
    for holder in sorted(holed):
        candidates.append([name for name in walls
                           if by_name[name] == {holder}])
    for names in candidates:
        if names and not layer_selection_refusal(
                prepared_geometry, True, tuple(names), MODE_SELECTED):
            return names
    return []


def _recorded_voids(prepared_geometry) -> bool:
    topology = (prepared_manifest(prepared_geometry).get('preparation')
                or {}).get('topology') or {}
    return any(str(shell).strip() for shell in topology.get('voids') or ())


def _grows_on_nothing(patch_mode, patches) -> bool:
    """The ticks are the answer and nothing is ticked (Plan 37 F3d)."""
    from .layer_targets import MODE_SELECTED, normalise_mode

    if patch_mode is None:
        return False
    named = [str(name).strip() for name in (patches or ())]
    return (normalise_mode(patch_mode) == MODE_SELECTED
            and not any(named))


def prepared_geometry_paths(prepared_geometry, case_path: Path) -> tuple[Path, ...]:
    """Every staged source Gmsh will import, in prepared manifest order.

    WP-01 F-35. The prepared revision stages one file per imported geometry
    under ``<revision>/sources``; the job used to carry only the first of
    them, so an assembly imported as several files meshed as one. The single
    ``geometry_path`` on the reference (which is ``sources[0]``) stays as the
    fallback for a caller that has no manifest to read, such as a test double.
    """
    if prepared_geometry is None:
        return ()
    root = getattr(prepared_geometry, 'root', None)
    names = prepared_source_names(prepared_geometry)
    if root and names:
        staged = [Path(root) / 'sources' / name for name in names]
        if all(path.is_file() for path in staged):
            return tuple(staged)
    single = _prepared_geometry_path(prepared_geometry, case_path)
    return (single,) if single is not None else ()


def _prepared_geometry_path(prepared_geometry, case_path: Path):
    """The staged CAD file Gmsh will import."""
    if prepared_geometry is None:
        return None
    for attribute in ('cad_path', 'geometry_path', 'path'):
        value = getattr(prepared_geometry, attribute, None)
        if value:
            candidate = Path(value)
            if not candidate.is_absolute():
                candidate = case_path / candidate
            if candidate.is_file():
                return candidate
    return None


def stage_run(engine, stage: str, *, db, case_path: Path, executable: str,
              profile=None, run_id: str = '') -> StageRun:
    """Prepare the supervised launch for one engine stage."""
    definition = engine.validate(stage)
    case_path = Path(case_path)
    if stage != 'compute':
        # publish and checkMesh are driven by the facade, not by argv here.
        return StageRun(definition, (), case_path, None, ())
    if profile is None:
        raise ExecutionError(
            'no qualified Gmsh runtime is configured; Gmsh runs inside a WSL '
            'distribution and none was found')
    run_id = run_id or _latest_run_id(case_path)
    if not run_id:
        raise ExecutionError(
            'no Gmsh job has been written for this case; derive a plan first')
    layout = RunLayout(RunBuilder(case_path).root(run_id))
    if not layout.job.is_file():
        raise ExecutionError(f'run {run_id} has no job file')
    command = profile.runner_argv(runner_path(), layout.job, cwd=case_path)
    return StageRun(
        definition, command.argv, case_path, None,
        tuple(layout.outputs(('msh',)).values()))


def _latest_run_id(case_path: Path) -> str:
    root = Path(case_path) / 'foammesh' / 'runs'
    if not root.is_dir():
        return ''
    candidates = sorted(
        (item for item in root.iterdir() if (item / 'job.json').is_file()),
        key=lambda item: item.stat().st_mtime)
    return candidates[-1].name if candidates else ''


# --------------------------------------------------------------------------- #
# Plan 48 GM3. One execution path: the page controls as option rows
# --------------------------------------------------------------------------- #
#
# The batch runner (``runner_v1.py``) applies the page controls of a job as
# Gmsh options in a fixed order, and records each one in its ledger. The
# resident session used to get only the Options panel text, so "Generate step
# by step" meshed with Gmsh's own defaults wherever the page had a value. The
# functions below turn the same intent dict into the same option rows, with
# the same ledger controls, requested values and notes; the session applies
# them with ``option.setNumber`` and reads each back. The runner cannot import
# this module (it runs inside WSL with its resource folder only), so
# ``tests/plan48/gm3`` runs both against a recording Gmsh and compares them.

#: Mirrors of the runner's qualification tables (``runner_v1.py``).
RUNNER_QUALITY_MEASURE = {'sicn': 0, 'sige': 1, 'gamma': 2, 'disto': 3}
RUNNER_TESTED_RECOMBINERS = frozenset({0, 1, 2, 3, 4})
RUNNER_TESTED_SUBDIVISIONS = frozenset({0, 1, 2, 3})
RUNNER_BARYCENTRIC_SUBDIVISION = 3
RUNNER_ALGORITHM_RETRIES = 10

#: Suffixes the runner reads as a surface mesh (no CAD importer involved).
TESSELLATED_SUFFIXES = ('.stl', '.obj', '.ply')


@dataclass(frozen=True)
class PageOption:
    """One step of the page-control pass.

    ``name`` is the Gmsh option set (``None``: a ledger line only, nothing is
    set). ``value`` is what is written, ``requested`` what the ledger says was
    asked for (the value written unless a clamp changed it), ``effective`` the
    ledger's literal answer for a row that sets nothing, and ``readback``
    makes the pass read the option and record it without writing.
    """

    control: str
    name: str | None = None
    value: object = None
    storage: str = 'number'
    requested: object = None
    effective: object = None
    applied: bool = True
    note: str = ''
    readback: bool = False
    warning: str = ''

    def to_dict(self) -> dict:
        return {'control': self.control, 'name': self.name,
                'value': self.value, 'storage': self.storage,
                'requested': self.requested, 'effective': self.effective,
                'applied': self.applied, 'note': self.note,
                'readback': self.readback}


def sources_are_tessellated(paths) -> bool:
    """True when the job's sources are surface meshes, as the runner reads it."""
    names = [str(item).lower() for item in paths or ()]
    return any(name.endswith(TESSELLATED_SUFFIXES) for name in names)


def generated_farfield_refusal(enabled, shape, geometry) -> str:
    """Why a generated farfield cannot be built for these sources, or ``''``.

    DP-6578. The farfield is cut out of the imported solids by the CAD
    kernel, and a surface mesh (STL, OBJ, PLY) has no solid to cut. The
    runner then built no farfield, said so in a warning, and meshed the
    inside of the body as the fluid -- the wrong domain for the external
    flow the farfield was ticked for. ``mesh.engine.select`` already refused
    choosing Gmsh for such a case (SG22b), but not the other orders: Gmsh
    chosen first and the farfield ticked, or the surface imported, after.
    The run refuses it here, before WSL starts, on the same rule and in the
    same words (``farfield_spec.support``, decision D5).
    """
    if not enabled or not sources_are_tessellated(geometry):
        return ''
    from foammesh.core.mesh import farfield_spec

    spec = farfield_spec.FarfieldSpec.from_values(
        {'enabled': True, 'shape': str(shape or 'box')})
    answer = farfield_spec.support(spec, 'gmsh', farfield_spec.TESSELLATED)
    if answer.supported:
        return ''
    reason = answer.reason
    return (f'{reason[:1].upper()}{reason[1:]}. The run is refused rather '
            'than meshing the inside of the body instead of the flow around '
            'it: switch the farfield off on Geometry, or choose '
            'snappyHexMesh, which takes either.')


def importer_option_rows(intent: dict, *, tessellated: bool = False
                         ) -> tuple[PageOption, ...]:
    """The options that configure the importer, applied BEFORE the import.

    The order and the controls are those of ``GmshRun.import_geometry``:
    target unit, tolerance, the OCC switches, the scaling pin, the boolean
    tolerance. A tessellated source skips the ones the CAD importer owns and
    the ledger says so, as the runner does.
    """
    healing = (intent or {}).get('healing') or {}
    rows: list[PageOption] = [PageOption(
        'geometry.unit', 'Geometry.OCCTargetUnit',
        str(((intent or {}).get('geometry') or {}).get('targetUnit') or 'M'),
        storage='string')]
    value = float(healing.get('importTolerance', 1e-6) or 1e-6)
    if not tessellated:
        rows.append(PageOption('gmsh/healing/importTolerance',
                               'Geometry.Tolerance', value))
    else:
        rows.append(PageOption(
            'gmsh/healing/importTolerance', 'Geometry.Tolerance', None,
            requested=value, applied=False, readback=True,
            note='tessellated import: this tolerance configures the OCC '
                 'importer, and there is no CAD here for it to import'))
    skipped = []
    for option, key, default in (
            ('Geometry.OCCSewFaces', 'sewFaces', False),
            ('Geometry.OCCFixDegenerated', 'fixDegenerated', False),
            ('Geometry.OCCMakeSolids', 'makeSolids', False),
            ('Geometry.OCCFixSmallEdges', 'fixSmallEdges', False),
            ('Geometry.OCCFixSmallFaces', 'fixSmallFaces', False),
            ('Geometry.OCCAutoFix', 'autoFix', True),
            ('Geometry.OCCBooleanSimplify', 'unionUnify', True),
            ('Geometry.OCCImportLabels', 'importLabels', True),
            ('Geometry.OCCParallel', 'occParallel', False)):
        requested = healing.get(key, default)
        requested = (option_code(requested) if key == 'importLabels'
                     else bool(requested))
        control = f'gmsh/healing/{key}'
        if not tessellated:
            rows.append(PageOption(control, option, int(requested)))
            continue
        rows.append(PageOption(
            control, None, requested=requested, effective=None,
            applied=False,
            note='tessellated import: this configures the CAD importer, and '
                 'a surface is read without it'))
        if requested != default:
            skipped.append(key)
    if skipped:
        rows.append(PageOption(
            '', None, requested=None, applied=False,
            warning='these import settings were not applied because they '
                    'configure the CAD importer and this import is a surface '
                    f'(STL/OBJ/PLY): {", ".join(skipped)}.'))
    scaling = float(healing.get('importScaling', 1.0) or 1.0)
    if not tessellated:
        rows.append(PageOption('gmsh/healing/importScaling',
                               'Geometry.OCCScaling', 1.0))
    if scaling != 1.0:
        rows.append(PageOption(
            'gmsh/healing/importScaling', None, requested=scaling,
            effective=1.0, applied=False,
            note='pinned at 1: the unit is set at import, and a second '
                 'factor would size this mesh apart from everything else',
            warning=f'the import scaling of {scaling:g} was not applied: the '
                    'geometry is already in metres from its import unit.'))
    elif tessellated:
        rows.append(PageOption(
            'gmsh/healing/importScaling', None, requested=scaling,
            effective=None, applied=False,
            note='tessellated import: read without the CAD importer'))
    rows.append(PageOption(
        'gmsh/healing/booleanTolerance', 'Geometry.ToleranceBoolean',
        float(healing.get('booleanTolerance', 0.0) or 0.0)))
    return tuple(rows)


def option_code(value) -> int:
    """A coded choice as Gmsh takes it: a job holds the number (Plan 48
    DP-2952), a job written before holds ``True`` / ``False`` (1 / 0). The
    runner's ``option_code`` reads it the same way."""
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(bool(value))


def max_retries_of(algorithms: dict) -> int:
    """``Mesh.MaxRetries`` for a job (Plan 48 DP-2952): the page's number, or
    -- a job written before it -- 10 with the fallback on, 0 with it off."""
    retries = (algorithms or {}).get('maxRetries')
    if retries is None:
        fallback = bool((algorithms or {}).get('fallback', True))
        return RUNNER_ALGORITHM_RETRIES if fallback else 0
    return int(retries)


def thread_option_rows(parallel: dict,
                       planar: bool = False) -> tuple[PageOption, ...]:
    """The thread options, in the runner's order (Plan 48 DP-2952).

    ``General.NumThreads`` takes Threads. Each stage takes its own count when
    one is set and Threads when it is automatic (0), the volume stage only
    what its algorithm can use. The curve stage is left at Gmsh's own 0 (=
    Threads) unless a count is set or the run is reproducible (DP-4605).
    """
    parallel = parallel or {}
    rows: list[PageOption] = []
    threads = int(parallel.get('threads', 1) or 1)
    asked_volume = int(parallel.get('volumeThreads') or 0) or threads
    volume_threads = int(parallel.get('effectiveVolumeThreads', asked_volume)
                         or asked_volume)
    rows.append(PageOption('gmsh/parallel/threads', 'General.NumThreads',
                           threads))
    rows.append(PageOption(
        'gmsh/parallel/threads.3d', 'Mesh.MaxNumThreads3D', volume_threads,
        note='' if planar or volume_threads == asked_volume else (
            f'{asked_volume} requested; the chosen volume algorithm is '
            'single-threaded, so the request applies to surface meshing '
            'only')))
    rows.append(PageOption(
        'gmsh/parallel/threads.2d', 'Mesh.MaxNumThreads2D',
        int(parallel.get('surfaceThreads') or 0) or threads))
    if parallel.get('reproducible'):
        # Plan 48 ST (DP-4605): as the runner does, 1D on one thread too.
        rows.append(PageOption('gmsh/parallel/threads.1d',
                               'Mesh.MaxNumThreads1D', 1))
    elif int(parallel.get('curveThreads') or 0):
        rows.append(PageOption('gmsh/parallel/threads.1d',
                               'Mesh.MaxNumThreads1D',
                               int(parallel['curveThreads'])))
    return tuple(rows)


def page_option_rows(intent: dict) -> tuple[PageOption, ...]:
    """The page controls as the runner writes them, in the runner's order.

    Threads, global sizing, algorithms, optimisation, recombination, the
    structuring option and the element order. Nothing here reads the
    geometry; marking each surface for recombination stays with the session
    (``GenerateController.apply_page_controls``).
    """
    intent = intent or {}
    sizing = intent.get('sizing') or {}
    algorithms = intent.get('algorithms') or {}
    quality = intent.get('quality') or {}
    export = intent.get('export') or {}
    parallel = intent.get('parallel') or {}
    rows: list[PageOption] = []

    def number(control, name, value):
        rows.append(PageOption(control, name, value))

    dimension = intent.get('dimensionality') or {}
    for row in thread_option_rows(parallel, bool(dimension.get('planar'))):
        rows.append(row)

    # DP-7715. The target size holds at the bodies (a size field of its own);
    # Gmsh's largest size is that of a cell at the outer domain.
    number('gmsh/globalSizing/targetSize', 'Mesh.MeshSizeMax',
           (intent.get('domainGrowth') or {}).get('far')
           or sizing.get('targetSize'))
    number('gmsh/globalSizing/minimumSize', 'Mesh.MeshSizeMin',
           sizing.get('minimumSize'))
    number('gmsh/globalSizing/sizeFactor', 'Mesh.MeshSizeFactor',
           sizing.get('sizeFactor', 1.0))
    number('gmsh/globalSizing/fromCurvature', 'Mesh.MeshSizeFromCurvature',
           sizing.get('fromCurvature', 12))
    number('gmsh/globalSizing/fromPoints', 'Mesh.MeshSizeFromPoints',
           int(bool(sizing.get('fromPoints', True))))
    number('gmsh/globalSizing/extendFromBoundary',
           'Mesh.MeshSizeExtendFromBoundary',
           option_code(sizing.get('extendFromBoundary', True)))
    number('gmsh/globalSizing/minimumCirclePoints', 'Mesh.MinCircleNodes',
           int(sizing.get('minimumCirclePoints', 7) or 7))
    number('gmsh/globalSizing/minimumCurvePoints', 'Mesh.MinCurveNodes',
           int(sizing.get('minimumCurvePoints', 3) or 3))
    number('gmsh/algorithms/surface', 'Mesh.Algorithm',
           algorithms.get('surfaceCode', 6))
    number('gmsh/algorithms/volume', 'Mesh.Algorithm3D',
           algorithms.get('volumeCode', 1))
    fallback = bool(algorithms.get('fallback', True))
    number('gmsh/algorithms/algorithmFallback',
           'Mesh.AlgorithmSwitchOnFailure', int(fallback))
    number('gmsh/algorithms/maxRetries', 'Mesh.MaxRetries',
           max_retries_of(algorithms))

    subdivision = int(algorithms.get('subdivisionAlgorithm', 0) or 0)
    if subdivision not in RUNNER_TESTED_SUBDIVISIONS:
        rows.append(PageOption(
            'gmsh/algorithms/cellShape', None, requested=subdivision,
            effective=0, applied=False,
            note='Gmsh subdivision algorithms are 0-3',
            warning=f'subdivision algorithm {subdivision} was asked for and '
                    'is not one Gmsh has (0-3), so the run meshed '
                    'tetrahedra. Choose a hexahedral cell shape for '
                    'hexahedra'))
        subdivision = 0
    number('gmsh/algorithms/cellShape', 'Mesh.SubdivisionAlgorithm',
           subdivision)
    if sizing.get('barycentricRefinement'):
        if subdivision:
            rows.append(PageOption(
                'gmsh/globalSizing/barycentricRefinement', None,
                requested=True, effective=False, applied=False,
                note='barycentric refinement and a hexahedral cell shape are '
                     'the same Gmsh setting, so only one of them can hold; '
                     'the mesh was built as hexahedra, because refining '
                     'barycentrically would have produced four tetrahedra '
                     'per cell instead. Refine with a size field to keep '
                     'the hexahedra'))
        else:
            number('gmsh/globalSizing/barycentricRefinement',
                   'Mesh.SubdivisionAlgorithm',
                   RUNNER_BARYCENTRIC_SUBDIVISION)

    optimize = bool(quality.get('optimize', True))
    number('gmsh/optimization/optimize', 'Mesh.Optimize', int(optimize))
    netgen = bool(quality.get('netgen', True))
    if netgen and not optimize:
        rows.append(PageOption(
            'gmsh/optimization/netgen', 'Mesh.OptimizeNetgen', 0.0,
            requested=1, applied=False,
            note='Optimize is off, so the Netgen optimiser was not run'))
    else:
        number('gmsh/optimization/netgen', 'Mesh.OptimizeNetgen', int(netgen))
    number('gmsh/optimization/smoothing', 'Mesh.Smoothing',
           int(quality.get('smoothing', 1) or 0))
    number('gmsh/optimization/optimizeThreshold', 'Mesh.OptimizeThreshold',
           float(quality.get('optimizeThreshold', 0.3)))
    number('gmsh/optimization/qualityType', 'Mesh.QualityType',
           RUNNER_QUALITY_MEASURE.get(quality.get('qualityType', 'sicn'), 0))
    # DP-8298. The runner says why.
    number('gmsh/default/optimizePyramids', 'Mesh.OptimizePyramids', 0)
    random_factor = quality.get('randomFactor')
    if random_factor is None:
        random_factor = algorithms.get('randomFactor')
    if random_factor is not None:
        number('gmsh/default/randomFactor', 'Mesh.RandomFactor',
               float(random_factor))
    else:
        rows.append(PageOption(
            'gmsh/default/randomFactor', 'Mesh.RandomFactor', None,
            readback=True,
            note='Gmsh default (Mesh.RandomFactor), not set by FoamMesh'))

    if algorithms.get('recombine'):
        number('gmsh/algorithms/recombine', 'Mesh.RecombineAll', 1)
        recombiner = int(algorithms.get('recombinationCode', 1) or 0)
        if recombiner not in RUNNER_TESTED_RECOMBINERS:
            rows.append(PageOption(
                'gmsh/algorithms/recombinationAlgorithm', None,
                requested=recombiner, effective=1, applied=False,
                note='qualified values are '
                     + ', '.join(str(item) for item
                                 in sorted(RUNNER_TESTED_RECOMBINERS)),
                warning=f'recombination algorithm {recombiner} was asked '
                        'for and is not one this product has qualified; '
                        'blossom was used instead'))
            recombiner = 1
        number('gmsh/algorithms/recombinationAlgorithm',
               'Mesh.RecombinationAlgorithm', recombiner)
    if (intent.get('structuring') or {}).get('transfiniteTri'):
        number('gmsh/structuring/transfiniteTri', 'Mesh.TransfiniteTri', 1)

    order = int(export.get('elementOrder', 1) or 1)
    high = int(quality.get('highOrderOptimize', 0) or 0)
    if order < 2:
        route = {'openfoam': 'OpenFOAM', 'su2': 'SU2'}.get(
            str(export.get('targetSolver') or '').lower())
        rows.append(PageOption(
            'gmsh/output/elementOrder', None, requested=order, effective=1,
            note='first order; the default' + (
                f' and the only order the {route} export can read'
                if route else '')))
        rows.append(PageOption(
            'gmsh/optimization/highOrderOptimize', None, requested=high,
            effective=0,
            note='not set: the high-order optimiser only acts on an order-2 '
                 'mesh'))
    else:
        number('gmsh/output/elementOrder', 'Mesh.ElementOrder', order)
        number('gmsh/output/secondOrderIncomplete',
               'Mesh.SecondOrderIncomplete',
               int(bool(export.get('secondOrderIncomplete', False))))
        number('gmsh/output/secondOrderLinear', 'Mesh.SecondOrderLinear',
               int(bool(export.get('secondOrderLinear', False))))
        number('gmsh/optimization/highOrderOptimize',
               'Mesh.HighOrderOptimize', high)
    return tuple(rows)


def ledger_matched(requested, effective, matched=None):
    """The runner ledger's comparison rule (``Ledger.record``)."""
    import math

    if matched is not None:
        return bool(matched)
    if (isinstance(requested, (int, float))
            and isinstance(effective, (int, float))):
        return math.isclose(float(requested), float(effective),
                            rel_tol=1e-9, abs_tol=1e-12)
    if requested is not None and effective is not None:
        return str(requested) == str(effective)
    return None


def ledger_entry(control, requested, effective, *, applied=True, note='',
                 matched=None) -> dict:
    """One ledger line in the shape the runner writes."""
    return {'control': control, 'requested': requested,
            'effective': effective, 'applied': bool(applied),
            'matched': ledger_matched(requested, effective, matched),
            'note': note}


def ledger_difference(session_entries, run_entries, *,
                      controls=None) -> list[dict]:
    """Where the session's ledger and a batch run's disagree.

    Compared by control, over the controls both have (or over *controls*):
    the requested value, the effective value and whether it applied. An empty
    list is a session that did what the batch run did.
    """
    def by_control(entries):
        table = {}
        for entry in entries or ():
            table.setdefault(entry.get('control'), []).append(entry)
        return table

    left, right = by_control(session_entries), by_control(run_entries)
    wanted = (list(controls) if controls is not None
              else sorted(set(left) & set(right), key=str))
    differences = []
    for control in wanted:
        one, other = left.get(control), right.get(control)
        if one is None or other is None:
            differences.append({'control': control, 'session': one,
                                'run': other,
                                'why': 'only one path recorded it'})
            continue
        keys = ('requested', 'effective', 'applied')
        if ([[e.get(k) for k in keys] for e in one]
                != [[e.get(k) for k in keys] for e in other]):
            differences.append({'control': control, 'session': one,
                                'run': other, 'why': 'values differ'})
    return differences
