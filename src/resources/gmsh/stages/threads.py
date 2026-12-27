"""What Gmsh's threads need in a mesh pass (DP-7728, 7729, 7837, 7900), and
what its subdivision needs after one (DP-8225)."""
from __future__ import annotations

import os
import re
import tempfile
from contextlib import contextmanager, nullcontext
from functools import partial

import numpy as np

#: MEASURED (Gmsh 4.15.2, a box, a box with a hole): both follow a guiding
#: field Gmsh builds first, and several threads that read it wait for each
#: other without end: the curves of the packing on 16 threads, the curves and
#: the surfaces of the quasi-structured quadrangles from 8.
GUIDED = {9: 'Packing of parallelograms', 11: 'Quasi-structured quad'}
#: MEASURED: the full-quad recombinations fail on several surface threads
#: ("1D mesh cannot be divided by 2", or "unable to find 4 23 0 1"), whatever
#: the curves are meshed on, and make every quadrangle on one.
FULL_QUAD = {2: 'Simple full quad', 3: 'Blossom full quad'}
#: MEASURED: with the R-tree volume algorithm, which the hex-dominant
#: recombination needs, a surface pass on 15 threads ended Gmsh (signal 6 or
#: 11) in 27 of 30 models, with the recombination on or off, and in none of 18
#: on one thread; the threads of the volume pass make no difference.
RTREE = 9
#: DP-8362. MEASURED (a box, BAMG, 8 runs each, a metric background field or
#: none): "BAMG failed" or the end of Gmsh (signal 11) in 4 to 8 of 8 on 4 or
#: 16 surface threads, chosen for the model or for each of its faces. One face
#: alone never failed, and one thread never did (48 runs).
BAMG = 7
CURVES, SURFACES = 'Mesh.MaxNumThreads1D', 'Mesh.MaxNumThreads2D'
#: DP-7900, DP-7901. The models that hold a surface Compound, by name: Gmsh
#: has no call that reads one back. MEASURED (a box whose top is two joined
#: surfaces): on 4 surface threads 8 of 12 runs ended Gmsh (signal 11) and 3
#: more failed on the volume ("PLC Error"), with "classify" on or off; on one
#: thread none of 12 did, nor any of 48 more passes on a model already meshed.
_JOINED: set = set()
#: DP-8362. The models with BAMG on faces of their own; not read back either.
_BAMG_FACES: set = set()
#: DP-8338. The models with a surface marked for quadrangles; not read back.
#: MEASURED (a box, two boxes, a ball with a ring and a cylinder, 4 threads,
#: 60 to 120 runs each): with ``Mesh.RecombineAll``, or every surface marked,
#: Gmsh ended (signal 11) in the surface pass of 2 to 20 in 100, whatever the
#: recombination; in none of 520 on one surface thread, of 120 with triangles,
#: or of 240 whose surfaces are all transfinite.
_QUAD_FACES: set = set()


def note_algorithm(gmsh, dim, value, tags=()) -> None:
    """Entities *tags* of dimension *dim* were given the algorithm *value*."""
    if int(dim) == 2 and tags:
        from . import empty_faces
        empty_faces.own(gmsh, tags, value)                      # DP-8345
    if int(dim) == 2 and int(value) == BAMG:
        _BAMG_FACES.add(gmsh.model.getCurrent())


def note_recombine(gmsh, dim) -> None:
    """Entities of dimension *dim* were marked for quadrangles."""
    if int(dim) == 2:
        _QUAD_FACES.add(gmsh.model.getCurrent())


def note_compound(gmsh, dim) -> None:
    """A Compound of dimension *dim* was set on the current model."""
    if int(dim) == 2:
        _JOINED.add(gmsh.model.getCurrent())


def note_script(gmsh, path) -> None:
    """The Gmsh script at *path* was read into the current model.

    Gmsh cannot say afterwards what the script set, so its text is asked, with
    the files it reads in turn. MEASURED (the same box, from a script): none
    of 30 runs of "Generate all" on 4 surface threads made the volume. A file
    whose name the script works out itself cannot be looked into, and counts
    as one with a Compound: one thread is slower, several can end Gmsh.
    """
    if _sets_compound(os.path.realpath(path), set()):
        note_compound(gmsh, 2)
    if _sets_compound(os.path.realpath(path), set(), _OWN_BAMG):
        note_algorithm(gmsh, 2, BAMG)
    if _sets_compound(os.path.realpath(path), set(), _OWN_QUADS):
        note_recombine(gmsh, 2)


_COMMENT = re.compile(rb'/\*.*?\*/|//[^\n]*|("[^"\n]*")', re.S)
_COMPOUND = re.compile(rb'\bCompound\s+Surface\b')
_OWN_BAMG = re.compile(
    rb'\bMeshAlgorithm\s+Surface\b[^;=]*=(?!\s*(?:[1-689]|11)\s*;)')
_OWN_QUADS = re.compile(rb'\bRecombine\s+Surface\b')
_READS = re.compile(rb'\b(?:Merge|Include)\b\s*(?:"([^"\n]*)"\s*;?)?')


def _sets_compound(path, seen, sets=_COMPOUND) -> bool:
    if path in seen:
        return False
    seen.add(path)
    try:
        with open(path, 'rb') as handle:
            text = handle.read()
    except OSError:
        return False
    if text[:1] == b'$' or not (
            b'Compound' in text or b'MeshAlgorithm' in text
            or b'Recombine' in text or b'Merge' in text or b'Include' in text):
        return False
    text = _COMMENT.sub(lambda found: found.group(1) or b' ', text)
    if sets.search(text):
        return True
    folder = os.path.dirname(path)
    return any(name is None or _sets_compound(os.path.realpath(os.path.join(
        folder, os.fsdecode(name))), seen, sets)
        for name in (found.group(1) for found in _READS.finditer(text)))


def forget_compounds() -> None:
    """Every model was removed, and its Compounds with it."""
    _JOINED.clear()
    _BAMG_FACES.clear()
    _QUAD_FACES.clear()
    _CUT.clear()
    from . import empty_faces
    empty_faces.forget()


def refuse_bent_compound(gmsh, order, row=None) -> None:
    """DP-8059. A Compound of surfaces whose cells would get curved sides.

    Gmsh places the middle nodes with each node's place on the surface it lies
    on, and what a Compound leaves there are places on the joined surface.
    MEASURED (Gmsh 4.15.2, the duct of the examples, 0.8 x 0.15 x 0.1 m, two
    sides joined): order 2 made it 1.8 m long with 994 of 2,648 cells
    inverted; a pipe and its end, 84 of 3,204; with "classify" off, 10. The
    sides kept straight, none at order 2 or 3. Joined edges do no harm.
    """
    if int(order or 1) < 2 or gmsh.option.getNumber('Mesh.SecondOrderLinear'):
        return
    if row is None and not (_JOINED
                            and gmsh.model.getCurrent() in _JOINED):
        return
    raise RuntimeError(
        (f'entity control {row!r} (Compound)' if row else 'a Compound')
        + f' joins surfaces, and Gmsh cannot make a mesh of order '
        f'{int(order)} on joined surfaces: it puts the middle nodes in the '
        'wrong places. Use element order 1, remove the Compound, or keep the '
        'sides of the cells straight (Gmsh option Mesh.SecondOrderLinear, '
        'value 1).')


def single_thread_passes(gmsh, dim) -> tuple:
    """``(options, reason)``: the passes up to *dim* that need one thread."""
    get, dim = gmsh.option.getNumber, int(dim)
    guided = GUIDED.get(int(get('Mesh.Algorithm') or 0))
    if guided:
        return (CURVES, SURFACES), (
            'the edges and surfaces are meshed on one thread: Gmsh can wait '
            f'without end when several mesh for {guided}')
    if dim >= 2 and int(get('Mesh.Algorithm3D') or 0) == RTREE:
        return (SURFACES,), (
            'the surfaces are meshed on one thread: Gmsh can end without a '
            'word when several mesh them for the R-tree volume algorithm')
    full = FULL_QUAD.get(int(get('Mesh.RecombinationAlgorithm') or 0))
    if full and dim >= 2:
        return (SURFACES,), (
            f'the surfaces are meshed on one thread: Gmsh fails when several '
            f'recombine them with {full}')
    if dim >= 2 and _JOINED and gmsh.model.getCurrent() in _JOINED:
        return (SURFACES,), (
            'the surfaces are meshed on one thread: Gmsh can fail or end '
            'when several mesh them for a Compound')
    if dim >= 2 and (int(get('Mesh.Algorithm') or 0) == BAMG or (
            _BAMG_FACES and gmsh.model.getCurrent() in _BAMG_FACES)):
        return (SURFACES,), (
            'the surfaces are meshed on one thread: Gmsh fails or ends when '
            'several mesh them with BAMG')
    if dim >= 2 and (get('Mesh.RecombineAll') or (
            _QUAD_FACES and gmsh.model.getCurrent() in _QUAD_FACES)):
        return (SURFACES,), (
            'the surfaces are meshed on one thread: Gmsh can end without a '
            'word when several make quadrangles')
    return (), None


VOLUME, DELAUNAY = 'Mesh.Algorithm3D', 1
#: DP-8441. MEASURED (Gmsh 4.15.2, a box, a ball, a cylinder, one thread):
#: with quadrangles on the surface R-tree ends Gmsh, in the surface pass
#: already where that makes them, and "Initial mesh only" and MMG3D fill the
#: volume with tetrahedra that do not meet them: of 327 none was the side of a
#: cell. Delaunay joins each with a pyramid, and fills a structured block as
#: they do.
NOT_ON_QUADS = {3: 'Initial mesh only', 7: 'MMG3D', RTREE: 'R-tree'}
#: These two say so themselves, before they make anything.
REFUSES_QUADS = {4: 'Frontal', 10: 'HXT'}
ON_DELAUNAY = 'the volume is meshed with Delaunay: '
TRIANGLES = (
    'turn off "Quadrilateral surface cells", every Recombine set on a surface '
    'and the quasi-structured surface algorithm, and choose another "Cell '
    'shape" than Quadrangles, or turn on "Split quadrangles"')
#: ``getElementTypes``'s numbers of the quadrangles.
QUADS = frozenset((3, 10, 16, 36, 37, 38))


def _quads_asked(gmsh) -> bool:
    get = gmsh.option.getNumber
    return bool(get('Mesh.RecombineAll') or int(
        get('Mesh.Algorithm') or 0) == 11 or (
            _QUAD_FACES and gmsh.model.getCurrent() in _QUAD_FACES))


def _quads_to_come(gmsh) -> bool:
    """Whether a volume pass makes the surfaces of a read body again, as
    quadrangles (DP-8450). The triangles there are then not what the volume is
    made on. Gmsh does so where no surface of another kind has an element."""
    if not _quads_asked(gmsh):
        return False
    model = gmsh.model
    if any(model.getType(2, tag) != 'Discrete surface'
           and len(model.mesh.getElementTypes(2, tag))
           for _dim, tag in model.getEntities(2)):
        return False
    from round_patches import remeshed_facets
    return bool(remeshed_facets(gmsh))


def _quads_there(gmsh, run) -> bool | None:
    """Whether a body has quadrangles on its surface; ``None`` where no
    surface has elements. The bodies of the boundary layers do not count: they
    are made from their surfaces and not filled."""
    model, any_made = gmsh.model, None
    layers = set(getattr(run, 'layer_volumes', None) or ())
    for _dim, tag in model.getEntities(2):
        kinds = model.mesh.getElementTypes(2, tag)
        if len(kinds):
            any_made = False
            if any(int(kind) in QUADS for kind in kinds) and any(
                    int(up) not in layers
                    for up in model.getAdjacencies(2, tag)[0]):
                return True
    return any_made


#: The models whose quadrangles were cut into triangles since the last pass.
_CUT: set = set()


def cut_quadrangles(gmsh) -> None:
    """DP-8455. "Split quadrangles", between the surface and the volume pass."""
    if QUADS & {int(kind) for kind in gmsh.model.mesh.getElementTypes(2)}:
        gmsh.model.mesh.splitQuadrangles()
    note_cut(gmsh)


def note_cut(gmsh) -> None:
    _CUT.add(gmsh.model.getCurrent())


def stands_on_read_quads(gmsh, run) -> bool:
    """DP-8530. Whether a volume pass is to be made on what read surfaces
    hold: Gmsh would make their quadrangles again as triangles, or, with "all
    quads", not split them; and those that were cut, as quadrangles."""
    if _asked_from_the_app(gmsh) or getattr(run, 'layer_columns', None):
        return False
    there = _quads_there(gmsh, run)
    if there:
        there = not _quads_asked(gmsh) or int(gmsh.option.getNumber(
            'Mesh.SubdivisionAlgorithm') or 0) == 1
    else:
        there = there is False and gmsh.model.getCurrent() in _CUT
    from round_patches import remeshed_facets
    return there and _surfaces_there(gmsh, run) \
        and bool(remeshed_facets(gmsh))


def _as_made(gmsh):
    from .quad_fill import surfaces_as_made
    return surfaces_as_made(gmsh)


def delaunay_instead(gmsh, dim, run=None) -> str | None:
    """Whether a pass up to *dim* has to be made with Delaunay for the 3D
    algorithm that is set: ``None``, or the line that says so (DP-8441).

    It is empty for the surfaces alone: the 3D algorithm makes none of them,
    and only R-tree ends Gmsh there.
    """
    get = gmsh.option.getNumber
    name = NOT_ON_QUADS.get(int(get(VOLUME) or 0)) if int(dim) > 1 else None
    if name is None or _asked_from_the_app(gmsh):
        return None
    if int(dim) == 2:
        return '' if name == 'R-tree' and _quads_asked(gmsh) else None
    there = _quads_there(gmsh, run)
    if there is None or (not there and _quads_to_come(gmsh)):
        # MEASURED: in one pass from nothing R-tree does make its hexahedra
        # from the quadrangles of these.
        there = _quads_asked(gmsh) and not (
            get('Mesh.Recombine3DAll') and (
                int(get('Mesh.Algorithm') or 0) == 11
                or int(get('Mesh.RecombinationAlgorithm') or 0) in FULL_QUAD))
    if not there:
        return None
    return (f'{ON_DELAUNAY}the volume algorithm that is set, {name}, cannot '
            'fill a body with quadrangles on its surface. To use it, mesh the '
            f'surfaces with triangles: {TRIANGLES}')


def _refused_on_quads(gmsh, error=None):
    """The refusal of HXT and Frontal, with what to change. MEASURED: on the
    quasi-structured quadrangles HXT makes no volume and says nothing."""
    if error is not None and not (
            'elements which are not triangles' in str(error)
            or 'with quadrangles on boundary' in str(error)):
        return None             # nothing asked: the session can have ended
    name = REFUSES_QUADS.get(int(gmsh.option.getNumber(VOLUME) or 0))
    if name is None:
        return None
    return RuntimeError(
        f'the volume algorithm that is set, {name}, cannot fill a body with '
        'quadrangles on its surface. Choose Delaunay as "Volume algorithm", '
        f'or mesh the surfaces with triangles: {TRIANGLES}. Step by step, run '
        '2D again and leave out Recombine')


def _curvature_sizes(gmsh):
    """DP-8469. Round a pass: see ``built_in_curvature``."""
    if _asked_from_the_app(gmsh):
        return nullcontext()
    from .built_in_curvature import sized
    return sized(gmsh)


def ready_stretched_faces(gmsh, dim) -> None:
    """DP-8474. Before a pass: see ``stretched_faces``."""
    if int(dim) > 1 and not _asked_from_the_app(gmsh):
        from . import empty_faces, stretched_faces
        stretched_faces.ready(gmsh, empty_faces.given(gmsh))


@contextmanager
def surface_threads(gmsh, dim=2, run=None):
    """Hold the passes on one thread that Gmsh cannot make on several, and
    those on Delaunay that the 3D algorithm cannot make.

    Gives the line for the run's log, or ``None``. The other passes keep the
    threads they were given, and so does everything after the block.
    """
    ready_stretched_faces(gmsh, dim)
    held, volume = {}, delaunay_instead(gmsh, dim, run)
    if volume is not None:
        held[VOLUME] = gmsh.option.getNumber(VOLUME)
        gmsh.option.setNumber(VOLUME, DELAUNAY)
    names, reason = single_thread_passes(gmsh, dim)
    reason = '; '.join(filter(None, (reason, volume))) or None
    held.update({name: gmsh.option.getNumber(name) for name in names})
    for name in names:
        gmsh.option.setNumber(name, 1)
    try:
        with _curvature_sizes(gmsh):
            yield reason
    except BaseException:
        # The pass is what failed. A resident session that ended with it
        # answers nothing more, and must not replace that reason with its own.
        for name, value in held.items():
            try:
                gmsh.option.setNumber(name, value)
            except Exception:                              # noqa: BLE001
                pass
        raise
    for name, value in held.items():
        gmsh.option.setNumber(name, value)


def _views_read(gmsh) -> dict:
    """``{PostView field: the view it reads, or None}``."""
    field = getattr(gmsh.model.mesh, 'field', None)
    readers = [tag for tag in (field.list() if field is not None else ())
               if field.getType(tag) == 'PostView']
    if not readers:
        return {}
    views = [int(tag) for tag in gmsh.view.getTags()]
    by_index = {int(gmsh.view.getIndex(tag)): tag for tag in views}
    found = {}
    for reader in readers:
        tag = int(field.getNumber(reader, 'ViewTag'))
        # As Gmsh does: the index where there is no view of that tag.
        found[int(reader)] = tag if tag in views else by_index.get(
            int(field.getNumber(reader, 'ViewIndex')))
    return found


def ready_size_views(gmsh) -> None:
    """Build the search tree of every view a size field reads (DP-7837).

    Gmsh builds it at the first size it reads, behind an OpenMP barrier that
    every thread of the pass has to reach. Inside the loop over the curves or
    the surfaces only the threads that got one do, and the others are done.
    MEASURED (Gmsh 4.15.2, the automatic field, three tries each): a ball, a
    cylinder, a cone, a torus and two balls never ended on 4, 15 or 32
    threads, a box ended on 4 and never on 15 or 32. One size read here,
    outside the loop, builds the tree, and the pass keeps its threads. Asked
    before every pass: a view changed since has no tree, and one that has it
    answers at once.
    """
    wanted = set(_views_read(gmsh).values())
    for tag in wanted - {None}:
        # Wherever the point is: the tree is built before it is searched.
        gmsh.view.probe(tag, 0.0, 0.0, 0.0)


def guided(gmsh) -> bool:
    """Whether the surface algorithm makes a guiding field of its own."""
    return int(gmsh.option.getNumber('Mesh.Algorithm') or 0) in GUIDED


#: The name Gmsh gives the view its guiding field reads.
GUIDE = 'guiding_field'
#: DP-8416. Model -> the background field (-1: none) before Gmsh put its
#: guiding field in its place.
_BACKGROUND: dict = {}


def _guides(gmsh) -> tuple:
    """``(fields, views)`` a guided surface pass left on the model."""
    read = {field: view for field, view in _views_read(gmsh).items()
            if view is not None
            and gmsh.view.option.getString(view, 'Name') == GUIDE}
    return list(read), sorted(set(read.values()))


def _background(gmsh) -> int | None:
    """The background field; -1 where there is none, ``None`` unknown.

    Gmsh has no call that says it; a script it writes of the model does.
    """
    if not len(gmsh.model.mesh.field.list()):
        return -1
    try:
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'model.geo_unrolled')
            gmsh.write(path)
            with open(path, 'rb') as script:
                found = _BACKGROUND_LINE.findall(script.read())
    except Exception:                                    # noqa: BLE001
        return None
    return int(found[-1]) if found else -1


_BACKGROUND_LINE = re.compile(rb'^Background Field = (\d+);', re.M)


def _asked_from_the_app(gmsh) -> bool:
    """Whether *gmsh* only hands calls to the session, which sees to its
    passes itself (``structure.RemoteGmsh``)."""
    return hasattr(gmsh, '_call') \
        or getattr(gmsh.model.mesh, 'field', None) is None


def ready_guide(gmsh, dim) -> None:
    """Have a guided algorithm start afresh where its surfaces do (DP-8416).

    Gmsh works the guiding field out of a mesh it makes with the sizes there
    are, makes it the background field and uses it again as long as it is
    there. So it has to stay between the edges, the surfaces and the volume of
    one mesh: MEASURED (4.15.2, a box with a size field), with the field of
    the person put back after each pass the three passes made 2,812 cells for
    the 13,789 of one go. And it has to go before the edges or the surfaces
    are made again: "2D" twice, then "3D", made 4,989, and at half the size a
    box had 2,710 triangles for 9,884 and a ball 594 for 1,886. Only with its
    view and the mesh gone too is the next one that of a new model.
    """
    recorded = gmsh
    gmsh = getattr(gmsh, '_t', gmsh)        # no line of the session's script
    if _asked_from_the_app(gmsh):
        return              # the app's copy: the session asks for its passes
    get, guides = gmsh.option.getNumber, _guides(gmsh)
    model = gmsh.model.getCurrent() if guides[0] or guided(gmsh) else None
    if guides[0]:
        made = _has_mesh(gmsh)
        if 0 < made < int(dim) or get('Mesh.MeshOnlyEmpty'):
            return
        field = gmsh.model.mesh.field
        others = [int(tag) for tag in field.list() if tag not in guides[0]]
        own = _background(gmsh) if others else -1
        if own in guides[0]:
            own = _BACKGROUND.get(str(model))
        if own is None or not _can_be_emptied(gmsh):
            return
        for tag in guides[0]:
            field.remove(tag)
        for tag in guides[1]:
            gmsh.view.remove(tag)
        field.setAsBackgroundMesh(own if own in others else -1)
        if made:
            from session_mesh_v1 import empty_mesh
            empty_mesh(gmsh)
    from . import empty_faces
    empty_faces.give_back(recorded)                             # DP-8345
    if guided(gmsh):
        _BACKGROUND[str(model)] = _background(gmsh)
        from . import facet_guide
        if facet_guide.needed(gmsh):
            facet_guide.make(gmsh)
        elif not guides[0] and _has_mesh(gmsh) and _can_be_emptied(gmsh):
            # Of a mesh that is there it takes the sizes as they are, of its
            # own first one three quarters. MEASURED: 1,340 triangles after
            # another algorithm for 2,034.
            from session_mesh_v1 import empty_mesh
            empty_mesh(gmsh)


def _has_mesh(gmsh) -> int:
    """The highest dimension with an element; 0 without a line."""
    if _asked_from_the_app(gmsh):
        return 0            # as ready_guide
    return max((dim for dim, tag in gmsh.model.getEntities() if dim > 0 and
                len(gmsh.model.mesh.getElementTypes(dim, tag))), default=0)


def _surfaces_there(gmsh, run=None) -> bool:
    """Whether every surface to be meshed has elements. Those of a body *run*
    left out never have any (DP-8331)."""
    out = ()
    if getattr(run, 'left_out_bounds', None):
        from .left_out import loose
        out = set(loose(gmsh, run))
    return all(len(gmsh.model.mesh.getElementTypes(2, tag))
               for _dim, tag in gmsh.model.getEntities(2)
               if (2, int(tag)) not in out)


def _on_read_triangles(gmsh) -> bool:
    from . import facet_guide
    return facet_guide.needed(gmsh)


def _can_be_emptied(gmsh) -> bool:
    """Whether every surface can be meshed again: read triangles that have no
    shape of their own are all there is of them."""
    read = [tag for _dim, tag in gmsh.model.getEntities(2)
            if gmsh.model.getType(2, tag) == 'Discrete surface']
    if not read:
        return True
    from round_patches import remeshed_facets
    return set(read) <= set(remeshed_facets(gmsh))


def draw(gmsh, dim=2) -> None:
    """A surface pass that only draws the shape or reads sizes.

    It takes the plain algorithms where the chosen one needs one thread.
    MEASURED: a guided algorithm leaves its guiding field as the background
    field, and the mesh made after a drawing took the size of the drawing
    (3,047 tetrahedra, then no volume at all, where a new model has 5,171);
    a full-quad recombination cannot draw a closed face. Nor can Packing of
    parallelograms on a single surface (DP-8506, "require a scaled cross
    field"): such a surface is drawn with Frontal-Delaunay.
    """
    from . import empty_faces
    own = {tag: value for tag, value in empty_faces.given(gmsh).items()
           if value in GUIDED}
    if own:
        there = {int(tag) for _dim, tag in gmsh.model.getEntities(2)}
        own = {tag: own[tag] for tag in own if tag in there}
    plain = {}
    if single_thread_passes(gmsh, 2)[0]:
        plain = {'Mesh.Algorithm': 6, 'Mesh.RecombinationAlgorithm': 1,
                 'Mesh.RecombineAll': 0, 'Mesh.Algorithm3D': 1}
    held = {name: gmsh.option.getNumber(name) for name in plain}
    ready_size_views(gmsh)
    for name, value in plain.items():
        gmsh.option.setNumber(name, value)
    try:
        for tag in own:
            gmsh.model.mesh.setAlgorithm(2, tag, empty_faces.FRONTAL)
        with surface_threads(gmsh, dim):
            gmsh.model.mesh.generate(int(dim))
    except Exception as error:
        if 'require a scaled cross field' in str(error):
            raise RuntimeError(NO_GUIDE) from error     # one of a script
        raise
    finally:
        for tag, value in own.items():
            gmsh.model.mesh.setAlgorithm(2, tag, value)
        for name, value in held.items():
            gmsh.option.setNumber(name, value)


#: DP-7730. The option values that run Gmsh's elastic smoother.
ELASTIC = (2, 3)


def refuse_endless_smoothing(order) -> None:
    """MEASURED: the elastic smoother never ends on a volume above order 2."""
    if int(order or 1) > 2:
        raise RuntimeError(
            f'the elastic high-order smoother of Gmsh 4.15.2 never ends on a '
            f'volume mesh of order {int(order)}; use another high-order '
            'optimisation, or order 2')


#: DP-8225. What Gmsh's subdivision leaves wrong in a mesh. MEASURED (Gmsh
#: 4.15.2, a cylinder and one with prisms on its top): barycentric subdivision
#: turns two of the four tetrahedra it makes of each inside out, in
#: ``generate`` as in ``refine``: the volumes add up to nothing. And a face
#: with no CAD (of a mesh read from a file) gets the centre node of each
#: triangle it splits into quadrangles at the origin; hexahedra beside it are
#: then inside out: 749 of 4,896.
BARYCENTRIC = 3
#: ``getElements``'s number of the quadrangle.
_QUADRANGLE = 3


def _points(gmsh) -> dict:
    """``{node: place}`` of the whole mesh."""
    nodes, points, _p = gmsh.model.mesh.getNodes()
    return dict(zip(np.asarray(nodes, dtype=int).tolist(), map(
        tuple, np.asarray(points, dtype=float).reshape(-1, 3).tolist())))


def _place_centres(gmsh, old) -> None:
    """Put the centres left at the origin back; *old* holds the places of the
    nodes before the split, which gives every node another number.

    A centre lies across each of its pieces from a corner, which was there
    before; a corner lies across from a centre and a middle from a middle.
    """
    mesh, now = gmsh.model.mesh, None
    for dim, tag in gmsh.model.getEntities(2):
        if gmsh.model.getType(dim, tag) != 'Discrete surface':
            continue
        now = now or _points(gmsh)
        near: dict[int, set] = {}
        for kind, held in zip(*mesh.getElements(dim, tag)[::2]):
            if kind != _QUADRANGLE:
                continue
            for piece in np.asarray(held, dtype=int).reshape(-1, 4).tolist():
                for at, node in enumerate(piece):
                    if not any(now[node]) and any(now[piece[at - 2]]) \
                            and now[piece[at - 2]] in old:
                        near.setdefault(node, set()).update(
                            (piece[at - 1], piece[at - 3]))
        for node, others in near.items():
            mesh.setNode(node, np.mean([now[other] for other in others],
                                       axis=0).tolist(), [])


def _turn_cells(gmsh) -> None:
    mesh = gmsh.model.mesh
    for dim, tag in gmsh.model.getEntities(3):
        for tags in mesh.getElements(dim, tag)[1]:
            if not len(tags):
                continue
            volumes = np.asarray(mesh.getElementQualities(tags, 'volume'))
            turned = np.asarray(tags)[volumes < 0]
            if len(turned):
                mesh.reverseElements(turned)


def mend_subdivided(gmsh, refine=None):
    """After a volume pass; with *refine* that is called first."""
    kind = int(gmsh.option.getNumber('Mesh.SubdivisionAlgorithm') or 0)
    answer = None
    if refine is not None:
        old = set(_points(gmsh).values()) if kind in (1, 2) else set()
        answer = refine()
        if old:
            _place_centres(gmsh, old)
        if kind == 1:
            from .split_nodes import straighten
            straighten(gmsh)                                # DP-8530
    if kind == BARYCENTRIC or (refine is not None and kind == 2):
        _turn_cells(gmsh)
    return answer


def split_about_centres(gmsh) -> None:
    """DP-9105. The barycentric split, once the cells are optimised.

    The explicit Netgen passes make the cells of a volume anew. MEASURED
    (4.15.2, a box): 922 tetrahedra, 3,688 after the split, 1,005 after one
    ``optimize('Netgen')``. So both routes hold the split back until those
    passes are done, and make it here."""
    gmsh.option.setNumber('Mesh.SubdivisionAlgorithm', BARYCENTRIC)
    if gmsh.option.getNumber('Mesh.ElementOrder') > 1:
        gmsh.model.mesh.setOrder(1)             # raised again after it
    mend_subdivided(gmsh, gmsh.model.mesh.refine)


NOT_SMOOTHED = ('Gmsh cannot move the nodes of a surface that has no CAD, as '
                'in a mesh read from a file: {} stayed where they were')


def _places(gmsh) -> dict:
    """``{node: place}`` on the faces with no CAD."""
    found = {}
    for dim, tag in gmsh.model.getEntities(2):
        if gmsh.model.getType(dim, tag) == 'Discrete surface':
            nodes, points, _p = gmsh.model.mesh.getNodes(
                dim, tag, returnParametricCoord=False)
            found.update(zip(np.asarray(nodes, dtype=int).tolist(),
                             np.asarray(points, dtype=float).reshape(
                                 -1, 3).tolist()))
    return found


def keeping_faces(gmsh, act):
    """DP-8225. *act* (an optimiser) with no node of a face sent to the
    origin. MEASURED: on the quadrangles of a face with no CAD Laplace2D and
    Relocate2D put every node they mean to move there, and move no other."""
    before = _places(gmsh)
    answer = act()
    if not before:
        return answer
    sent = [node for node, place in _places(gmsh).items()
            if not any(place) and any(before.get(node, ()))]
    for node in sent:
        gmsh.model.mesh.setNode(node, before[node], [])
    if not sent:
        return answer
    said = NOT_SMOOTHED.format(f'{len(sent)} nodes')
    gmsh.logger.write(said, 'warning')
    return {'note': said}


#: DP-8338. MEASURED: "Pyramid top vertex already classified on volume 1
#: (!= 2) - non-manifold quad boundaries not supported yet".
SHARED_QUADS = (
    'two bodies share a wall of quadrangles{}, and Gmsh can put the pyramids '
    'it needs on one side of it only. Mesh that wall with triangles: turn off '
    '"Quadrilateral surface cells" and any Recombine set on that surface and '
    'choose another "Cell shape" than Quadrangles, or turn on "Split '
    'quadrangles". Or make one of the two bodies a structured block. Step by '
    'step, run 2D again and leave out Recombine')


def _shared_quads(gmsh, error) -> str:
    """Which surfaces, for :data:`SHARED_QUADS`: those between the two volumes
    the *error* of Gmsh names."""
    model = gmsh.model
    pair = re.search(r'volume (\d+) \(!= (\d+)\)', str(error))
    pair, found = {int(tag) for tag in pair.groups()} if pair else set(), []
    try:
        for _dim, tag in model.getEntities(2):
            if pair <= set(map(int, model.getAdjacencies(2, tag)[0])) and any(
                    int(kind) in QUADS
                    for kind in model.mesh.getElementTypes(2, tag)):
                names = [model.getPhysicalName(2, group) for group
                         in model.getPhysicalGroupsForEntity(2, tag)]
                found.append(' '.join(
                    [str(tag), *(f'"{name}"' for name in names if name)]))
    except Exception:                                        # noqa: BLE001
        found = []                  # the reason matters more than the place
    more = f' and {len(found) - 5} more' if len(found) > 5 else ''
    return pair and found and (
        f' (surface{"s" * (len(found) > 1)} {", ".join(found[:5])}{more})'
    ) or ''


def _refuse_shared_quads(gmsh) -> None:
    """DP-8530. Before a volume pass on the quadrangles of read surfaces: Gmsh
    finds a wall of two bodies in the middle of it, and ends when the mesh it
    then leaves is deleted. Such a pass gave triangles before."""
    model = gmsh.model
    seen = not gmsh.option.getNumber('Mesh.MeshOnlyVisible')

    def filled(tag):
        return (seen or model.getVisibility(3, tag)) \
            and not len(model.mesh.getElementTypes(3, tag))
    for _dim, tag in model.getEntities(2):
        if QUADS & {int(kind) for kind in model.mesh.getElementTypes(2, tag)}:
            above = [int(up) for up in model.getAdjacencies(2, tag)[0]]
            if len(above) > 1 and all(map(filled, above)):
                raise SharedQuads(SHARED_QUADS.format(_shared_quads(
                    gmsh, 'volume {} (!= {})'.format(*above))))


class SharedQuads(RuntimeError):
    """MEASURED: Gmsh is left with nodes that belong to two volumes, and
    deleting that mesh, or ``gmsh.finalize``, ends the process (signal 11);
    see :func:`_without_half_made`."""


def _to_be_filled(gmsh) -> list:
    """The volumes a volume pass makes."""
    model, get = gmsh.model, gmsh.option.getNumber
    empty, seen = get('Mesh.MeshOnlyEmpty'), get('Mesh.MeshOnlyVisible')
    return [(dim, tag) for dim, tag in model.getEntities(3) if not (
        empty and len(model.mesh.getElementTypes(dim, tag))) and (
            not seen or model.getVisibility(dim, tag))]


def _without_half_made(gmsh, volumes) -> None:
    """DP-8553. After :class:`SharedQuads`: the mesh as it was before the
    volumes. MEASURED (two boxes, a ball in a box, both also read from
    triangles): with each node given to the one entity it is of, the mesh can
    be deleted and made again."""
    gmsh = getattr(gmsh, '_t', gmsh)            # no line of the script
    gmsh.model.mesh.reclassifyNodes()
    gmsh.model.mesh.clear(volumes)


#: The model :func:`forget_errors` makes and removes.
NO_ERRORS = 'foammesh-no-errors'


def forget_errors(gmsh) -> None:
    """DP-8336. Gmsh counts the errors since its last mesh pass. MEASURED
    (4.15.2, the wheel and FoamMesh's build): with one counted, be it an
    option it does not know, its optimisers, ``setOrder`` and ``recombine``
    return at once and say nothing. A pass sets the count to none, and one
    over an empty model leaves the mesh as it is."""
    try:
        if not gmsh.logger.getLastError():
            return
    except Exception:                                        # noqa: BLE001
        return
    home = gmsh.model.getCurrent()
    gmsh.model.add(NO_ERRORS)
    try:
        gmsh.model.mesh.generate(0)
    finally:
        gmsh.model.setCurrent(NO_ERRORS)
        gmsh.model.remove()
        gmsh.model.setCurrent(home)


UNCHANGED = 'Gmsh changed nothing; the mesh is as it was'


def _whole(gmsh) -> list | None:
    try:
        nodes, points, _p = gmsh.model.mesh.getNodes()
        kinds, _tags, corners = gmsh.model.mesh.getElements()
    except Exception:                                        # noqa: BLE001
        return None         # not compared: no reason to fail the optimiser
    return [np.asarray(row) for row in (nodes, points, kinds, *corners)]


def told_if_unchanged(gmsh, act):
    """DP-8336. *act* (an optimiser); its answer says when the mesh is the
    same after it."""
    before = _whole(gmsh)
    answer = act()
    after = _whole(gmsh)
    if (answer or before is None or after is None
            or len(before) != len(after)
            or not all(map(np.array_equal, before, after))):
        return answer
    return {'note': UNCHANGED}


def _frontal_instead(gmsh, dim, run):
    """``(for the whole model, {surface: (its own, the one to use)}, lines)``
    where a guided algorithm that is set cannot do its work, else ``None``.
    A guided model meshes the surfaces for its edges already.

    DP-8482. With layers. MEASURED (4.15.2, a box, a cylinder, an STL box,
    three layers): Gmsh put the nodes of a layer's top on other columns than
    those of its wall, a third of the cells were folded, whatever the
    thickness. With the guiding field made beforehand, or given to the walls
    alone, cells were inverted or the volume was refused. The other surface
    algorithms grew every layer.

    DP-8500. On single surfaces, of a model with another algorithm. MEASURED:
    Packing of parallelograms ended the pass ("require a scaled cross
    field"); the quasi-structured one made the triangles of a mesher Gmsh
    logs as "Unknown", and no quadrangle. So did the surfaces given the same
    one as the whole model; these take the model's (0).
    """
    if int(dim) < 1 or _asked_from_the_app(gmsh):
        return None
    from . import empty_faces
    own = {tag: value for tag, value in empty_faces.given(gmsh).items()
           if value in GUIDED}
    if own:
        there = {int(tag) for _dim, tag in gmsh.model.getEntities(2)}
        own = {tag: own[tag] for tag in own if tag in there}
    layers = bool(getattr(run, 'layer_columns', None))
    asked = int(gmsh.option.getNumber('Mesh.Algorithm') or 0)
    # MEASURED: the quasi-structured one makes every surface, whatever single
    # ones were given.
    used, lines = 6 if layers or asked != 11 else 0, []
    if layers and asked in GUIDED:
        lines.append(LAYERS_FOLD.format(GUIDED[asked], 'the surfaces'))
    for value in () if lines else sorted(set(own.values())):
        if value == asked:
            continue
        where = empty_faces._names(getattr(gmsh, '_t', gmsh), sorted(
            tag for tag, one in own.items() if one == value))
        lines.append((LAYERS_FOLD if layers else ONLY_FOR_ALL).format(
            GUIDED[value], where, *(
                ('Frontal-Delaunay',) if used else (GUIDED[asked],))))
    if not lines and not own:
        return None
    return layers and asked in GUIDED, {
        tag: (value, 0 if value == asked and not layers else used)
        for tag, value in own.items()}, lines


LAYERS_FOLD = (
    '{} cannot be used in a mesh with boundary layers: Gmsh folds their '
    'cells. Frontal-Delaunay meshed {} instead')
ONLY_FOR_ALL = (
    '{0} works only as the surface algorithm of the whole mesh, not on single '
    'surfaces. {2} meshed {1} instead')
#: Of a surface a script gave it: which one, Gmsh does not say.
NO_GUIDE = (
    f'a surface has {GUIDED[9]} as an algorithm of its own, and Gmsh can use '
    'it only for the whole mesh. Give that surface another algorithm, or '
    f'choose {GUIDED[9]} as the surface algorithm of the whole mesh')


def mesh(gmsh, dim, run=None) -> str | None:
    """:func:`_mesh`, with Frontal-Delaunay where the guided algorithm that is
    set cannot do its work (DP-8482, DP-8500)."""
    instead = _frontal_instead(gmsh, dim, run)
    if instead is None:
        return _mesh(gmsh, dim, run)
    from . import empty_faces
    all_of_them, own, lines = instead
    asked = gmsh.option.getNumber('Mesh.Algorithm')
    if all_of_them:
        gmsh.option.setNumber('Mesh.Algorithm', empty_faces.FRONTAL)
    for tag, (_value, used) in own.items():
        gmsh.model.mesh.setAlgorithm(2, tag, used)
    try:
        held = _mesh(gmsh, dim, run)
    finally:
        if all_of_them:
            gmsh.option.setNumber('Mesh.Algorithm', asked)
        there = {int(tag) for _dim, tag in gmsh.model.getEntities(2)} \
            if own else ()
        for tag, (value, _used) in own.items():
            if tag in there:
                gmsh.model.mesh.setAlgorithm(2, tag, value)
    if not lines or int(dim) < 2:
        return held
    why = '; '.join(lines)
    empty_faces.tell(gmsh, why)
    ledger = getattr(run, 'ledger', None)
    if ledger is not None and getattr(run, 'frontal_said', None) != why:
        run.frontal_said = why
        changed = {tag: value for tag, (value, _used) in own.items()
                   if value != asked}
        run.frontal_for = None if all_of_them else frozenset(changed)
        ledger.record(
            'gmsh/algorithms/surface.' + (
                'layers' if getattr(run, 'layer_columns', None) else 'own'),
            int(asked if all_of_them else min(changed.values())),
            int(asked) if any(not used for tag, (_value, used) in own.items()
                              if tag in changed) else empty_faces.FRONTAL,
            matched=True, note=why)
    return held


def _mesh(gmsh, dim, run=None) -> str | None:
    """``gmsh.model.mesh.generate(dim)``; the line for the log if a pass of
    it was held to one thread. *run* knows what is left out."""
    get = gmsh.option.getNumber
    if int(dim) > 2 and int(get('Mesh.HighOrderOptimize') or 0) in ELASTIC:
        refuse_endless_smoothing(get('Mesh.ElementOrder'))
    if int(dim) > 1:
        refuse_bent_compound(gmsh, get('Mesh.ElementOrder'))
    if int(dim) == 2 and get('Mesh.MeshOnlyEmpty') and guided(gmsh):
        # DP-8416. A guided pass makes every surface again, whatever the
        # option says. MEASURED: a box of 1,636 triangles, none missing, came
        # back with 1,202, and 3,072 cells for 7,609. So it is left out where
        # nothing is missing, and one new pass makes them all where one is.
        if _surfaces_there(gmsh, run):
            return None
        gmsh.option.setNumber('Mesh.MeshOnlyEmpty', 0)
        try:
            return _mesh(gmsh, 2, run)
        finally:
            gmsh.option.setNumber('Mesh.MeshOnlyEmpty', 1)
    if int(dim) > 2 and guided(gmsh) and _has_mesh(gmsh) == 2 \
            and not _guides(gmsh)[0] and _surfaces_there(gmsh, run) \
            and not _on_read_triangles(gmsh):
        # The volume is made on the surfaces there are, of another algorithm.
        # A guided one made them all again; none is made now.
        algorithm = get('Mesh.Algorithm')
        gmsh.option.setNumber('Mesh.Algorithm', 6)
        try:
            return _mesh(gmsh, dim, run)
        finally:
            gmsh.option.setNumber('Mesh.Algorithm', algorithm)
    if int(dim) > 2 and guided(gmsh) and not _asked_from_the_app(gmsh) \
            and _has_mesh(gmsh) < 2 and gmsh.model.getEntities(2):
        _mesh(gmsh, 2, run)     # DP-8345: looked at before the volume
    split = int(dim) > 2 and int(get('Mesh.SubdivisionAlgorithm') or 0) == 1 \
        and not _asked_from_the_app(gmsh)
    if split and _quads_there(gmsh, run) is None and gmsh.model.getEntities(2):
        _mesh(gmsh, 2, run)     # DP-8530: a volume pass splits no surface
    kept = int(dim) > 2 and stands_on_read_quads(gmsh, run)
    if kept:
        _refuse_shared_quads(gmsh)
    if _CUT:
        _CUT.discard(gmsh.model.getCurrent())
    if not kept:
        ready_guide(gmsh, dim)
    ready_size_views(gmsh)
    # DP-4115. Gmsh ends on cells it cannot raise: they are looked at first.
    order = int(get('Mesh.ElementOrder') or 1) if int(dim) > 2 else 1
    tips = int(dim) > 2 and not _asked_from_the_app(gmsh)
    if tips:
        from . import pyramid_tips
        tips = pyramid_tips.expected(gmsh) or _quads_to_come(gmsh)
        # Not the sides of the layers: such a model is meshed as it was.
        quads = _quads_asked(gmsh) or bool(_quads_there(gmsh, run))
    # DP-8530. Split on straight sides, straightened, and raised after it.
    split = int(dim) == 2 and int(get('Mesh.SubdivisionAlgorithm') or 0) == 1 \
        and not _asked_from_the_app(gmsh)
    if split:
        from round_patches import remeshed_facets
        order = int(get('Mesh.ElementOrder') or 1) \
            if remeshed_facets(gmsh) else 1
    raised = order > (1 if tips or split else 2)
    # DP-8554. Nothing is split or raised before the nodes are put right.
    packed = nullcontext()
    if int(dim) > 1 and not _asked_from_the_app(gmsh):
        from .packed_nodes import on_each_surface, put_right
        packed = put_right(gmsh) if int(dim) == 2 \
            else on_each_surface(gmsh, dim)                 # DP-8963
    filled = _to_be_filled(gmsh) if int(dim) > 2 \
        and not _asked_from_the_app(gmsh) else []
    again = None
    with surface_threads(gmsh, dim, run) as reason:
        if raised:
            gmsh.option.setNumber('Mesh.ElementOrder', 1)
        try:
            with packed, _as_made(gmsh) if kept else nullcontext(), (
                    pyramid_tips.mended(gmsh, quads) if tips
                    else nullcontext()):
                if tips and quads and int(get(VOLUME) or 0) == DELAUNAY:
                    from .quad_fill import fill
                    make = partial(fill, gmsh, dim)         # DP-8450
                else:
                    make = partial(_generate, gmsh, int(dim), run)  # DP-8445
                if filled and not kept:
                    from . import made_again
                    again = made_again.volume(gmsh, make, filled, run)
                else:
                    make()
        except Exception as error:
            if 'non-manifold quad boundaries' in str(error):
                said = SHARED_QUADS.format(_shared_quads(gmsh, error))
                if filled:
                    _without_half_made(gmsh, filled)
                raise SharedQuads(said) from error
            if 'require a scaled cross field' in str(error):
                raise RuntimeError(NO_GUIDE) from error         # DP-8500
            if 'not ready yet for periodic surfaces' not in str(error):
                refused = _refused_on_quads(gmsh, error)        # DP-8441
                if refused:
                    raise refused from error
                raise
            # MEASURED: any face closed on itself, such as a hole's wall.
            raise RuntimeError(
                'the full-quad recombinations cannot mesh a face that is '
                'closed on itself, such as the wall of a cylinder or a hole; '
                'choose Simple or Blossom as the recombination algorithm'
            ) from error
        finally:
            if raised:
                gmsh.option.setNumber('Mesh.ElementOrder', order)
        if split:
            from .split_nodes import straighten
            straighten(gmsh)                                # DP-8530
        if int(dim) > 2:
            if int(get(VOLUME) or 0) == 10 \
                    and int(get('Mesh.Algorithm') or 0) == 11 \
                    and gmsh.model.getEntities(3) \
                    and not len(gmsh.model.mesh.getElementTypes(3)) \
                    and _quads_there(gmsh, run):
                raise _refused_on_quads(gmsh)
            mend_subdivided(gmsh)                           # DP-8225
        if raised:
            from .orders import finish
            finish(gmsh, order)
        _look_for_empty_faces(gmsh, dim, run)
        if again:                                           # DP-8586
            from . import empty_faces
            empty_faces.tell(gmsh, again)
        if int(dim) > 2 and int(get('Mesh.ElementOrder') or 1) > 1 \
                and not _asked_from_the_app(gmsh):
            from . import empty_faces
            from .bent_cells import unfold
            said = unfold(gmsh)                             # DP-8555
            if said:
                empty_faces.tell(gmsh, said)
    return reason


def _generate(gmsh, dim, run) -> None:
    """``generate(dim)``, with the tips of cones mended (DP-8514)."""
    if dim < 2 or _asked_from_the_app(gmsh):
        gmsh.model.mesh.generate(dim)
        return
    from . import sharp_tips
    sharp_tips.generate(gmsh, dim, run)


def _look_for_empty_faces(gmsh, dim, run) -> None:
    """DP-8345. After a pass: no surface is left nearly empty by a guided
    algorithm without a word."""
    if _asked_from_the_app(gmsh):
        return
    from . import empty_faces
    from .packed_nodes import on_each_surface
    views = [] if int(dim) < 2 or not guided(gmsh) else \
        _guides(getattr(gmsh, '_t', gmsh))[1]

    def again():
        from session_mesh_v1 import empty_mesh
        if getattr(run, 'layer_columns', None):
            run.clear_layer_mesh()
        empty_mesh(gmsh)
        with on_each_surface(gmsh):                         # DP-8963
            gmsh.model.mesh.generate(2)

    if views and int(dim) == 2 and _can_be_emptied(gmsh):
        empty_faces.fill(gmsh, views, again)
    empty_faces.note(gmsh, views)

