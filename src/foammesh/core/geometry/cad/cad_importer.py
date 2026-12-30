#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""CAD import (STEP/IGES/BREP) via OpenCASCADE.

For STEP/IGES this uses the **XDE** readers (``STEPCAFControl_Reader`` /
``IGESCAFControl_Reader``) so the real assembly/part/face **names and colors** in
the CAD file are preserved — not fabricated. BREP carries no such metadata, so it
falls back to a basic topology walk with generic names.

OCCT use is lazy; without the ``[cad]`` extra these raise a clear install hint.
The model-assembly step (``build_model_from_parts``) is pure and unit-tested, so
the name-preservation logic is verified even without OCCT installed.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
import logging
from pathlib import Path
import re
import unicodedata

from .availability import require
from .formats import detect_format
from .model import CadModel, CadBody, CadFace
from .units import READER_UNIT, declared_unit, map_cad_unit

logger = logging.getLogger(__name__)


def _pin_reader_unit() -> None:
    """Ask OCCT for the unit we are about to say the shape is in (R193).

    The XSTEP readers convert every length into ``xstep.cascade.unit``. Left
    alone that is millimetres, but it is a process-wide static that anything
    sharing the interpreter can change -- Gmsh writes it from
    ``Geometry.OCCTargetUnit``, which the mesh runner sets to ``M``. An import
    that inherits whatever was set last is an import whose scale depends on
    what ran before it, so state it every time.

    Plan 31 CP-04. MEASURED: ``SetCVal`` is a silent no-op until an XSTEP
    controller exists. In a fresh interpreter it returns ``False`` and
    ``CVal('xstep.cascade.unit')`` reads back empty; constructing a reader
    afterwards initialises the static to the reader's own default. So this
    pinned nothing on the first import of a process and only ever agreed with
    the default by luck -- which is the coincidence the paragraph above says
    it exists to remove. After initialising the controllers, ``SetCVal``
    returns ``True`` and ``CVal`` reads back ``MM``.
    """
    try:
        from OCC.Core.Interface import Interface_Static
        from OCC.Core.STEPControl import STEPControl_Controller
        from OCC.Core.IGESControl import IGESControl_Controller

        # Idempotent: OCCT keeps the controller already registered for a norm.
        STEPControl_Controller.Init()
        IGESControl_Controller.Init()
        if not Interface_Static.SetCVal('xstep.cascade.unit',
                                        READER_UNIT.upper()):
            logger.debug('OCCT refused the cascade unit pin')
    except Exception as error:  # noqa: BLE001 - OCCT raises many kinds
        logger.debug('could not pin the OCCT cascade unit: %s', error)


# --- pure, testable model assembly ----------------------------------------

@dataclass
class FaceData:
    name: str = ''
    color: str = ''
    #: DP-8024. The name as the file writes it, where it gives one.
    written: str = ''
    # DP-92. What the OCCT face answers about itself, carried so the layer
    # page can tell a selection that meshes from one that cannot. Left unset
    # by the pure assembly path and wherever OCCT could not be asked.
    planar: bool | None = None
    area: float | None = None
    #: Position in the flat face walk over the whole document.
    order: int = -1
    #: Flat-walk positions of the faces this one shares an edge with.
    neighbours: tuple[int, ...] = ()
    #: Flat-walk position of the coincident face in another solid, or -1.
    twin: int = -1
    #: Centre of area, in the shape's unit. Unset where OCCT was not asked.
    centroid: tuple[float, float, float] | None = None
    #: 1-based index in ``TopExp::MapShapes`` over the whole shape, or 0.
    map_index: int = 0
    #: DP-6994. Where Gmsh counts the face when that is not ``order``, or -1.
    gmsh_index: int = -1
    #: DP-6994. False for a face Gmsh leaves out: one beside the solids.
    gmsh_reads: bool = True


@dataclass
class PartData:
    name: str = ''
    color: str = ''
    faces: list[FaceData] = field(default_factory=list)
    #: DP-900. Whether the part is (or holds) a closed solid. ``None`` where
    #: nobody asked OCCT, which every reader treats as "not measured".
    solid: bool | None = None


def _names_of_their_own(names: list[str]) -> list[str]:
    """*names* with a number after each one that came before (``inlet_2``).

    DP-7990. Two parts of a file may each have a face called ``inlet``, and
    two parts may have one name. A number that makes a name the file gives
    elsewhere is left out. A nameless one stays nameless.
    """
    given = set(names)
    taken: set[str] = set()
    numbers: dict[str, int] = {}
    out = []
    for name in names:
        candidate, number = name, numbers.get(name, 2)
        while name and (candidate in taken
                        or candidate != name and candidate in given):
            candidate = f'{name}_{number}'
            number += 1
        numbers[name] = number
        taken.add(candidate)
        out.append(candidate)
    return out


#: OCCT's own switch.
_PIECE_NAMES = 'read.stepcaf.subshapes.name'

#: DP-8024. What CAD programs write where nobody gave a name.
_NO_NAME = frozenset((
    'none', 'null', 'unnamed', 'untitled', 'noname', 'no name', 'unknown',
    'solid', 'compound', 'compsolid', 'shell', 'closed shell', 'open shell',
    'face', 'wire', 'shape', 'assembly', 'default_brep', 'rhino product',
    # The main body of every CATIA part.
    'partbody', 'hauptkörper', 'corps principal', 'corpo principale'))
_FACE_NUMBER = re.compile(r'(advanced[ _]?)?face[ _.-]?\d*')
_PART_NUMBER = re.compile(
    r'(solid|body|part|product|component|volume|shape|brep)[ _.-]*\d*')


def _said(name: str) -> str:
    """*name* as one line, or ``''`` when it says nothing.

    DP-8024. ``NONE``, ``SOLID``, the number of the entity in the file
    (``#294``) and the writer's own line are no names. A face called
    ``face7`` is not either: the list counts its faces with that word.
    """
    name = ' '.join(unicodedata.normalize('NFC', str(name or '')).split())
    low = name.casefold()
    if (not any(letter.isalpha() for letter in name) or low in _NO_NAME
            or low.startswith('open cascade')
            or _FACE_NUMBER.fullmatch(low)):
        return ''
    return name


def _face_word(name: str) -> str:
    """*name* as the list shows a surface: one word, in its own letters."""
    from ..store import GeometryArtifactStore

    return GeometryArtifactStore._shown_word(name)


def _body_words(name: str) -> str:
    """*name* as the list shows a body: its letters, spaces, ``-`` and ``.``"""
    return ' '.join(''.join(
        letter if letter in ' -_.'
        or unicodedata.category(letter)[0] in 'LMN' else '_'
        for letter in name).split())


def _name_parts(parts: list) -> list[PartData]:
    """The parts of ``[(PartData, the name it has without one)]``, named.

    DP-8024. A face or a part the file gives no name keeps its number. So does
    a part called ``Solid1`` like another one.
    """
    for part, _numbered in parts:
        part.name = _said(part.name)
        for face in part.faces:
            face.name = _face_word(face.written) or face.name
    given = Counter(part.name for part, _numbered in parts)
    for part, numbered in parts:
        if (given[part.name] > 1
                and _PART_NUMBER.fullmatch(part.name.casefold())):
            part.name = ''
        part.name = _body_words(part.name) or numbered
    return [part for part, _numbered in parts]


def build_model_from_parts(parts: list[PartData], source_format: str,
                           unit: str = 'mm',
                           declared: str = '') -> CadModel:
    """Assemble a CadModel from extracted (name-bearing) parts. Pure / no OCCT."""
    bodies = []
    listed = iter(_names_of_their_own(
        [face.name for part in parts for face in part.faces]))
    called = _names_of_their_own(
        [part.name or f'Body {i + 1}' for i, part in enumerate(parts)])
    for i, part in enumerate(parts):
        faces = [
            CadFace(id=f'body{i}_face{j}', name=f.name, color=f.color,
                    patch=next(listed),
                    source_ref={'body_index': i, 'face_index': j,
                                'xde_name': f.written or f.name or None},
                    planar=f.planar, area=f.area, face_order=f.order,
                    centroid=f.centroid, map_index=f.map_index,
                    gmsh_index=f.gmsh_index, gmsh_reads=f.gmsh_reads)
            for j, f in enumerate(part.faces)
        ]
        bodies.append(CadBody(id=f'body{i}',
                              name=called[i],
                              color=part.color, faces=faces,
                              solid=part.solid))
    # DP-92. The adjacency and the interface twin are answers about the whole
    # document, and the walk that measured them numbered the faces before
    # they were cut into bodies. Resolving them here, once every id exists,
    # is what lets the layer page read them by patch rather than by position.
    by_order = {f.order: face
                for part, body in zip(parts, bodies)
                for f, face in zip(part.faces, body.faces) if f.order >= 0}
    for part, body in zip(parts, bodies):
        for source, face in zip(part.faces, body.faces):
            face.adjacent_ids = tuple(
                by_order[index].id for index in source.neighbours
                if index in by_order)
            twin = by_order.get(source.twin)
            face.interface_id = twin.id if twin is not None else ''
    return CadModel(source_format=source_format, unit=map_cad_unit(unit),
                    declared_unit=declared or '', bodies=bodies)


# --- OCCT helpers (lazy) --------------------------------------------------

def _shape_color(color_tool, shape) -> str:
    """The colour of *shape* as ``#rrggbb``, or ``''``."""
    from OCC.Core.Quantity import Quantity_Color, Quantity_TOC_sRGB
    from OCC.Core.XCAFDoc import XCAFDoc_ColorSurf, XCAFDoc_ColorGen

    colour = Quantity_Color()
    for kind in (XCAFDoc_ColorSurf, XCAFDoc_ColorGen):
        # DP-8024. By the shape: with a label this call takes other arguments,
        # and the error it raised was taken for "no colour".
        if color_tool.GetColor(shape, kind, colour):
            return '#' + ''.join(f'{int(round(value * 255)):02x}'
                                 for value in colour.Values(Quantity_TOC_sRGB))
    return ''


class _Labels:
    """The names and colours the file gives, by shape.

    DP-8024. A part of an assembly has its names on its own label, once for
    all the places it is used at. So a shape is looked up without its place.
    """

    def __init__(self, shape_tool, color_tool):
        from OCC.Core.TopTools import TopTools_IndexedMapOfShape

        self._shapes, self._colours = shape_tool, color_tool
        self._index = TopTools_IndexedMapOfShape()
        self._found: dict[int, tuple[str, str]] = {}
        self._parts = TopTools_IndexedMapOfShape()

    @staticmethod
    def _bare(shape):
        from OCC.Core.TopLoc import TopLoc_Location

        return shape.Located(TopLoc_Location())

    def _note(self, label, shape) -> None:
        self._found[self._index.Add(self._bare(shape))] = (
            str(label.GetLabelName() or ''),
            _shape_color(self._colours, shape))

    def of(self, shape) -> tuple[str, str]:
        """``(name, colour)``, each ``''`` where the file says nothing."""
        return self._found.get(
            self._index.FindIndex(self._bare(shape)), ('', ''))

    def read(self, label) -> None:
        """Take in *label*, the parts below it and their pieces."""
        from OCC.Core.TDF import TDF_Label, TDF_LabelSequence
        from OCC.Core.TopAbs import TopAbs_FACE, TopAbs_SOLID
        from OCC.Core.TopExp import topexp
        from OCC.Core.TopTools import TopTools_IndexedMapOfShape

        tool = self._shapes
        shape = tool.GetShape(label)
        if self._parts.Contains(shape):
            return
        self._parts.Add(shape)
        below = TDF_LabelSequence()
        if tool.IsAssembly(label):
            tool.GetComponents(label, below)
            for place in range(1, below.Length() + 1):
                part = TDF_Label()
                if tool.GetReferredShape(below.Value(place), part):
                    self.read(part)
            return
        self._note(label, shape)
        tool.GetSubShapes(label, below)
        for place in range(1, below.Length() + 1):
            piece = tool.GetShape(below.Value(place))
            if piece.ShapeType() in (TopAbs_SOLID, TopAbs_FACE):
                self._note(below.Value(place), piece)
        solids = TopTools_IndexedMapOfShape()
        topexp.MapShapes(shape, TopAbs_SOLID, solids)
        name, colour = self.of(shape)
        name = _said(name)
        default = not name or _PART_NUMBER.fullmatch(name.casefold())
        for number in range(1, solids.Size() + 1):
            solid = self._bare(solids.FindKey(number))
            own, painted = self.of(solid)
            own = '' if _said(own) == name else _said(own)
            # CATIA writes the name of the body on each of its faces, which
            # says nothing about a face.
            faces = TopTools_IndexedMapOfShape()
            topexp.MapShapes(solid, TopAbs_FACE, faces)
            places = [self._index.FindIndex(self._bare(faces.FindKey(face)))
                      for face in range(1, faces.Size() + 1)]
            called = {_said(self._found.get(place, ('',))[0])
                      for place in places}
            if (len(places) > 1 and len(called) == 1
                    and (default or called & {own, name})):
                own = own or called.pop()
                for place in places:
                    if place in self._found:
                        self._found[place] = ('', self._found[place][1])
            # The one solid of a part is the part.
            if name and not (default and own):
                own = (name if solids.Size() == 1
                       else own or f'{name} solid {number}')
            self._found[self._index.Add(solid)] = (own, painted or colour)


@contextmanager
def _names_of_pieces_read():
    """DP-8024. Have the STEP reader read the names of solids and faces.

    It leaves them out unless told, and is told for the whole process.
    """
    from OCC.Core.Interface import Interface_Static
    from OCC.Core.STEPCAFControl import STEPCAFControl_Controller

    STEPCAFControl_Controller.Init()
    held = Interface_Static.IVal(_PIECE_NAMES)
    if not Interface_Static.SetIVal(_PIECE_NAMES, 1):
        logger.warning('the names of the faces of a STEP file are not read')
    try:
        yield
    finally:
        Interface_Static.SetIVal(_PIECE_NAMES, held)


# --- readers --------------------------------------------------------------

def _asked(path, step, *given):
    """What *step* of OCCT says of the file. DP-9583. For a damaged one it may
    stop with a message about itself."""
    try:
        return step(*given)
    except MemoryError:
        raise
    except Exception as error:  # noqa: BLE001 - OCCT raises many kinds
        raise ValueError(
            f'{path.name} cannot be read, because the shapes in it are '
            'damaged. Export it again, or get a correct copy of it.'
            ) from error


def read_shape(path):
    """Read a CAD file into a plain OCCT TopoDS_Shape (geometry only). Requires OCCT."""
    require()
    path = Path(path)
    fmt = detect_format(path)
    if not path.is_file():
        raise FileNotFoundError(path)
    if fmt == 'step':
        from OCC.Core.STEPControl import STEPControl_Reader
        from OCC.Core.IFSelect import IFSelect_RetDone
        _pin_reader_unit()
        reader = STEPControl_Reader()
        if reader.ReadFile(str(path)) != IFSelect_RetDone:
            raise ValueError(f'OCCT could not read STEP file: {path}')
        if _asked(path, reader.TransferRoots) <= 0:
            raise ValueError(f'STEP file contains no transferable roots: {path}')
        shape = reader.OneShape()
        if shape.IsNull():
            raise ValueError(f'STEP transfer produced a null shape: {path}')
        return shape
    if fmt == 'iges':
        from OCC.Core.IGESControl import IGESControl_Reader
        from OCC.Core.IFSelect import IFSelect_RetDone
        _pin_reader_unit()
        reader = IGESControl_Reader()
        if reader.ReadFile(str(path)) != IFSelect_RetDone:
            raise ValueError(f'OCCT could not read IGES file: {path}')
        if _asked(path, reader.TransferRoots) <= 0:
            raise ValueError(f'IGES file contains no transferable roots: {path}')
        shape = reader.OneShape()
        if shape.IsNull():
            raise ValueError(f'IGES transfer produced a null shape: {path}')
        return shape
    from OCC.Core.BRepTools import breptools
    from OCC.Core.TopoDS import TopoDS_Shape
    from OCC.Core.BRep import BRep_Builder
    shape = TopoDS_Shape(); builder = BRep_Builder()
    if not _asked(path, breptools.Read, shape, str(path), builder) \
            or shape.IsNull():
        raise ValueError(f'OCCT could not read BREP file: {path}')
    return shape


def read_with_xde(path, fmt: str):
    """Read STEP/IGES with XDE -> (shape, CadModel) preserving names/colors. Requires OCCT."""
    require()
    from OCC.Core.TDocStd import TDocStd_Document
    from OCC.Core.XCAFApp import XCAFApp_Application
    from OCC.Core.XCAFDoc import XCAFDoc_DocumentTool
    from OCC.Core.TDF import TDF_LabelSequence
    from OCC.Core.TopExp import TopExp_Explorer
    from OCC.Core.TopAbs import TopAbs_FACE
    from OCC.Core.TopoDS import TopoDS_Compound
    from OCC.Core.BRep import BRep_Builder

    app = XCAFApp_Application.GetApplication()
    doc = TDocStd_Document('MDTV-XCAF')
    app.NewDocument('MDTV-XCAF', doc)

    _pin_reader_unit()
    if fmt == 'step':
        from OCC.Core.STEPCAFControl import STEPCAFControl_Reader
        reader = STEPCAFControl_Reader()
    else:
        from OCC.Core.IGESCAFControl import IGESCAFControl_Reader
        reader = IGESCAFControl_Reader()
    reader.SetNameMode(True)
    reader.SetColorMode(True)
    from OCC.Core.IFSelect import IFSelect_RetDone
    with _names_of_pieces_read():
        if reader.ReadFile(str(path)) != IFSelect_RetDone:
            raise ValueError(f'OCCT XDE reader could not read {path}')
        if not reader.Transfer(doc):
            raise ValueError(f'OCCT XDE reader could not transfer {path}')

    shape_tool = XCAFDoc_DocumentTool.ShapeTool(doc.Main())
    color_tool = XCAFDoc_DocumentTool.ColorTool(doc.Main())

    free = TDF_LabelSequence()
    shape_tool.GetFreeShapes(free)

    labels = _Labels(shape_tool, color_tool)
    parts: list[tuple[PartData, str]] = []
    # DP-92. One numbering across every free shape, because the questions
    # _measure_faces answers -- who shares an edge with whom, which two faces
    # are one interface written twice -- are about the document, not a part.
    walked: list = []
    builder = BRep_Builder()
    compound = TopoDS_Compound()
    builder.MakeCompound(compound)

    for i in range(1, free.Length() + 1):
        label = free.Value(i)
        shape = shape_tool.GetShape(label)
        builder.Add(compound, shape)
        base_name, base_color = str(label.GetLabelName() or ''), ''
        try:
            base_color = _shape_color(color_tool, shape)
            labels.read(label)
        except Exception as error:  # noqa: BLE001 - OCCT raises many kinds
            # DP-8024. Said aloud: at the debug level this hid for good that
            # no name and no colour was ever read.
            logger.warning('the names in %s could not be read: %s', path,
                           error)

        # The flat walk is the authority. `TopExp_Explorer` visits a shared
        # face once, and `store._cad_solid_names` aligns the model against
        # the tessellation by position in exactly this sequence, so the
        # solids below are only allowed to say where to cut it.
        ordered = []
        explorer = TopExp_Explorer(shape, TopAbs_FACE)
        while explorer.More():
            face = explorer.Current()
            fname, fcolor = labels.of(face)
            # The generic name keeps counting across the whole document: it
            # becomes the patch name, and restarting it inside each solid
            # would put two `face0` patches in one file. DP-7990. It did
            # start again at every part that has no assembly above it.
            data = FaceData(name=f'face{len(walked)}', color=fcolor,
                            order=len(walked), written=_said(fname))
            walked.append((face, data))
            ordered.append((face, data))
            explorer.Next()

        parts.extend(_split_into_solids(
            shape, ordered, labels, base_name, f'Part {i}', base_color))

    _measure_faces(compound, walked)

    # R193. The shape is in the unit the reader was pinned to, not the one
    # the file declares -- OCCT has already done that conversion. Scaling
    # by the declaration afterwards either does it twice or, for the
    # metre-declaring STEP that is most of this corpus, not at all: a
    # 0.6 m tee arrived as a 600 m tee.
    model = build_model_from_parts(_name_parts(parts), fmt, unit=READER_UNIT,
                                   declared=declared_unit(path, fmt))
    try:
        model.entity_counts = entity_counts(compound)
    except Exception as error:  # noqa: BLE001 - OCCT raises many kinds
        logger.debug('OCCT could not count the entities: %s', error)
    return compound, model


def _entities(shape) -> list[list]:
    """The points, curves, surfaces and volumes Gmsh reads from *shape*: those
    of its solids, or all of it when it has none. Gmsh leaves an edge of no
    length out (MEASURED on Gmsh 4.15.2: a sphere has one curve)."""
    from OCC.Core.BRep import BRep_Tool
    from OCC.Core.TopAbs import (
        TopAbs_EDGE, TopAbs_FACE, TopAbs_SOLID, TopAbs_VERTEX)
    from OCC.Core.TopExp import topexp
    from OCC.Core.TopoDS import topods
    from OCC.Core.TopTools import TopTools_IndexedMapOfShape

    solids = TopTools_IndexedMapOfShape()
    topexp.MapShapes(shape, TopAbs_SOLID, solids)
    volumes = [solids.FindKey(k) for k in range(1, solids.Size() + 1)]
    out = []
    for kind in (TopAbs_VERTEX, TopAbs_EDGE, TopAbs_FACE):
        found = TopTools_IndexedMapOfShape()
        for owner in volumes or [shape]:
            topexp.MapShapes(owner, kind, found)
        items = [found.FindKey(k) for k in range(1, found.Size() + 1)]
        if kind == TopAbs_EDGE:
            items = [item for item in items
                     if not BRep_Tool.Degenerated(topods.Edge(item))]
        out.append(items)
    return [*out, volumes]


def entity_counts(shape) -> tuple[int, ...]:
    """DP-7734. How many entities of dimension 0 to 3 Gmsh reads."""
    return tuple(len(items) for items in _entities(shape))


def same_entities(before, after, tolerance: float) -> list[bool]:
    """DP-7733. By dimension, whether each point, curve, surface and volume of
    *before* has the place in the count of *after* it had, so that its number
    still means it. MEASURED: sewing a plain box exchanges two of its faces
    and moves four curves, and leaves its points."""
    import numpy as np
    from OCC.Core.BRep import BRep_Tool
    from OCC.Core.BRepAdaptor import BRepAdaptor_Curve
    from OCC.Core.BRepGProp import brepgprop
    from OCC.Core.GProp import GProp_GProps
    from OCC.Core.TopoDS import topods

    def place(dim, item):
        if dim == 0:
            point = BRep_Tool.Pnt(topods.Vertex(item))
        elif dim == 1:
            curve = BRepAdaptor_Curve(topods.Edge(item))
            point = curve.Value(
                0.5 * (curve.FirstParameter() + curve.LastParameter()))
        else:
            properties = GProp_GProps()
            (brepgprop.SurfaceProperties if dim == 2
             else brepgprop.VolumeProperties)(item, properties)
            point = properties.CentreOfMass()
        return point.X(), point.Y(), point.Z()

    old, new = _entities(before), _entities(after)
    return [len(old[dim]) == len(new[dim]) and all(
        np.linalg.norm(np.subtract(place(dim, one), place(dim, two)))
        <= tolerance for one, two in zip(old[dim], new[dim]))
        for dim in range(4)]


def gmsh_numbers(shape) -> dict:
    """``{face number: (Gmsh's number, read)}``, only where the two differ.

    DP-6994. A face's number is its place in one walk over the whole shape.
    Gmsh counts the faces of the solids and leaves out the ones beside them,
    MEASURED on Gmsh 4.15.2: of `assembly_mixed.step`'s eighteen faces
    ``importShapes`` read twelve, the walk's 0 to 5 and 12 to 17. The faces it
    leaves out are numbered after the last one it reads. Empty for a shape
    with no face beside its solids, or with no solid: there Gmsh reads every
    face, in the order of the walk.
    """
    from OCC.Core.TopAbs import TopAbs_FACE, TopAbs_SOLID
    from OCC.Core.TopExp import TopExp_Explorer, topexp
    from OCC.Core.TopTools import TopTools_IndexedMapOfShape

    owned = TopTools_IndexedMapOfShape()
    explorer = TopExp_Explorer(shape, TopAbs_SOLID)
    while explorer.More():
        topexp.MapShapes(explorer.Current(), TopAbs_FACE, owned)
        explorer.Next()
    read = []
    explorer = TopExp_Explorer(shape, TopAbs_FACE)
    while explorer.More():
        read.append(bool(owned.Contains(explorer.Current())))
        explorer.Next()
    if all(read) or not any(read):
        return {}
    order = sorted(range(len(read)), key=lambda face: (not read[face], face))
    return {face: (place, read[face]) for place, face in enumerate(order)
            if place != face or not read[face]}


def _measure_faces(shape, walked) -> None:
    """Fill in what each OCCT face knows about itself. DP-92.

    *walked* is ``[(TopoDS_Face, FaceData), ...]`` in flat-walk order over the
    whole document, which is the order the mesher reads the file in.

    Three answers, and each one is a question the boundary-layer page could
    not previously ask. Whether a face is flat, because a patch left without a
    layer has its opening closed with a plane ([DP-90]). Which faces it shares
    an edge with, because two patches whose layers grow in opposite directions
    may not share one ([DP-91]). And whether it is one half of an interface --
    two coincident faces, one per solid, which the STEP for a conjugate
    assembly carries and which healing merges into the single face the mesher
    sees. MEASURED on `annulus_shell.step`: seven faces, two of them the bore
    cylinder written twice, and the merge keeps the one the walk saw first.

    Advisory throughout. A document OCCT will not answer for keeps the
    unmeasured `None`, and every reader treats that as "nobody asked".
    """
    if not walked:
        return
    try:
        from OCC.Core.BRepAdaptor import BRepAdaptor_Surface
        from OCC.Core.BRepGProp import brepgprop
        from OCC.Core.GProp import GProp_GProps
        from OCC.Core.GeomAbs import GeomAbs_Plane
        from OCC.Core.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_SOLID
        from OCC.Core.TopExp import TopExp_Explorer, topexp
        from OCC.Core.TopTools import TopTools_IndexedMapOfShape
    except Exception as error:  # noqa: BLE001 - OCCT raises many kinds
        logger.debug('OCCT cannot be asked about the faces: %s', error)
        return

    every_edge = TopTools_IndexedMapOfShape()
    topexp.MapShapes(shape, TopAbs_EDGE, every_edge)
    # The index a face has in this map is the one another program that
    # mapped the same shape names it by (a FoamCAD model does).
    every_face = TopTools_IndexedMapOfShape()
    topexp.MapShapes(shape, TopAbs_FACE, every_face)

    for index, (place, read) in gmsh_numbers(shape).items():
        if index < len(walked):
            walked[index][1].gmsh_index = place
            walked[index][1].gmsh_reads = read

    solids = []
    explorer = TopExp_Explorer(shape, TopAbs_SOLID)
    while explorer.More():
        owned = TopTools_IndexedMapOfShape()
        topexp.MapShapes(explorer.Current(), TopAbs_FACE, owned)
        solids.append(owned)
        explorer.Next()
    # The solids each face is in, by its number in the map.
    homes: dict[int, list[int]] = {}
    for number, owned in enumerate(solids):
        for position in range(1, owned.Size() + 1):
            homes.setdefault(every_face.FindIndex(owned.FindKey(position)),
                             []).append(number)

    sharing, coincident = {}, {}
    for index, (face, data) in enumerate(walked):
        try:
            surface = BRepAdaptor_Surface(face)
            properties = GProp_GProps()
            brepgprop.SurfaceProperties(face, properties)
            centre = properties.CentreOfMass()
            data.planar = surface.GetType() == GeomAbs_Plane
            data.area = float(properties.Mass())
            data.centroid = (float(centre.X()), float(centre.Y()),
                             float(centre.Z()))
            data.map_index = int(every_face.FindIndex(face))
        except Exception as error:  # noqa: BLE001 - OCCT raises many kinds
            logger.debug('OCCT could not measure face %d: %s', index, error)
            continue
        rim = TopTools_IndexedMapOfShape()
        topexp.MapShapes(face, TopAbs_EDGE, rim)
        for position in range(1, rim.Size() + 1):
            number = every_edge.FindIndex(rim.FindKey(position))
            if number:
                sharing.setdefault(number, []).append(index)
        home = tuple(homes.get(data.map_index, ()))
        # Rounded, because two copies of one cylinder written independently
        # into a STEP agree to the last bit they were both written with and
        # not beyond it.
        coincident.setdefault(
            (round(data.area, 9), round(centre.X(), 9),
             round(centre.Y(), 9), round(centre.Z(), 9)), []).append(
                 (index, home))

    beside: dict[int, set] = {}
    for members in sharing.values():
        for index in members:
            beside.setdefault(index, set()).update(members)
    for index, (_face, data) in enumerate(walked):
        data.neighbours = tuple(sorted(beside.get(index, set()) - {index}))

    for members in coincident.values():
        for index, home in members:
            if len(home) > 1:
                # One face, both solids: the interface is already single and
                # it is its own canonical name.
                walked[index][1].twin = index
                continue
            partners = [other for other, elsewhere in members
                        if other != index and elsewhere and elsewhere != home]
            if partners:
                walked[index][1].twin = min(partners)

def _split_into_solids(shape, ordered, labels, base_name: str,
                       numbered: str, base_color: str) -> list:
    """Cut one free shape's face walk into one part per closed solid.

    *ordered* is ``[(TopoDS_Face, FaceData), ...]`` in flat-walk order. The
    return is that same list, partitioned, with nothing added, dropped or
    reordered. A free shape holding no solid, or exactly one, produces the
    single part it always did. Each part comes with the name it has when the
    file gives none: *numbered*, and the number of the solid.
    """
    from OCC.Core.TopAbs import TopAbs_FACE, TopAbs_SOLID
    from OCC.Core.TopExp import TopExp_Explorer, topexp
    from OCC.Core.TopTools import TopTools_IndexedMapOfShape

    solids = []
    solid_exp = TopExp_Explorer(shape, TopAbs_SOLID)
    while solid_exp.More():
        faces = TopTools_IndexedMapOfShape()
        topexp.MapShapes(solid_exp.Current(), TopAbs_FACE, faces)
        solids.append((solid_exp.Current(), faces))
        solid_exp.Next()

    if len(solids) < 2:
        # DP-900. A free shape with no solid in it -- a lone face, an open
        # shell -- is a part, but not a volume.
        own, colour = labels.of(solids[0][0]) if solids else ('', '')
        return [(PartData(name=_said(own) or base_name,
                          color=colour or base_color,
                          faces=[data for _face, data in ordered],
                          solid=bool(solids)), numbered)]

    buckets: list[list] = [[] for _ in solids]
    loose: list = []
    for face, data in ordered:
        for index, (_solid, faces) in enumerate(solids):
            if faces.Contains(face):
                buckets[index].append(data)
                break
        else:
            # A face under no solid is not dropped, and not silently attached
            # to a solid it does not belong to.
            loose.append(data)

    base_name = _said(base_name)
    if not _PART_NUMBER.fullmatch(base_name.casefold()):
        numbered = _body_words(base_name) or numbered
    parts = []
    for index, bucket in enumerate(buckets):
        name, color = labels.of(solids[index][0])
        parts.append((PartData(name=name, color=color or base_color,
                               faces=bucket, solid=True),
                      f'{numbered} solid {index + 1}'))
    if loose:
        parts.append((PartData(color=base_color, faces=loose, solid=False),
                      f'{numbered} loose faces'))
    return parts


def _number_by_flat_walk(shape, walked) -> None:
    """Give each walked face its position in one face walk over *shape*.

    The solids were walked first and the faces beside them after, while the
    tessellation numbers every face by one walk over the whole shape. Where
    a loose face sits between two solids those two orders differ, so the
    positions are read from the one walk and *walked* is put in that order.
    Left as it was when the two walks cannot be laid over each other.
    """
    from OCC.Core.TopAbs import TopAbs_FACE
    from OCC.Core.TopExp import TopExp_Explorer

    pending = list(walked)
    positions = []
    explorer = TopExp_Explorer(shape, TopAbs_FACE)
    while explorer.More():
        current = explorer.Current()
        found = next((index for index, (face, _data) in enumerate(pending)
                      if face.IsSame(current)), None)
        if found is None:
            return
        positions.append(pending.pop(found)[1])
        explorer.Next()
    if pending:
        return
    for position, data in enumerate(positions):
        data.order = position
    walked.sort(key=lambda item: item[1].order)


def build_model(shape, source_format: str, unit_name: str | None = None,
                declared: str = '') -> CadModel:
    """Basic topology walk (no names) — fallback for BREP / when XDE fails. Requires OCCT."""
    require()
    from OCC.Core.TopExp import TopExp_Explorer
    from OCC.Core.TopAbs import TopAbs_SOLID, TopAbs_FACE

    parts: list[PartData] = []
    walked: list = []
    solid_exp = TopExp_Explorer(shape, TopAbs_SOLID)
    while solid_exp.More():
        part = PartData(solid=True)
        face_exp = TopExp_Explorer(solid_exp.Current(), TopAbs_FACE)
        while face_exp.More():
            data = FaceData(order=len(walked))
            walked.append((face_exp.Current(), data))
            part.faces.append(data)
            face_exp.Next()
        parts.append(part)
        solid_exp.Next()
    if parts:
        # Faces beside the solids (a baffle, a fan face) are part of the
        # shape and are faceted with it, so they are kept as one part that
        # bounds nothing.
        part = PartData(solid=False)
        face_exp = TopExp_Explorer(shape, TopAbs_FACE, TopAbs_SOLID)
        while face_exp.More():
            data = FaceData(order=len(walked))
            walked.append((face_exp.Current(), data))
            part.faces.append(data)
            face_exp.Next()
        if part.faces:
            parts.append(part)
            _number_by_flat_walk(shape, walked)
    if not parts:
        part = PartData(solid=False)
        face_exp = TopExp_Explorer(shape, TopAbs_FACE)
        while face_exp.More():
            data = FaceData(order=len(walked))
            walked.append((face_exp.Current(), data))
            part.faces.append(data)
            face_exp.Next()
        parts.append(part)
    _measure_faces(shape, walked)
    return build_model_from_parts(parts, source_format,
                                  unit=map_cad_unit(unit_name),
                                  declared=declared)


def read_cad(path, unit_name: str | None = None):
    """High-level read -> (shape, CadModel). STEP/IGES use XDE (names preserved);
    BREP uses the basic walk. Requires OCCT ([cad] extra)."""
    fmt = detect_format(path)            # validates suffix before requiring OCCT
    if fmt in ('step', 'iges'):
        try:
            shape, model = read_with_xde(path, fmt)
            if not shape.IsNull() and model.n_faces:
                return shape, model
        except Exception as error:  # noqa: BLE001 - OCCT raises many kinds
            logger.warning(
                'XDE read of %s failed (%s); names and colours will be generic',
                path, error)
    shape = read_shape(path)
    if fmt in ('step', 'iges'):
        # R193 on the fallback path too: read_shape pinned the reader, so
        # the shape is in READER_UNIT. unit_name is the unit the user
        # declared in the dialog, which only BREP needs -- it is the one
        # format that cannot state its own.
        return shape, build_model(shape, fmt, READER_UNIT,
                                  declared=declared_unit(path, fmt))
    return shape, build_model(shape, fmt, unit_name)
