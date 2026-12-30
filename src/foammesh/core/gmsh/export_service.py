"""Write the session mesh in any format, and say what was written (GN15).

:class:`MeshExporter` is the one place the Export page of the Gmsh route
goes through.  It asks the resident session for the facts of its mesh,
refuses a writer that cannot carry them with the reason
(:func:`export_writers.refusal`), writes through the session with the options
chosen, and reads the file back to compare counts.  OpenFOAM and Fluent are
entries of the same list: the session writes a hidden MSH 2.2 copy (the one
``gmshToFoam`` and the publisher of :mod:`publish` read) and the publisher
turns it into a polyMesh, from which ``foamMeshToFluent`` writes the Fluent
file.

Nothing here depends on the solver the mesh is meant for.

Plan 48 GM4 (output honesty).  The user's own ``.msh`` is written exactly as
chosen (any version, ASCII or binary, SaveAll, parametric, split), and
OpenFOAM never reads it: the polyMesh comes from the hidden copy (D1).  A mesh
the target matrix marks CONVERTED is written only through the conversion the
caller names, on a copy made for that write; the mesh in the session and the
user's files are never changed.
"""
from __future__ import annotations

import shutil
import shlex
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from foammesh.core.quantities import names_text
from foammesh.support.error_words import without_class
from foammesh.support.utils import replace_retrying
from foammesh.support.whole_files import Part, full_disk, whole

from . import export_verify
from . import export_writers as writers
from . import option_catalogue as catalogue


class ExportRefused(ValueError):
    """The writer cannot take this mesh, or the destination cannot be used."""


@dataclass
class ExportResult:
    writer: str
    path: str
    files: list = field(default_factory=list)
    bytes: int = 0
    seconds: float = 0.0
    problems: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    expected: dict = field(default_factory=dict)
    found: dict = field(default_factory=dict)
    verified: bool = False
    extra: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.problems and self.bytes > 0

    @property
    def publisher_copy(self) -> dict:
        """The hidden MSH 2.2 copy OpenFOAM was built from (D1), when there was one."""
        return dict(self.extra.get('publisher_copy') or {})

    def to_dict(self) -> dict:
        return {'writer': self.writer, 'path': self.path,
                'files': list(self.files), 'bytes': self.bytes,
                'seconds': self.seconds, 'problems': list(self.problems),
                'notes': list(self.notes), 'expected': dict(self.expected),
                'found': dict(self.found), 'verified': self.verified,
                'ok': self.ok, **self.extra}


#: What the session says of a call that Cancel ended (``session.py``).
CANCELLED = 'the Gmsh session was cancelled'


def _unharmed(there) -> str:
    """DP-7971. What a write that did not come to its end left behind."""
    there = [Path(item) for item in there]
    if not there:
        return 'No file was written.'
    if len(there) == 1:
        return f'{there[0].name} is as it was before.'
    return f'The {len(there)} files that were there are as they were before.'


def _refuse_protected(paths) -> None:
    """DP-9220. A file marked read-only is not written over."""
    from foammesh.core.import_export.overwrite import (
        protected_sentence, write_protected)
    for path in paths:
        held = write_protected(path)
        if held is not None:
            raise ExportRefused(protected_sentence(held))


def _stopped(item, session, error, there) -> ExportRefused:
    """The refusal for a write that *error* ended."""
    if not session.alive and getattr(session, '_cancelled', False):
        error = RuntimeError(CANCELLED)
    elif isinstance(error, ExportRefused) or (
            isinstance(error, PermissionError) and error.errno is None):
        return ExportRefused(str(error))                     # said in words
    return ExportRefused(f'{plain_error(item, error)} {_unharmed(there)}')


def _session_held(session) -> None:
    """Refuse when the session was stopped after it wrote: a write that was
    cancelled puts nothing in place (DP-7971)."""
    if not session.alive:
        ended = getattr(session, '_ended', None)
        raise RuntimeError(str(ended[0]) if ended else CANCELLED)


def plain_error(item, error) -> str:
    """A raw Gmsh exception as a sentence (WALK-2 SG15)."""
    text = str(error).strip()
    if 'OpenCASCADE' in text and 'CAD' in text:
        return f'{item.label}: {writers.NO_CAD}'
    if text == CANCELLED:
        return f'{item.label}: the write was cancelled.'
    if 'segmentation' in text.lower() or 'crashed' in text.lower():
        return (f'{item.label}: Gmsh crashed while writing this file. '
                'Choose another format.')
    return f'{item.label}: Gmsh could not write the file ({text or "no reason given"}).'


def _split_options(raw: dict | None) -> tuple[dict, dict]:
    write, read = {}, {}
    for name, value in dict(raw or {}).items():
        (read if name in writers.READ_OPTIONS else write)[name] = value
    return write, read


class MeshExporter:
    """Exports the mesh a :class:`GmshSession` holds."""

    def __init__(self, session_getter, *, profile=None, overrides=None,
                 kinds=None, doubt=None, section=None, purposes=None):
        self._session_getter = session_getter
        #: ``() -> str``: why the mesh may fail its check, or ``''``
        #: (``GenerateController.surface_doubt``, DP-8002).
        self._doubt = doubt
        self._profile = profile
        #: ``() -> {option: value}``: the project's stored Gmsh options. The
        #: unit pins (D2) are read from it; without it they are locked.
        self._overrides = overrides
        #: ``{volume: 'fluid' or 'solid'}``, for the Fluent file (DP-7845).
        self._kinds = dict(kinds or {})
        #: ``{patch: purpose}``, for the zones of the Fluent file (DP-9078).
        self._purposes = dict(purposes or {})
        #: The mesh dimension settings of the project (DP-8894).
        self._section = dict(section or {})

    def unit_scaling(self) -> float:
        """Metres in one unit of the user's files, from the unit pins (1 when
        locked). DP-6580: the session's model is in metres whatever the pins
        say; this is the unit the files written for the user are in."""
        try:
            stored = dict(self._overrides() or {}) if self._overrides else {}
        except Exception:                                    # noqa: BLE001
            stored = {}
        factor = writers.metres_per_unit(stored)
        return float(factor) if factor else 1.0

    def _nastran_field(self) -> float:
        """The project's ``Mesh.BdfFieldFormat``, or 2, the long field."""
        try:
            stored = dict(self._overrides() or {}) if self._overrides else {}
            return float({catalogue.canonical_name(name): value for
                          name, value in stored.items()}
                         ['Mesh.BdfFieldFormat'])
        except Exception:                                    # noqa: BLE001
            return 2.0

    def stored_options(self, writer_id: str) -> dict:
        """DP-7136. The project's stored Gmsh options *writer_id* reads."""
        try:
            stored = dict(self._overrides() or {}) if self._overrides else {}
        except Exception:                                    # noqa: BLE001
            stored = {}
        return writers.stored_writer_values(writer_id, stored)

    # -- the mesh in hand ------------------------------------------------ #

    def session(self):
        session = self._session_getter()
        if session is None or not session.alive:
            raise ExportRefused('there is no Gmsh session with a mesh yet: '
                                'generate one first')
        return session

    def facts(self) -> writers.MeshFacts:
        return writers.MeshFacts.from_dict(self.session().export_facts())

    def refusal(self, writer_id: str, options=None,
                facts: writers.MeshFacts | None = None, convert=None) -> str:
        facts = facts or self.facts()
        return writers.refusal(writer_id, facts, options, convert=convert)

    def conversions(self, writer_id: str, options=None,
                    facts: writers.MeshFacts | None = None) -> list:
        """The conversions this write needs on the mesh in hand (§4.9.1)."""
        if writers.retired(writer_id):
            return []
        facts = facts or self.facts()
        return writers.conversions(writers.writer(writer_id), facts, options)

    def drops(self, writer_id: str, options=None,
              facts: writers.MeshFacts | None = None) -> list:
        """What this write loses on the mesh in hand, stated before it is written."""
        if writers.retired(writer_id):
            return []
        facts = facts or self.facts()
        return writers.stated_drops(writers.writer(writer_id), facts, options)

    def offered(self, facts: writers.MeshFacts | None = None) -> list:
        """``[(writer, reason or '')]`` for every entry the page lists."""
        facts = facts or self.facts()
        return [(item, writers.refusal(item.id, facts)) for item in
                writers.WRITERS]

    # -- writing ---------------------------------------------------------- #

    def write(self, writer_id: str, destination, options: dict | None = None,
              *, overwrite: bool = False, verify: bool = True,
              check_mesh: bool = False, convert=None,
              extrusion: dict | None = None) -> ExportResult:
        # DP-1437: a retired writer (Medit) is refused before anything else,
        # and so is a destination only a retired writer writes.
        sentence = writers.retired(writer_id) or writers.retired_path(
            destination)
        if sentence:
            raise ExportRefused(sentence)
        try:
            item = writers.writer(writer_id)
        except KeyError as error:
            raise ExportRefused(str(error)) from error
        # DP-7136: the project's stored options this writer reads come first;
        # what the Export page (or the call) sets wins over them.
        options = {**self.stored_options(writer_id), **dict(options or {})}
        facts = self.facts()
        chosen = ((convert,) if isinstance(convert, str)
                  else tuple(convert or ()))
        unknown = [name for name in chosen if name not in writers.CONVERSIONS]
        if unknown:
            raise ExportRefused(
                f'there is no export conversion called {unknown[0]!r}; the '
                f'choices are {", ".join(writers.CONVERSIONS)}')
        reason = writers.refusal(writer_id, facts, options, convert=chosen)
        if reason:
            raise ExportRefused(reason)
        if item.id == 'su2':
            # DP-8893. One zone holds no solid beside the fluid.
            from .manifest import su2_rules
            reason = su2_rules().solid_problem(
                [name for name, kind in self._kinds.items()
                 if kind == 'solid'],
                [name for dim, _tag, name in facts.group_names or ()
                 if dim == 3])
            if not reason and facts.dimension == 2:
                from .plan_derivation import _enum
                reason = su2_rules().section_problem(
                    facts.bounds, _enum(self._section.get('mode'), 'three_d'),
                    _enum(self._section.get('wedgeAxis'), 'x'))
            if reason:
                raise ExportRefused(reason)
        stated = writers.stated_drops(item, facts, options)
        doubt = self._doubt() if self._doubt else ''
        if doubt and item.kind != writers.GEOMETRY:
            stated = [*stated, doubt]
        gaps = self._gaps(facts) if item.kind != writers.GEOMETRY else ''
        if gaps:
            stated = [*stated, gaps]
        try:
            write_options, read_options = _split_options(
                writers.option_values(writer_id, options))
        except catalogue.OptionRefusal as error:
            raise ExportRefused(str(error)) from error
        if item.kind == writers.FOAM:
            try:
                result = self._write_openfoam(
                    item, Path(destination), facts, overwrite,
                    check_mesh=check_mesh, convert=chosen,
                    extrusion=extrusion)
            except Exception as error:                       # noqa: BLE001
                self._refuse_gaps(gaps, error)
                raise
            result.notes += stated
            return result
        if item.kind == writers.FLUENT:
            session, path = self.session(), self._named(
                item, Path(destination))
            older = (path,) if path.exists() else ()
            try:
                result = self._write_fluent(item, Path(destination), facts,
                                            overwrite, convert=chosen,
                                            extrusion=extrusion)
            except Exception as error:                       # noqa: BLE001
                self._refuse_gaps(gaps, error)
                raise _stopped(item, session, error, older) from error
            result.notes += stated
            return result
        path = self._named(item, Path(destination))
        outputs = writers.output_paths(item.id, path, write_options,
                                       facts.partitions)
        existing = [Path(out) for out in outputs if Path(out).exists()]
        if existing and not overwrite:
            raise ExportRefused(f'{existing[0]} already exists; choose '
                                'another name or allow overwriting')
        _refuse_protected(existing)
        if item.id in ('bdf', 'nas'):
            # DP-7492. Gmsh starts at 8 characters a coordinate; the long
            # field is used unless the project's own Gmsh option says other.
            write_options.setdefault('Mesh.BdfFieldFormat',
                                     self._nastran_field())
        scale_note = ''
        metres = self.unit_scaling()
        if (metres != 1.0 and item.id != 'su2'
                and item.kind != writers.GEOMETRY):
            # DP-6580. The model is meshed in metres; the unit pins ask for
            # the user's files in another unit, so the file is scaled to it.
            # The SU2 file stays in metres, the unit SU2 reads.
            own = float(write_options.get('Mesh.ScalingFactor', 1.0) or 1.0)
            write_options['Mesh.ScalingFactor'] = own / metres
            scale_note = (f'the unit pins ask for files in units of '
                          f'{metres:g} m: the file is scaled by '
                          f'{1.0 / metres:g} from the metres it was meshed in')
        else:
            metres = 1.0
        # DP-7971. Gmsh writes beside the file, and what it wrote goes into
        # place when it is whole: until then the older file is untouched.
        session = self.session()
        try:
            with Part(path) as part:
                result, answer = self._write_beside(
                    part, item, write_options, read_options, chosen, facts,
                    verify, metres, existing, overwrite)
        except Exception as error:                           # noqa: BLE001
            raise _stopped(item, session, error, existing) from error
        if 'first_order_copy' in chosen:
            result.notes.append(
                f'{item.label} holds the corner nodes of the order '
                f'{facts.order} mesh (a first-order copy); the mesh in the '
                'session is unchanged')
        if item.id in writers.SHORT_COORDINATES and not answer.get(
                'full_coordinates', True):
            result.notes.append(writers.SHORT_COORDINATES[item.id])
        if scale_note:
            result.notes.append(scale_note)
        result.notes += stated
        return result

    def _gaps(self, facts) -> str:
        """DP-8925. What is open inside the mesh, in words. Only hexahedra
        among tetrahedra are looked at: others are not made so."""
        if not {'hexahedron', 'tetrahedron'} <= set(facts.volume_families()):
            return ''
        from .structure import open_faces_note
        count = self.session().call('session.open_faces')
        return open_faces_note(count if isinstance(count, int) else 0)

    @staticmethod
    def _refuse_gaps(gaps, error) -> None:
        """Those faces are no patch without a name, as the refusal said.
        MEASURED (4.15.2, a box): every choice of conformity left about a
        thousand of them, so none is advised."""
        if gaps and 'named by a physical group' in str(error):
            raise ExportRefused(
                f'{gaps} Mesh the volume again without Hex-dominant, or make '
                'it structured.') from error

    def _write_beside(self, part, item, write_options, read_options, chosen,
                      facts, verify, metres, existing, overwrite):
        """Write into *part*, check it, and put it in place when it may be."""
        session = self.session()
        to_runtime = getattr(session, 'runtime_path', None)
        path = part.path
        outputs = writers.output_paths(item.id, path, write_options,
                                       facts.partitions)
        answer = self._session_write(
            path, write_options, item, outputs, chosen, metres=metres)
        if full_disk(part.folder):
            raise OSError('the disk is full')
        written = all(Path(out).is_file() and Path(out).stat().st_size
                      for out in outputs)
        if verify and item.verify == 'gmsh' and written:
            answer['found'] = _together(
                [self.read_back(Path(out), read_options) for out in outputs])
        result = self._judge(item, path, outputs, answer, facts, verify)
        _session_held(session)
        if result.problems and (existing or not written):
            # Never over a good file. Under a new name a file that is
            # finished, and is not what was asked for, is there to look at.
            result.files, result.bytes = [], 0
            result.problems.append(_unharmed(existing))
        else:
            beside = [item.name for item in part.unasked(outputs)]
            if beside and not overwrite:
                # The X3D writer makes an index.html, whatever stood there.
                raise ExportRefused(
                    f'{beside[0]} already exists in {part.target.parent}, '
                    f'and {item.label} writes a file of that name beside the '
                    'one you named; choose another folder or allow '
                    'overwriting')
            part.name_inside(outputs, to_runtime)
            for entry in result.files:
                file = Path(entry.get('host_path') or entry['path'])
                if file.is_file():
                    entry['bytes'] = file.stat().st_size
            result.bytes = sum(int(entry.get('bytes') or 0)
                               for entry in result.files)
            part.place()
        names = part.named(
            {key: getattr(result, key) for key in (
                'path', 'files', 'problems', 'notes', 'found')},
            to_runtime)
        for key, value in names.items():
            setattr(result, key, value)
        return result, answer

    def _session_write(self, path, write_options, item, outputs, chosen,
                       timeout=None, metres: float = 1.0) -> dict:
        """Write through the session, on a first-order copy when chosen."""
        session = self.session()
        kind = 'geometry' if item.kind == writers.GEOMETRY else 'mesh'
        unit = {} if metres == 1.0 else {'metres_per_unit': metres}
        if 'first_order_copy' not in chosen:
            return session.export_file(path, write_options, kind=kind,
                                       outputs=outputs, **unit)
        result = session.call(
            'session.export_converted', session.runtime_path(path),
            options=dict(write_options), kind=kind,
            outputs=[session.runtime_path(out) for out in outputs],
            convert='first_order_copy', timeout=timeout, **unit)
        root = Path(path).parent
        for entry in result.get('files', ()):
            entry['host_path'] = str(root / Path(entry['path']).name)
        return result

    def read_back(self, path, read_options: dict | None = None) -> dict:
        """The census of *path* read by a Gmsh of its own (never the session's)."""
        return read_back(path, read_options, self._profile)

    @staticmethod
    def _named(item: writers.Writer, destination: Path) -> Path:
        if not item.suffix:
            return destination
        if destination.suffix.lower() == item.suffix:
            return destination
        if destination.suffix and destination.suffix.lower() != item.suffix:
            raise ExportRefused(
                f'{item.label} files end in {item.suffix}, not '
                f'{destination.suffix}')
        return destination.with_name(destination.name + item.suffix)

    def _judge(self, item, path, outputs, answer, facts, verify) -> ExportResult:
        result = ExportResult(writer=item.id, path=str(path),
                              seconds=float(answer.get('seconds') or 0.0))
        result.files = [dict(entry) for entry in answer.get('files', ())]
        named = {Path(out).name for out in outputs}
        for entry in result.files:
            result.bytes += int(entry.get('bytes') or 0)
        missing = [name for name in sorted(named) if not any(
            Path(entry['path']).name == name and entry.get('bytes')
            for entry in result.files)]
        if missing:
            result.problems.append(
                f'{item.label}: Gmsh did not create {names_text(missing)} '
                'or wrote it empty')
        expected = dict(answer.get('expected') or {})
        result.expected = expected
        found = dict(answer.get('found') or {})
        if item.verify == 'text' and verify and not missing:
            found = export_verify.text_census(path) or {}
            found['elements'] = found.get('elements')
        result.found = found
        if found.get('error'):
            result.problems.append(
                f'{item.label}: {without_class(found["error"])}')
        elif verify and not missing and item.verify != 'file':
            if item.kind == writers.SURFACE:
                # A surface writer stores the boundary: compare the surface
                # elements Gmsh reads back with those the model gave it.
                expected = dict(expected)
            result.problems += writers.compare(item.id, expected, found)
            result.verified = not result.problems
        elif item.verify == 'file':
            result.verified = not missing
        unusable = (answer.get('su2_check') or {}).get('problems') or ()
        if unusable:
            # DP-7812, DP-7813. The count is right and SU2 cannot use it.
            result.problems.append(f'{item.label}: ' + '; '.join(unusable))
            result.verified = False
        left_out = int(expected.get('ungrouped') or 0)
        if left_out and item.kind == writers.MESH and (
                item.id not in writers.WRITES_EVERY_CELL):
            # DP-7811. The count of the file agrees with what the writer was
            # given, and the writer was not given these.
            result.problems.append(
                f'{item.label}: {left_out} cells of the mesh are in no '
                'physical group and are not in the file. Put them in a '
                'group, or set Mesh.SaveAll to 1 in the Gmsh options')
            result.verified = False
        if item.kind == writers.SURFACE and facts.order > 1:
            result.notes.append(
                f'{item.label} stores a first order surface: the order '
                f'{facts.order} mesh was written as its corner elements')
        if len(result.files) > 1 and item.id == 'msh':
            result.notes.append(f'{len(result.files)} files were written, '
                                'one per partition')
        return result

    # -- OpenFOAM and Fluent --------------------------------------------- #

    #: Plan 48 GM4 (D1). The hidden copy OpenFOAM is built from: the one
    #: version ``gmshToFoam`` and the publisher read, ASCII, the physical
    #: groups as they are (SaveAll only when there are none to name the
    #: patches). It is written beside the work, never as the user's file.
    PUBLISHER_COPY = {'Mesh.MshFileVersion': 2.2, 'Mesh.Binary': 0.0,
                      'Mesh.SaveParametric': 0.0,
                      'Mesh.PartitionSplitMeshFiles': 0.0}

    def _msh_for_openfoam(self, directory: Path, facts, chosen=()) -> Path:
        from . import publish

        path = directory / ('session' + publish.PUBLISHER_COPY_SUFFIX)
        options = dict(self.PUBLISHER_COPY)
        options['Mesh.SaveAll'] = 0.0 if facts.physical_groups else 1.0
        # DP-6580: the session's model is in metres, the unit OpenFOAM reads,
        # so the copy is written as meshed.
        self._session_write(path, options, writers.writer('msh'), (path,),
                            chosen)
        if not path.is_file() or not path.stat().st_size:
            raise ExportRefused('Gmsh wrote no mesh to convert')
        return path

    def _publish_arguments(self, facts, chosen, extrusion) -> dict:
        """The conversions of a polyMesh write, as the publisher takes them."""
        from . import publish

        arguments: dict = {}
        if 'extrude_2d' in chosen:
            values = dict(extrusion or {})
            bounds = list(getattr(facts, 'bounds', ()) or ())
            extent = max((bounds[i + 3] - bounds[i] for i in range(3)),
                         default=0.0) if len(bounds) == 6 else 0.0
            values.setdefault('thickness', extent * 0.01 if extent else 0.01)
            arguments['extrusion'] = publish.SectionExtrusion(**values)
        if 'cyclic_patches' in chosen:
            arguments['periodic_pairs'] = [
                {'name': f'{pair["slave"]}_{pair["master"]}',
                 'masterSolverName': pair['master'],
                 'slaveSolverName': pair['slave'],
                 'transform': 'translation',
                 'translation': list(pair['translation']),
                 'matchTolerance': 1e-6}
                for pair in facts.periodic_pairs]
        # Plan 48 WG (DP-445, DP-4215): the build's declared empty/wedge pair.
        getter = getattr(self, '_session_getter', None)
        case_path = getattr(getter() if getter else None, 'case_path', None)
        if case_path is not None:
            from . import geometry_build
            roles = geometry_build.publish_roles(case_path)
            if roles['categories']:
                arguments['categories'] = roles['categories']
            if roles['declared']:
                arguments['declared'] = roles['declared']
        return arguments

    def _write_openfoam(self, item, destination: Path, facts, overwrite,
                        check_mesh=False, convert=(), extrusion=None
                        ) -> ExportResult:
        from foammesh.core.import_export import overwrite as replacement

        if destination.exists() and not destination.is_dir():
            raise ExportRefused(f'{destination} is a file; name a folder')
        there = destination.is_dir() and any(destination.iterdir())
        if there and not overwrite:
            raise ExportRefused(f'{destination} is not empty; choose another '
                                'folder or allow overwriting')
        session = self.session()
        case_path = getattr(session, 'case_path', None)
        protected = (case_path,) if case_path is not None else ()
        try:
            if there:
                replacement.require_replaceable(
                    destination, replacement.FOLDER, protected)
            # DP-7971. The case is made beside the folder and takes its place
            # when it is whole. The folder was emptied first, with the fields
            # and results a person had in it, and a Cancel left nothing.
            with Part(destination) as part:
                result = self._openfoam_beside(
                    part, item, facts, there, protected, convert, extrusion)
        except replacement.OverwriteRefused as error:
            raise ExportRefused(str(error)) from error
        except Exception as error:                           # noqa: BLE001
            raise _stopped(item, session, error,
                           (destination,) if there else ()) from error
        if check_mesh and result.files:
            outcome = run_check_mesh(destination, self._profile)
            result.extra['check_mesh'] = outcome
            if not outcome.get('ok'):
                result.problems.append('checkMesh: ' +
                                       str(outcome.get('summary')))
        return result

    def _openfoam_beside(self, part, item, facts, there, protected, convert,
                         extrusion) -> ExportResult:
        """Make the case in *part*, and put it in place when it is whole."""
        from . import publish

        session, destination = self.session(), part.path
        to_runtime = getattr(session, 'runtime_path', None)
        destination.mkdir()
        with tempfile.TemporaryDirectory(prefix='foammesh-gmsh-',
                                         dir=destination) as work:
            msh = self._msh_for_openfoam(Path(work), facts, convert)
            copy_info = {'version': 2.2, 'binary': False, 'hidden': True,
                         'name': msh.name, 'bytes': msh.stat().st_size}
            try:
                report = publish.publish(
                    msh, destination / 'constant' / 'polyMesh',
                    **self._publish_arguments(facts, convert, extrusion))
            except publish.PublishError as error:
                raise ExportRefused(str(error)) from error
        write_case_files(destination)
        result = ExportResult(writer=item.id, path=str(destination))
        result.extra['publisher_copy'] = copy_info
        expected_cells = sum(
            count for name, count in facts_family_counts(self.session())
            .items() if name in writers.VOLUME_FAMILIES)
        if 'extrude_2d' in convert:
            # the extrusion makes the cells: one layer of the section's cells
            expected_cells = sum(
                count for name, count in facts_family_counts(self.session())
                .items() if name in writers.SURFACE_FAMILIES)
        result.expected = {'cells': expected_cells}
        result.found = {'cells': report.cells, 'points': report.points,
                        'patches': list(report.patches),
                        'cells_by_type': dict(report.cells_by_type)}
        result.files = [{'path': str(destination / 'constant' / 'polyMesh' / name)}
                        for name in ('points', 'faces', 'owner', 'neighbour',
                                     'boundary')]
        result.bytes = sum((destination / 'constant' / 'polyMesh' / name
                            ).stat().st_size for name in
                           ('points', 'faces', 'owner', 'neighbour'))
        if expected_cells and report.cells != expected_cells:
            result.problems.append(
                f'{report.cells} cells in the polyMesh, {expected_cells} in '
                'the Gmsh mesh')
        result.verified = not result.problems
        result.notes += list(report.warnings)
        if full_disk(part.folder):
            raise OSError('the disk is full')
        _session_held(session)
        if result.problems and there:
            result.files, result.bytes = [], 0
            result.problems.append(f'{destination.name} is as it was before.')
        else:
            self._put_case(part, there, protected, result.notes)
        for key in ('path', 'files', 'problems', 'notes'):
            setattr(result, key, part.named(getattr(result, key),
                                            to_runtime))
        return result

    @staticmethod
    def _put_case(part, there, protected, said) -> None:
        """The case in *part* takes the place of the folder that is there;
        what a person has in that one beside the mesh goes with it."""
        from foammesh.core.import_export import overwrite as replacement

        final = part.target
        with replacement.replacing(
                final, replacement.FOLDER, overwrite=there,
                protected=protected, said=said):
            if final.is_dir():
                final.rmdir()                                 # it is empty
            replace_retrying(part.path, final)

    def _write_fluent(self, item, destination: Path, facts,
                      overwrite, convert=(), extrusion=None) -> ExportResult:
        path = self._named(item, destination)
        if path.exists() and not overwrite:
            raise ExportRefused(f'{path} already exists')
        _refuse_protected([path])
        session = self.session()
        from foammesh.support import temp_folders
        with tempfile.TemporaryDirectory(
                prefix='fluent-', dir=temp_folders.session_folder()) as work:
            case = Path(work) / 'case'
            self._write_openfoam(writers.writer('openfoam'), case, facts,
                                 False, convert=convert, extrusion=extrusion)
            outcome = run_foam_utility(case, 'foamMeshToFluent', self._profile)
            produced = case / 'fluentInterface' / f'{case.name}.msh'
            if not outcome['ok'] or not produced.is_file():
                raise ExportRefused('foamMeshToFluent failed: ' +
                                    outcome.get('tail', ''))
            from foammesh.core.import_export.fluent_zones import (
                FluentZonesError, write_boundary_types, write_cell_zones)
            try:                                             # DP-7845
                write_boundary_types(produced, self._purposes)   # DP-9078
                notes = write_cell_zones(
                    produced, case / 'constant' / 'polyMesh',
                    self._kinds)
            except (OSError, ValueError, FluentZonesError) as error:
                raise ExportRefused(
                    'the volumes could not be written into the Fluent file: '
                    f'{error}') from error
            with whole(path) as part:                        # DP-7971
                shutil.copy2(produced, part.path)
                _session_held(session)
        result = ExportResult(writer=item.id, path=str(path),
                              bytes=path.stat().st_size,
                              files=[{'path': str(path),
                                      'bytes': path.stat().st_size}])
        result.notes += notes
        result.verified = result.bytes > 0
        return result

    # -- the options file ------------------------------------------------- #

    @staticmethod
    def write_options_file(path, writer_id: str, options: dict) -> Path:
        """Save the options of one export as a Gmsh ``.opt`` file (F-15)."""
        if writers.retired(writer_id):
            raise ExportRefused(writers.retired(writer_id))
        values = writers.option_values(writer_id, options)
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        catalogue.write_opt_file(target, values)
        return target


def _measured_together(parts: list) -> dict:
    """The sizes of the files of one write as those of one mesh."""
    some = [part.get('measured') or {} for part in parts]
    if not all(some):
        return {}
    cells, areas = {}, {}
    for one in some:
        for kind, held in (one.get('cells') or {}).items():
            cells[kind] = [a + b for a, b in zip(
                held, cells.get(kind, (0., 0)))]
        for name, area in (one.get('areas') or {}).items():
            areas[name] = areas.get(name, 0.) + area
    least = [one['least'] for one in some if one.get('least') is not None]
    return {'cells': cells, 'areas': areas,
            'least': min(least) if least else None}


def _together(parts: list) -> dict:
    """One census of the files of one write (DP-7816: one per partition)."""
    if len(parts) == 1 or any(part.get('error') for part in parts):
        return next((part for part in parts if part.get('error')), parts[0])
    total = dict(parts[0], by_type={}, nodes=0, elements=0, surface_elements=0,
                 measured=_measured_together(parts))
    for part in parts:
        for name in ('nodes', 'elements', 'surface_elements'):
            total[name] += int(part.get(name) or 0)
        for element_type, count in (part.get('by_type') or {}).items():
            total['by_type'][element_type] = (
                total['by_type'].get(element_type, 0) + int(count))
    total['groups'] = sorted({name for part in parts
                              for name in part.get('groups') or ()})
    return total


def read_back(path, read_options=None, profile=None) -> dict:
    """Count what Gmsh reads from *path*, in a process started for the purpose."""
    import json
    from resources import resource

    if profile is None:
        from .launch_profiles import configured_profiles
        profile = configured_profiles({})[0]
    script = profile.translate_host_path(
        Path(resource.file('gmsh/readback_v1.py')).resolve())
    argv = (*profile._wsl_prefix(), profile.python, '-u', script,
            profile.translate_host_path(path),
            json.dumps(dict(read_options or {})))
    try:
        # Plan 45: no console window from a console-less build.
        done = subprocess.run(argv, capture_output=True, text=True,
                              timeout=600, stdin=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.TimeoutExpired) as error:
        return {'error': f'the read-back could not run: {error}'}
    for line in reversed((done.stdout or '').splitlines()):
        line = line.strip()
        if line.startswith('{'):
            try:
                return json.loads(line)
            except ValueError:
                break
    return {'error': 'the read-back printed no census: ' +
            ((done.stderr or done.stdout or '').strip()[-200:])}


def facts_family_counts(session) -> dict:
    return dict(session.export_facts().get('family_counts') or {})


# DP-7493. OpenFOAM prints 6 digits a coordinate unless it is told more.
_CONTROL_DICT = '''FoamFile
{
    format      ascii;
    class       dictionary;
    object      controlDict;
}
application     checkMesh;
startFrom       startTime;
startTime       0;
stopAt          endTime;
endTime         1;
deltaT          1;
writeControl    timeStep;
writeInterval   1;
writePrecision  16;
'''

_FV_SCHEMES = '''FoamFile
{
    format      ascii;
    class       dictionary;
    object      fvSchemes;
}
ddtSchemes { default steadyState; }
gradSchemes { default Gauss linear; }
divSchemes { default none; }
laplacianSchemes { default Gauss linear corrected; }
interpolationSchemes { default linear; }
snGradSchemes { default corrected; }
'''

_FV_SOLUTION = '''FoamFile
{
    format      ascii;
    class       dictionary;
    object      fvSolution;
}
solvers {}
'''


def write_case_files(case: Path) -> None:
    """The three system files an OpenFOAM utility needs to open the case."""
    system = case / 'system'
    system.mkdir(parents=True, exist_ok=True)
    for name, text in (('controlDict', _CONTROL_DICT),
                       ('fvSchemes', _FV_SCHEMES),
                       ('fvSolution', _FV_SOLUTION)):
        file = system / name
        if not file.exists():
            file.write_text(text, encoding='utf-8')


def run_foam_utility(case: Path, utility: str, profile=None, *,
                     arguments: str = '', timeout: float = 600.0) -> dict:
    """Run one OpenFOAM utility on *case* in the WSL runtime."""
    if profile is None:
        from .launch_profiles import configured_profiles
        profile = configured_profiles({})[0]
    runtime_case = profile.translate_host_path(case)
    # Plan 56. The bashrc the solver environment names, not a fixed path.
    from foammesh.core import solver_environment
    bashrc = solver_environment.resolve().bashrc
    from foammesh.core.openfoam_runtime import fluent_pipe
    run = (fluent_pipe.command_line(Path(case).name)                 # DP-8985
           if utility == fluent_pipe.UTILITY and not arguments
           else f'{utility} {arguments}')
    script = (f'source {shlex.quote(bashrc)} >/dev/null 2>&1; '
              f'cd {shlex.quote(runtime_case)} && {run}')
    argv = (*profile._wsl_prefix(), 'bash', '-c', script)
    try:
        # Plan 45: no console window from a console-less build.
        done = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.TimeoutExpired) as error:
        return {'ok': False, 'tail': str(error), 'returncode': None}
    output = (done.stdout or '') + (done.stderr or '')
    return {'ok': done.returncode == 0, 'returncode': done.returncode,
            'tail': '\n'.join(output.strip().splitlines()[-12:]),
            'output': output}


def run_check_mesh(case: Path, profile=None) -> dict:
    outcome = run_foam_utility(case, 'checkMesh', profile)
    output = outcome.get('output', '')
    ok = outcome['ok'] and 'Mesh OK' in output
    failed = [line.strip() for line in output.splitlines()
              if line.strip().startswith('***')]
    return {'ok': ok, 'summary': 'Mesh OK' if ok else (
        '; '.join(failed) or outcome.get('tail', '')), 'tail': outcome['tail']}
