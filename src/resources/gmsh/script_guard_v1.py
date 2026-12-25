"""Whether a script of the "Run script" box changes the model (DP-8329).

The step a mesh was made from is locked. A script that only reads the model
may run then; one that changes it is refused at its first change, so nothing
has changed. A Python script can ``import gmsh`` itself, so the calls are
watched where every one of them passes: the library the module calls into.
"""
import re

#: The parts of the Gmsh API, as the names of its C functions begin.
_PARTS = ('ModelMeshField', 'ModelGeoMesh', 'ModelOccMesh', 'ModelMesh',
          'ModelGeo', 'ModelOcc', 'Model', 'ViewOption', 'View', 'PluginOption',
          'Plugin', 'Option', 'Graphics', 'Fltk', 'Parser', 'Onelab',
          'Logger', '')
#: These hold no model: what a script draws, writes or prints.
_BESIDE = ('ViewOption', 'View', 'PluginOption', 'Graphics', 'Fltk', 'Parser',
           'Logger')
_READS = re.compile(
    r'(Get|Is|Has|List|Count|Find|Probe|Check|Measure|Preallocate|Write|Free'
    r'|Malloc|Compute(?!Homology|CrossField))')
#: Options of the window and of what is written, not of the mesh.
_DISPLAY = ('General.', 'Print.', 'PostProcessing.', 'View.', 'View[')
#: Plugins that change the mesh (``plugin_catalogue.MESH_EDITORS``).
MESH_EDITORS = ('SimplePartition', 'Crack', 'Invisible', 'MeshSubEntities',
                'CutMesh', 'VoroMetal', 'HomologyComputation',
                'BoundaryLayer')


class ScriptChangesModel(Exception):
    """A script that may only read the model changes it."""

    def __init__(self):
        # ``session_generate.run_script`` knows the refusal by these words.
        super().__init__('the script changes the model')


class ScriptChangesShapes(ScriptChangesModel):
    """A script changes the shapes under the volumes of the layers."""


#: Of the parts that are no geometry kernel, what changes the shapes.
_SHAPES = {'Model': ('RemoveEntities', 'AddDiscreteEntity'),
           'ModelMesh': ('ClassifySurfaces', 'CreateGeometry',
                         'CreateTopology'),
           '': ('Merge', 'Open')}


def _word(argument) -> str:
    value = getattr(argument, 'value', argument)
    return (value.decode('utf-8', 'replace') if isinstance(value, bytes)
            else str(value))


def changes(name: str, arguments=()) -> bool:
    """Whether the C function *name* of Gmsh changes the model or how it is
    meshed."""
    if not name.startswith('gmsh'):
        return False
    rest = name[4:]
    part = next(p for p in _PARTS if rest.startswith(p))
    if part in _BESIDE or _READS.match(rest[len(part):]):
        return False
    if part == 'Option' and arguments:
        return not _word(arguments[0]).startswith(_DISPLAY)
    if part == 'Plugin' and arguments:
        return _word(arguments[0]) in MESH_EDITORS
    return True


def changes_shapes(name: str) -> bool:
    """Whether the C function *name* changes the shapes, not only the mesh
    on them or how it is made."""
    if not name.startswith('gmsh') or not changes(name):
        return False
    rest = name[4:]
    part = next(p for p in _PARTS if rest.startswith(p))
    return part in ('ModelGeo', 'ModelOcc') or rest[len(part):].startswith(
        _SHAPES.get(part, ('\0',)))


class Watched:
    """The library of Gmsh while a script runs. *reads_only*: the first call
    that changes the model is refused in place of being made. *keep_shapes*:
    the first that changes its shapes."""

    def __init__(self, library, reads_only=False, keep_shapes=False):
        self._library, self._reads_only = library, reads_only
        self._keep_shapes = keep_shapes
        self.changed = self.shaped = False

    def __getattr__(self, name):
        function = getattr(self._library, name)
        if not callable(function) or not name.startswith('gmsh'):
            return function

        def call(*arguments):
            if changes(name, arguments):
                self.changed = True
                self.shaped = self.shaped or changes_shapes(name)
                self.check()
            return function(*arguments)
        return call

    def check(self):
        """Raise when a change was asked for: also after the script, which
        can have taken the refusal for its own."""
        if self.changed and self._reads_only:
            raise ScriptChangesModel()
        if self.shaped and self._keep_shapes:
            raise ScriptChangesShapes()


_NOISE = re.compile(r'//[^\n]*|/\*.*?\*/', re.S)
_TEXT = re.compile(r'"[^"\n]*"')
_LOOPS = re.compile(r'\b(?:For\b[^{}\n]*\{[^{}]*\}|EndFor\b|(?:Else)?If\s*'
                    r'\([^\n]*\)|Else\b|EndIf\b)')
_SAYS = re.compile(r'(?:Printf|Warning|Error)\s*\(')
_SETS = re.compile(r'(?P<name>[A-Za-z]\w*(?:\.\w+)?)\s*(?:\(\s*\)|\[\s*\])?'
                   r'\s*[-+*/]?=(?P<value>.*)', re.S)
#: What is asked of the model in braces: ``Boundary{ Volume{1}; }``.
_ASKED = {'Boundary', 'CombinedBoundary', 'PointsOf', 'BoundingBox', 'Unique',
          'Abs', 'Point', 'Curve', 'Line', 'Surface', 'Volume', 'Mass',
          'CenterOfMass', 'MatrixOfInertia', 'Color'}


def _statements(text):
    """The statements of ``.geo`` lines: a ``;`` in braces ends none."""
    depth, start = 0, 0
    for at, sign in enumerate(text):
        depth += (sign == '{') - (sign == '}')
        if sign == ';' and depth <= 0:
            yield text[start:at].strip()
            start = at + 1
    yield text[start:].strip()


#: Statements about the mesh on the shapes, or how it is made.
_OF_THE_MESH = re.compile(
    r'(?:Mesh|\w+Mesh|SetOrder|Transfinite|Recombine|Smoother|Reverse|Field'
    r'|Background\s+Field|BoundaryLayer\s+Field|MeshSize|MeshAlgorithm'
    r'|Characteristic\s+Length|Physical|Compound|Periodic|Save)\b')


def geo_changes(text, shapes=False) -> bool:
    """Whether ``.geo`` lines do more than read, work out and print. With
    *shapes*: whether they change the shapes."""
    text = _LOOPS.sub(' ', _TEXT.sub('""', _NOISE.sub(' ', str(text))))
    for statement in _statements(text):
        if not statement or _SAYS.match(statement):
            continue
        sets = _SETS.fullmatch(statement)
        if sets is None or (
                '.' in sets['name']
                and not sets['name'].startswith(_DISPLAY)) or not set(
                re.findall(r'([A-Za-z]\w*)\s*\{', sets['value'])) <= _ASKED:
            if shapes and (_OF_THE_MESH.match(statement) or sets is not None
                           and '.' in sets['name']):
                continue
            return True
    return False
