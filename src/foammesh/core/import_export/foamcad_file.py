"""Reading a FoamCAD model (``.foamcad``): the container, the ``FoamMesh/``
section inside it, and every check made before a case is touched.

A ``.foamcad`` is FoamCAD's own document. FoamCAD saves, inside it, a section
written for FoamMesh: ``FoamMesh/handoff.json`` (the surfaces, bodies, pairs
and set-up data, by name and id) and the geometry for each meshing route.
FoamMesh reads that section and nothing else; FoamCAD's ``Document.xml`` and
feature shapes are never opened.

The container (all integers little-endian)::

    offset  size  field
    0       8     magic       b"FOAMCAD\\0"
    8       2     container   1
    10      2     flags       bit 0: the inner zip holds a FoamMesh/ section
    12      4     keyId       which content key
    16      12    nonce
    28      n     AES-256-GCM ciphertext of the inner zip
    28+n    16    GCM tag; the 28 header bytes are the associated data

A file that starts with ``PK`` is a ``.foamcad`` from before the container: a
plain zip, read the same way without decrypting.

:func:`open_foamcad` either returns a :class:`FoamCadPackage` whose every file
has been checked against its SHA-256, or raises :class:`FoamCadRefusal` with
one stable ``code`` and a sentence for the person. It writes nothing, so a
refused file leaves the case exactly as it was.

The content is treated as untrusted: FoamCAD and FoamMesh are open source, so
the key can be recovered from either and a file can be forged. Every name,
id and reference is checked here before anything is applied.

No Qt, and nothing from FoamCAD, is imported here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import struct
import zipfile

from foammesh.core.quantities import names_text

SUFFIX = '.foamcad'
MAGIC = b'FOAMCAD\0'
CONTAINER_VERSION = 1
FLAG_HAS_FOAMMESH = 0x0001
KEY_KIND = 'foamcad'

SECTION = 'FoamMesh/'
HANDOFF_ENTRY = SECTION + 'handoff.json'
SCHEMA_ID = 'foamcad-handoff'
SCHEMA_VERSION = 1

_HEADER = struct.Struct('<8sHHI12s')
HEADER_BYTES = _HEADER.size          # 28
TAG_BYTES = 16
_ZIP_MAGIC = b'PK'

_SCHEMA_FILE = Path(__file__).with_name('foamcad_handoff.schema.json')

NOT_FOAMCAD = 'This is not a FoamCAD model (.foamcad).'
DAMAGED = ('This .foamcad is damaged or was changed outside FoamCAD, so it '
           'was not opened.')
NO_SECTION = ('This .foamcad has nothing for FoamMesh in it. Open it in '
              'FoamCAD, name the surfaces and save it again.')


class FoamCadRefusal(Exception):
    """A ``.foamcad`` FoamMesh will not load.

    ``code`` is stable for callers and tests, ``message`` is for a person, and
    ``ids`` names what the refusal is about (surface ids, file names, paths
    inside ``handoff.json``).
    """

    def __init__(self, code: str, message: str, ids=()):
        super().__init__(message)
        self.code = code
        self.message = message
        self.ids = [str(item) for item in ids]


# --------------------------------------------------------------------------- #
# The container
# --------------------------------------------------------------------------- #

def _default_keys() -> dict[int, bytes]:
    from foammesh.support.content_keys import content_keys
    return content_keys(KEY_KIND)


def is_foamcad_file(path) -> bool:
    """True when *path* starts like a ``.foamcad``, old or new."""
    try:
        with open(path, 'rb') as stream:
            first = stream.read(8)
    except OSError:
        return False
    return first == MAGIC or first[:2] == _ZIP_MAGIC


def _inner_zip(data: bytes, keys) -> tuple[bytes, bool, int]:
    """``(inner zip bytes, encrypted, flags)`` of a file's bytes."""
    if data[:8] != MAGIC:
        if data[:2] == _ZIP_MAGIC:
            return data, False, 0
        raise FoamCadRefusal('not_foamcad', NOT_FOAMCAD)
    if len(data) < HEADER_BYTES:
        raise FoamCadRefusal('damaged', DAMAGED)
    _magic, version, flags, key_id, nonce = _HEADER.unpack(data[:HEADER_BYTES])
    if version != CONTAINER_VERSION:
        raise FoamCadRefusal(
            'unsupported_container',
            f'This .foamcad was written in container version {version}; this '
            f'FoamMesh reads version {CONTAINER_VERSION}. Update FoamMesh to '
            'open it.')
    table = dict(keys) if keys is not None else _default_keys()
    if key_id not in table:
        raise FoamCadRefusal(
            'unknown_key',
            f'This .foamcad was written with content key {key_id}, which this '
            'FoamMesh does not have. Update FoamMesh to open it.')
    if len(data) < HEADER_BYTES + TAG_BYTES:
        raise FoamCadRefusal('damaged', DAMAGED)
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        plain = AESGCM(table[key_id]).decrypt(
            nonce, data[HEADER_BYTES:], data[:HEADER_BYTES])
    except InvalidTag as error:
        raise FoamCadRefusal('damaged', DAMAGED) from error
    return plain, True, flags


def _safe_relative(name: str) -> str:
    """*name* as a clean path under ``FoamMesh/``, or a refusal."""
    text = str(name)
    parts = PurePosixPath(text).parts
    if (not text or '\\' in text or ':' in text or text.startswith('/')
            or any(part in ('', '.', '..') for part in parts)):
        raise FoamCadRefusal(
            'schema', f'The .foamcad names a file FoamMesh will not read: '
                      f'{text!r}.', [text])
    return '/'.join(parts)


# --------------------------------------------------------------------------- #
# The JSON Schema check
# --------------------------------------------------------------------------- #
#
# FoamCAD's schema (draft 2020-12) is kept beside this module as
# foamcad_handoff.schema.json, the same text FoamCAD's writer is tested
# against. FoamMesh ships no JSON Schema library, so the keywords that file
# uses are checked here. A keyword this checker does not know is an error, so
# a schema change cannot pass unchecked (a unit test loads the schema).

_ANNOTATIONS = frozenset({'$schema', '$id', 'title', 'description', '$defs',
                          '$comment'})
_KEYWORDS = frozenset({
    'type', 'const', 'enum', 'required', 'properties',
    'additionalProperties', 'propertyNames', 'pattern', 'items', 'minItems',
    'maxItems', 'minimum', 'oneOf', 'not', '$ref'})


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_type(value, name: str) -> bool:
    if name == 'object':
        return isinstance(value, dict)
    if name == 'array':
        return isinstance(value, list)
    if name == 'string':
        return isinstance(value, str)
    if name == 'number':
        return _is_number(value)
    if name == 'integer':
        return _is_number(value) and float(value).is_integer()
    if name == 'boolean':
        return isinstance(value, bool)
    if name == 'null':
        return value is None
    raise ValueError(f'unknown JSON Schema type {name!r}')


def _same(value, expected) -> bool:
    """JSON equality: ``1`` is not ``true``."""
    if isinstance(value, bool) or isinstance(expected, bool):
        return type(value) is type(expected) and value == expected
    return value == expected


def _check(value, schema: dict, root: dict, path: str, errors: list) -> None:
    unknown = set(schema) - _KEYWORDS - _ANNOTATIONS
    if unknown:
        raise ValueError(
            f'the hand-off schema uses keywords this FoamMesh does not '
            f'check: {sorted(unknown)}')
    if '$ref' in schema:
        target = root
        reference = schema['$ref']
        if not reference.startswith('#/'):
            raise ValueError(f'unsupported $ref {reference!r}')
        for part in reference[2:].split('/'):
            target = target[part]
        _check(value, target, root, path, errors)
    if 'type' in schema:
        names = schema['type']
        names = [names] if isinstance(names, str) else list(names)
        if not any(_is_type(value, name) for name in names):
            errors.append(f'{path}: is not {" or ".join(names)}')
            return
    if 'const' in schema and not _same(value, schema['const']):
        errors.append(f'{path}: is not {json.dumps(schema["const"])}')
    if 'enum' in schema and not any(_same(value, item)
                                    for item in schema['enum']):
        errors.append(f'{path}: {json.dumps(value)} is not one of the '
                      'values allowed')
    if 'not' in schema:
        inner: list = []
        _check(value, schema['not'], root, path, inner)
        if not inner:
            errors.append(f'{path}: is not allowed here')
    if 'oneOf' in schema:
        matched = 0
        for option in schema['oneOf']:
            inner = []
            _check(value, option, root, path, inner)
            matched += not inner
        if matched != 1:
            errors.append(f'{path}: does not have the shape expected')
    if isinstance(value, str) and 'pattern' in schema:
        if re.search(schema['pattern'], value) is None:
            errors.append(f'{path}: {value!r} is not written as expected')
    if _is_number(value) and 'minimum' in schema:
        if value < schema['minimum']:
            errors.append(f'{path}: is below {schema["minimum"]}')
    if isinstance(value, list):
        if 'minItems' in schema and len(value) < schema['minItems']:
            errors.append(f'{path}: has fewer than {schema["minItems"]} items')
        if 'maxItems' in schema and len(value) > schema['maxItems']:
            errors.append(f'{path}: has more than {schema["maxItems"]} items')
        if 'items' in schema:
            for index, item in enumerate(value):
                _check(item, schema['items'], root, f'{path}[{index}]', errors)
    if isinstance(value, dict):
        for name in schema.get('required', ()):
            if name not in value:
                errors.append(f'{path}: has no {name!r}')
        properties = schema.get('properties', {})
        for name, item in value.items():
            if name in properties:
                _check(item, properties[name], root, f'{path}.{name}', errors)
            elif 'additionalProperties' in schema:
                extra = schema['additionalProperties']
                if extra is False:
                    errors.append(f'{path}: {name!r} is not allowed here')
                elif isinstance(extra, dict):
                    _check(item, extra, root, f'{path}.{name}', errors)
        if 'propertyNames' in schema:
            for name in value:
                _check(name, schema['propertyNames'], root,
                       f'{path}.{name}', errors)


def handoff_schema() -> dict:
    """FoamCAD's hand-off schema, as kept beside this module."""
    return json.loads(_SCHEMA_FILE.read_text(encoding='utf-8'))


def schema_errors(handoff, schema: dict | None = None) -> list[str]:
    """What *handoff* breaks in the hand-off schema, one line per place."""
    schema = handoff_schema() if schema is None else schema
    errors: list[str] = []
    _check(handoff, schema, schema, 'handoff', errors)
    return errors


# --------------------------------------------------------------------------- #
# The consistency checks
# --------------------------------------------------------------------------- #

def _rows(handoff: dict, key: str) -> list[dict]:
    return [row for row in handoff.get(key) or () if isinstance(row, dict)]


def _geometry_files(handoff: dict) -> dict[str, str]:
    """``{file under FoamMesh/: sha256}`` for every file the section lists."""
    listed: dict[str, str] = {}
    for entry in _rows(handoff, 'geometry'):
        if isinstance(entry.get('file'), str):
            name = _safe_relative(entry['file'])
            if not isinstance(entry.get('sha256'), str):
                raise FoamCadRefusal(
                    'checksum', f'The .foamcad gives no checksum for {name}.',
                    [name])
            listed[name] = entry['sha256']
        by_file = entry.get('sha256ByFile')
        if isinstance(by_file, dict):
            folder = _safe_relative(str(entry.get('directory') or '').rstrip('/')
                                    or 'surfaces')
            for stem, digest in by_file.items():
                listed[_safe_relative(f'{folder}/{stem}')] = digest
    return listed


def _has_geometry(handoff: dict, role: str, fmt: str) -> bool:
    return any(entry.get('role') == role and entry.get('format') == fmt
               for entry in _rows(handoff, 'geometry'))


def _refuse_failed_validation(handoff: dict) -> None:
    validation = handoff.get('validation') or {}
    if validation.get('status') != 'failed':
        return
    blocking = [row for row in validation.get('findings') or ()
                if row.get('severity') == 'blocking']
    shown = blocking or list(validation.get('findings') or ())
    lines = '\n'.join(f'- {row.get("message")}' for row in shown)
    ids = [item for row in shown for item in row.get('ids') or ()]
    raise FoamCadRefusal(
        'validation_failed',
        'FoamCAD found problems in this model, so FoamMesh did not load it. '
        'Fix them in FoamCAD and save it again.'
        + (f'\n{lines}' if lines else ''), ids)


def _refuse_duplicates(handoff: dict) -> None:
    seen: dict[str, str] = {}
    twice: list[str] = []
    for key in ('bodies', 'surfaces', 'pairs'):
        for row in _rows(handoff, key):
            identity = row.get('id')
            if not isinstance(identity, str):
                continue
            if identity in seen and identity not in twice:
                twice.append(identity)
            seen[identity] = key
    if twice:
        raise FoamCadRefusal(
            'duplicate_id',
            'The .foamcad uses the same id twice: ' + names_text(twice) + '.',
            twice)
    for key, what in (('surfaces', 'surface'), ('bodies', 'body')):
        names: dict[str, str] = {}
        clash: list[str] = []
        for row in _rows(handoff, key):
            name = row.get('name')
            if name in names and name not in clash:
                clash.append(name)
            names[name] = row.get('id')
        if clash:
            raise FoamCadRefusal(
                'duplicate_id',
                f'The .foamcad gives two {what} entries the same name: '
                + names_text(str(name) for name in clash) + '.', clash)
    faces: dict[int, str] = {}
    for row in _rows(handoff, 'surfaces'):
        for face in ((row.get('in') or {}).get('brep') or {}).get('faces') or ():
            index = face.get('index')
            if index in faces:
                raise FoamCadRefusal(
                    'duplicate_id',
                    f'The .foamcad lists face {index} of the model under two '
                    f'surfaces: {faces[index]} and {row.get("name")}.',
                    [faces[index], row.get('name')])
            faces[index] = row.get('name')


def _refuse_missing_surfaces(handoff: dict, listed: dict[str, str]) -> None:
    surfaces = _rows(handoff, 'surfaces')
    wanted = []
    if _has_geometry(handoff, 'gmsh', 'brep'):
        wanted.append(('brep', 'the CAD geometry'))
    if _has_geometry(handoff, 'snappy', 'stl'):
        wanted.append(('stl', 'the surface files'))
    for key, what in wanted:
        absent = []
        for row in surfaces:
            record = (row.get('in') or {}).get(key)
            if not isinstance(record, dict):
                absent.append(row)
            elif key == 'brep' and not record.get('faces'):
                absent.append(row)
            elif key == 'stl' and not any(
                    PurePosixPath(name).name == record.get('file')
                    or name == record.get('file') for name in listed):
                absent.append(row)
        if absent:
            names = names_text(str(row.get('name')) for row in absent)
            raise FoamCadRefusal(
                'missing_surface',
                f'These surfaces are not in {what} of the .foamcad: {names}. '
                'Save the model again in FoamCAD.',
                [row.get('id') for row in absent])


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _refuse_unknown_references(handoff: dict) -> None:
    surfaces = {row.get('id') for row in _rows(handoff, 'surfaces')}
    bodies = {row.get('id') for row in _rows(handoff, 'bodies')}
    unknown: list[str] = []

    def surface(identity, where):
        if identity is not None and identity not in surfaces:
            unknown.append(f'{where}: {identity}')

    def body(identity, where):
        if identity is not None and identity not in bodies:
            unknown.append(f'{where}: {identity}')

    for row in _rows(handoff, 'pairs'):
        name = row.get('name') or row.get('id')
        surface(row.get('sideA'), f'pair {name}')
        surface(row.get('sideB'), f'pair {name}')
        for key in ('regionA', 'regionB', 'zone'):
            body(row.get(key), f'pair {name}')
    for row in _rows(handoff, 'bodies'):
        for identity in row.get('boundarySurfaces') or ():
            surface(identity, f'body {row.get("name")}')
    for row in _rows(handoff, 'surfaces'):
        body(row.get('body'), f'surface {row.get("name")}')
    # The set-up block names surfaces and bodies by id wherever it names one.
    for text in _strings(handoff.get('setup')):
        if text.startswith('surfreg_'):
            surface(text, 'set-up data')
        elif text.startswith('volreg_'):
            body(text, 'set-up data')
    if unknown:
        raise FoamCadRefusal(
            'unknown_surface',
            'The .foamcad refers to a surface or body it does not describe ('
            + '; '.join(unknown) + '). Save the model again in FoamCAD.',
            [item.rsplit(': ', 1)[-1] for item in unknown])


# --------------------------------------------------------------------------- #
# The package
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class FoamCadPackage:
    """A ``.foamcad`` that passed every check: its hand-off and its files."""

    path: Path
    handoff: dict
    #: False for a plain-zip file from before the container.
    encrypted: bool = True
    _files: dict = field(default_factory=dict, repr=False, compare=False)

    def names(self) -> list[str]:
        """Every checked file of the section, relative to ``FoamMesh/``."""
        return sorted(self._files)

    def read(self, rel: str) -> bytes:
        """The bytes of *rel* (relative to ``FoamMesh/``), already checked
        against the SHA-256 the hand-off gives."""
        # Only the files the hand-off lists are held, under clean names, so
        # any other name (one that leaves the section included) is not here.
        name = str(rel)
        if name not in self._files:
            raise KeyError(rel)
        return self._files[name]

    def extract(self, dest) -> dict[str, Path]:
        """Write every file of the section, decrypted, under *dest*.

        Returns ``{name relative to FoamMesh/: path written}``; the hand-off
        itself is written as ``handoff.json``.
        """
        dest = Path(dest)
        written: dict[str, Path] = {}
        payload = dict(self._files)
        payload['handoff.json'] = json.dumps(
            self.handoff, indent=1, ensure_ascii=False).encode('utf-8')
        for name, data in sorted(payload.items()):
            target = dest.joinpath(*PurePosixPath(name).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            written[name] = target
        return written

    def geometry(self, role: str, fmt: str | None = None) -> dict | None:
        """The ``geometry[]`` entry for *role* (and *fmt*), lowest priority
        number first."""
        found = [entry for entry in _rows(self.handoff, 'geometry')
                 if entry.get('role') == role
                 and (fmt is None or entry.get('format') == fmt)]
        found.sort(key=lambda entry: entry.get('priority') or 0)
        return found[0] if found else None

    def warnings(self) -> list[dict]:
        """FoamCAD's own findings on a file it still let through."""
        return list((self.handoff.get('validation') or {}).get('findings') or ())


def open_foamcad(path, *, keys=None) -> FoamCadPackage:
    """Open and check the ``.foamcad`` at *path*.

    Raises :class:`FoamCadRefusal`; never writes anything. *keys* replaces the
    built-in key table (``{key id: 32-byte key}``), for tests.
    """
    path = Path(path)
    try:
        data = path.read_bytes()
    except OSError as error:
        raise FoamCadRefusal(
            'not_foamcad', f'{path.name} could not be read: {error}.') from error
    inner, encrypted, flags = _inner_zip(data, keys)
    try:
        archive = zipfile.ZipFile(io.BytesIO(inner))
    except zipfile.BadZipFile as error:
        raise FoamCadRefusal('damaged', DAMAGED) from error
    with archive:
        members = set(archive.namelist())
        if HANDOFF_ENTRY not in members:
            raise FoamCadRefusal('no_section', NO_SECTION)
        try:
            handoff = json.loads(archive.read(HANDOFF_ENTRY).decode('utf-8'))
        except (ValueError, UnicodeDecodeError, zipfile.BadZipFile) as error:
            raise FoamCadRefusal(
                'schema', 'The FoamMesh section of this .foamcad cannot be '
                          'read. Save the model again in FoamCAD.') from error
        if not isinstance(handoff, dict) or handoff.get('schema') != SCHEMA_ID:
            raise FoamCadRefusal(
                'schema', 'The FoamMesh section of this .foamcad is not a '
                          'FoamCAD hand-off. Save the model again in FoamCAD.',
                ['handoff.schema'])
        version = handoff.get('schemaVersion')
        if isinstance(version, bool) or version != SCHEMA_VERSION:
            raise FoamCadRefusal(
                'schema',
                f'This .foamcad was written in hand-off version {version}; '
                f'this FoamMesh reads version {SCHEMA_VERSION}. Update '
                'FoamMesh to open it.', ['handoff.schemaVersion'])
        errors = schema_errors(handoff)
        if errors:
            shown = errors[:12]
            more = len(errors) - len(shown)
            raise FoamCadRefusal(
                'schema',
                'The FoamMesh section of this .foamcad is not written as '
                'FoamMesh expects:\n' + '\n'.join(f'- {line}' for line in shown)
                + (f'\n- and {more} more' if more else ''),
                [line.split(':', 1)[0] for line in errors])
        _refuse_failed_validation(handoff)

        listed = _geometry_files(handoff)
        files: dict[str, bytes] = {}
        absent, changed = [], []
        for name, digest in sorted(listed.items()):
            entry = SECTION + name
            if entry not in members:
                absent.append(name)
                continue
            try:
                content = archive.read(entry)
            except (zipfile.BadZipFile, OSError, ValueError) as error:
                raise FoamCadRefusal('damaged', DAMAGED) from error
            if hashlib.sha256(content).hexdigest() != digest:
                changed.append(name)
                continue
            files[name] = content
        if absent or changed:
            parts = []
            if absent:
                parts.append('missing: ' + names_text(absent))
            if changed:
                parts.append('changed: ' + names_text(changed))
            raise FoamCadRefusal(
                'checksum',
                'The geometry in this .foamcad does not match what FoamCAD '
                'recorded (' + '; '.join(parts) + '). Save the model again in '
                'FoamCAD.', absent + changed)
        for entry in _rows(handoff, 'geometry'):
            size = entry.get('bytes')
            name = entry.get('file')
            if (isinstance(size, int) and isinstance(name, str)
                    and len(files[_safe_relative(name)]) != size):
                raise FoamCadRefusal(
                    'checksum',
                    f'{name} in this .foamcad is not the size FoamCAD '
                    'recorded. Save the model again in FoamCAD.', [name])
    _refuse_duplicates(handoff)
    _refuse_missing_surfaces(handoff, listed)
    _refuse_unknown_references(handoff)
    if not _has_geometry(handoff, 'gmsh', 'brep') and not _has_geometry(
            handoff, 'gmsh', 'step') and not _has_geometry(
            handoff, 'snappy', 'stl'):
        raise FoamCadRefusal('no_section', NO_SECTION)
    return FoamCadPackage(path=path, handoff=handoff, encrypted=encrypted,
                          _files=files)


__all__ = ['SUFFIX', 'MAGIC', 'CONTAINER_VERSION', 'FLAG_HAS_FOAMMESH',
           'SCHEMA_ID', 'SCHEMA_VERSION', 'FoamCadRefusal', 'FoamCadPackage',
           'open_foamcad', 'is_foamcad_file', 'handoff_schema',
           'schema_errors']
