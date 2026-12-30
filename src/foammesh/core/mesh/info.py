"""Structured, read-only OpenFOAM ``polyMesh`` inspection.

The parser intentionally reports unknown values as ``None`` plus warnings.  It
never invents zero counts for binary or unfamiliar files, and it does not need
an OpenFOAM process, making it suitable for the GUI, API, and CLI.
"""
from __future__ import annotations

import csv
import gzip
import io
import json
import os
import re
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from foammesh.core.case import classify_case, fingerprint_poly_mesh
from foammesh.support.foam_word import WORD
from foammesh.support.stoppable_read import go_on


_UNIT_SCALE = {'m': 1.0, 'cm': 100.0, 'mm': 1000.0, 'um': 1_000_000.0}
_NUMBER = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'


@dataclass(frozen=True)
class FoamFileMetadata:
    name: str
    format: str | None = None
    file_class: str | None = None
    location: str | None = None
    object_name: str | None = None
    compression: str = 'none'


@dataclass(frozen=True)
class MeshBounds:
    minimum: tuple[float, float, float]
    maximum: tuple[float, float, float]
    span: tuple[float, float, float]
    unit: str = 'm'


@dataclass(frozen=True)
class BoundaryPatch:
    name: str
    patch_type: str | None
    face_count: int | None
    start_face: int | None


@dataclass(frozen=True)
class MeshZone:
    name: str
    kind: str
    size: int | None


@dataclass(frozen=True)
class MeshInfo:
    case_path: Path
    poly_mesh_path: Path
    files: tuple[str, ...]
    total_bytes: int
    fingerprint: str
    points: int | None = None
    faces: int | None = None
    internal_faces: int | None = None
    cells: int | None = None
    bounds: MeshBounds | None = None
    patches: tuple[BoundaryPatch, ...] = ()
    zones: tuple[MeshZone, ...] = ()
    file_metadata: tuple[FoamFileMetadata, ...] = ()
    mesh_location: str = 'constant/polyMesh'
    mesh_time: str = 'constant'
    display_unit: str = 'm'
    last_quality: dict[str, Any] | None = None
    warnings: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'MeshInfo':
        """Rehydrate the transport DTO for desktop rendering only."""
        counts = data.get('counts') or {}
        bounds = data.get('bounds')
        return cls(
            case_path=Path(data['case_path']), poly_mesh_path=Path(data['poly_mesh_path']),
            files=tuple(data.get('files', ())), total_bytes=int(data.get('total_bytes', 0)),
            fingerprint=str(data.get('fingerprint', '')),
            points=counts.get('points'), faces=counts.get('faces'),
            internal_faces=counts.get('internal_faces'), cells=counts.get('cells'),
            bounds=MeshBounds(**bounds) if bounds else None,
            patches=tuple(BoundaryPatch(**item) for item in data.get('patches', ())),
            zones=tuple(MeshZone(**item) for item in data.get('zones', ())),
            file_metadata=tuple(FoamFileMetadata(**item) for item in data.get('file_metadata', ())),
            mesh_location=str(data.get('mesh_location', 'constant/polyMesh')),
            mesh_time=str(data.get('mesh_time', 'constant')),
            display_unit=str(data.get('display_unit', 'm')),
            last_quality=data.get('last_quality'), warnings=tuple(data.get('warnings', ())),
        )

    @property
    def is_file(self) -> bool:
        """Whether the mesh is the one file Gmsh wrote, and no polyMesh."""
        return Path(self.poly_mesh_path or '').suffix.lower() == '.msh'

    @property
    def boundary_patches(self) -> tuple[str, ...]:
        """Compatibility view used by existing shell and API callers."""
        return tuple(patch.name for patch in self.patches)

    def to_dict(self) -> dict[str, Any]:
        return {
            'case_path': str(self.case_path),
            'poly_mesh_path': str(self.poly_mesh_path),
            'mesh_location': self.mesh_location,
            'mesh_time': self.mesh_time,
            'files': list(self.files),
            'total_bytes': self.total_bytes,
            'fingerprint': self.fingerprint,
            'counts': {
                'points': self.points, 'faces': self.faces,
                'internal_faces': self.internal_faces, 'cells': self.cells,
                'boundary_patches': len(self.patches),
            },
            'bounds': asdict(self.bounds) if self.bounds else None,
            'patches': [asdict(item) for item in self.patches],
            'boundary_patches': list(self.boundary_patches),
            'zones': [asdict(item) for item in self.zones],
            'file_metadata': [asdict(item) for item in self.file_metadata],
            'display_unit': self.display_unit,
            'last_quality': self.last_quality,
            'warnings': list(self.warnings),
        }

    def to_text(self) -> str:
        def value(item):
            return 'unknown' if item is None else f'{item:,}'
        lines = [
            (f'Mesh file: {self.poly_mesh_path}' if self.is_file
             else f'polyMesh: {self.poly_mesh_path}'),
            (f'Location: {self.mesh_location}' if self.is_file
             else f'Location/time: {self.mesh_location} ({self.mesh_time})'),
            (f'Points: {value(self.points)}  Faces: {value(self.faces)}  '
             f'Internal faces: {value(self.internal_faces)}  Cells: {value(self.cells)}'),
            f'Size: {self.total_bytes:,} bytes',
            f'Fingerprint: {self.fingerprint}',
        ]
        if self.bounds:
            lines.append(
                f'Bounds ({self.bounds.unit}): min={self.bounds.minimum} '
                f'max={self.bounds.maximum} span={self.bounds.span}')
        lines.append('Patches: ' + (', '.join(self.boundary_patches) or 'none'))
        if self.zones:
            lines.append('Zones: ' + ', '.join(f'{z.name} ({z.kind})' for z in self.zones))
        if self.last_quality:
            from foammesh.core.quality.level import level_word
            stale = ('out of date' if self.last_quality.get('stale')
                     else level_word(self.last_quality.get('level'))
                     if self.last_quality.get('level')
                     else self.last_quality.get('severity', 'unknown'))
            lines.append(f'Last Mesh check: {stale} at {self.last_quality.get("checked_at", "unknown")}')
        if self.warnings:
            lines.append('Warnings: ' + '; '.join(self.warnings))
        return '\n'.join(lines)

    def to_csv(self) -> str:
        output = io.StringIO(newline='')
        writer = csv.writer(output)
        writer.writerow(('section', 'name', 'type', 'count', 'start', 'value'))
        for name, count in (
                ('points', self.points), ('faces', self.faces),
                ('internal_faces', self.internal_faces), ('cells', self.cells)):
            writer.writerow(('counts', name, '', count if count is not None else '', '', ''))
        if self.bounds:
            for name, vector in (
                    ('minimum', self.bounds.minimum), ('maximum', self.bounds.maximum),
                    ('span', self.bounds.span)):
                writer.writerow(('bounds', name, self.bounds.unit, '', '', ' '.join(map(str, vector))))
        for patch in self.patches:
            writer.writerow(('patch', patch.name, patch.patch_type or '',
                             patch.face_count if patch.face_count is not None else '',
                             patch.start_face if patch.start_face is not None else '', ''))
        for zone in self.zones:
            writer.writerow(('zone', zone.name, zone.kind,
                             zone.size if zone.size is not None else '', '', ''))
        return output.getvalue()


class MeshInfoService:
    """Inspect and export a complete mesh without modifying case files."""

    def inspect(self, case_path: str | Path, *, display_unit: str = 'm') -> MeshInfo:
        if display_unit not in _UNIT_SCALE:
            raise ValueError(f'unsupported display unit: {display_unit}')
        classification = classify_case(case_path)
        if not classification.has_mesh or classification.poly_mesh_path is None:
            raise ValueError('no complete constant/polyMesh was found')
        root = classification.poly_mesh_path
        fingerprint = fingerprint_poly_mesh(root)
        read = _mesh_files(root)
        bounds = (_bounds(read['corners'], display_unit)
                  if read['corners'] else None)

        try:
            relative = root.relative_to(classification.path).as_posix()
        except ValueError:
            relative = str(root)
        mesh_time = root.parent.name if root.name == 'polyMesh' else 'constant'
        quality = _quality_summary(classification.path, fingerprint.digest)
        return MeshInfo(
            case_path=classification.path, poly_mesh_path=root,
            files=read['files'], total_bytes=read['total'],
            fingerprint=fingerprint.digest,
            points=read['points'], faces=read['faces'],
            internal_faces=read['internal_faces'],
            cells=read['cells'], bounds=bounds, patches=read['patches'],
            zones=read['zones'], file_metadata=read['metadata'],
            mesh_location=relative,
            mesh_time=mesh_time, display_unit=display_unit,
            last_quality=quality, warnings=read['warnings'],
        )

    def inspect_file(self, case_path: str | Path, mesh_file: str | Path, *,
                     display_unit: str = 'm') -> MeshInfo:
        """DP-8029. The same facts of a mesh Gmsh wrote as one file, which
        is all the mesh an SU2 case has. Its patches are the groups one
        dimension below its cells, its zones the groups of the cells."""
        import numpy as np

        from foammesh.core.gmsh.manifest import metres_per_file_unit
        from foammesh.core.gmsh.msh4 import DIM_PER_TYPE
        from foammesh.core.gmsh.publish import read_msh
        from foammesh.core.mesh.msh_scene import _group_name
        from foammesh.core.quality.checkmesh_service import (
            fingerprint_mesh_file)

        if display_unit not in _UNIT_SCALE:
            raise ValueError(f'unsupported display unit: {display_unit}')
        case, path = Path(case_path), Path(mesh_file)
        document = read_msh(path)
        counts: dict[int, dict[int, int]] = {}
        for chunk in document.chunks:
            groups = counts.setdefault(
                DIM_PER_TYPE.get(int(chunk.element_type), -1), {})
            for tag, size in zip(*np.unique(chunk.physical,
                                            return_counts=True)):
                groups[int(tag)] = groups.get(int(tag), 0) + int(size)
        top = max(counts, default=0)

        def groups(dimension):
            return [(_group_name(document.physical_names, dimension, tag),
                     size)
                    for tag, size in sorted(counts.get(dimension, {}).items())
                    if tag]

        points = np.asarray(document.points, dtype=np.float64)
        bounds = None
        if len(points):
            corners = np.stack([points.min(axis=0), points.max(axis=0)])
            corners *= metres_per_file_unit(path)
            bounds = _bounds([tuple(row) for row in corners.tolist()],
                             display_unit)
        fingerprint = fingerprint_mesh_file(path)
        try:
            relative = path.relative_to(case).as_posix()
        except ValueError:
            relative = str(path)
        return MeshInfo(
            case_path=case, poly_mesh_path=path, files=(path.name,),
            total_bytes=path.stat().st_size, fingerprint=fingerprint,
            points=len(points), cells=sum(counts.get(top, {}).values()),
            bounds=bounds,
            patches=tuple(BoundaryPatch(name, 'marker', size, None)
                          for name, size in groups(top - 1)),
            zones=tuple(MeshZone(name, 'cellZones', size)
                        for name, size in groups(top)),
            file_metadata=(FoamFileMetadata(path.name, object_name='mesh'),),
            mesh_location=relative, display_unit=display_unit,
            last_quality=_file_quality(case, path))

    @staticmethod
    def save_report(info: MeshInfo, destination: str | Path) -> Path:
        path = Path(destination)
        if path.suffix.lower() == '.json':
            text = json.dumps(info.to_dict(), indent=2, sort_keys=True) + '\n'
        elif path.suffix.lower() == '.csv':
            text = info.to_csv()
        else:
            raise ValueError('mesh report destination must end in .json or .csv')
        from foammesh.support.whole_files import write_text
        write_text(path, text, newline='')                   # DP-7971
        return path


_LISTS = ('points', 'faces', 'owner', 'neighbour')
#: The files whose text holds what is told of a mesh. Of the others the head
#: is enough: the header, and the count of a list.
_WHOLE = ('boundary', 'cellZones', 'faceZones', 'pointZones')
_HEAD_CHARACTERS = 64 * 1024

#: DP-8716. What the files of the last meshes hold, by the names, sizes and
#: times of all of them: any write to a mesh makes it another one.
_READ: dict = {}
_READ_LOCK = threading.Lock()


def _files_now(root: Path) -> tuple:
    return tuple(sorted(
        (path.name, stat.st_size, stat.st_mtime_ns)
        for path in root.iterdir() if path.is_file()
        for stat in (path.stat(),)))


def _mesh_files(root: Path) -> dict:
    """What the files of the mesh in *root* say, read once for each mesh."""
    where, listed = os.path.normcase(os.path.abspath(root)), _files_now(root)
    with _READ_LOCK:
        known = _READ.get((where, listed))
    if known is not None:
        return known
    read = _read_mesh_files(root, listed)
    if read.pop('certain') and _files_now(root) == listed:
        with _READ_LOCK:
            while len(_READ) >= 4:
                _READ.pop(next(iter(_READ)))
            _READ[where, listed] = read
    return read


def _read_mesh_files(root: Path, listed: tuple) -> dict:
    warnings: list[str] = []
    texts: dict[str, str | None] = {}
    metadata = []
    for name, _size, _time in listed:
        go_on()
        path, logical = root / name, _logical_name(name)
        text = _read_text(path, warnings, whole=logical in _WHOLE)
        if (logical in _LISTS and text is not None
                and len(text) >= _HEAD_CHARACTERS
                and _declared_count(text) is None):
            text = _read_text(path, warnings)
        texts[logical] = text
        metadata.append(_metadata(path, text))
    certain = not warnings                  # a file could not be opened now

    point_count = _declared_count(texts.get('points'))
    face_count = _declared_count(texts.get('faces'))
    internal_faces = _declared_count(texts.get('neighbour'))
    decoded = _decoded_binary(root, texts)
    if decoded is not None:
        point_count, face_count, internal_faces, cells, corners = decoded
    else:
        highest = [_highest_label(root, name, texts.get(name))
                   for name in ('owner', 'neighbour')]
        highest = [label for label in highest if label is not None]
        cells = max(highest) + 1 if highest else None
        corners = _corners(root, texts.get('points'))
    if point_count is None:
        warnings.append('point count could not be read')
    if face_count is None:
        warnings.append('face count could not be read')
    if cells is None:
        warnings.append('cell count could not be derived from owner/neighbour')
    if not corners:
        warnings.append('bounding box is unavailable (binary or unsupported points file)')

    zones = []
    for kind in ('cellZones', 'faceZones', 'pointZones'):
        if _header(texts.get(kind)).get('format', 'ascii').lower() == 'binary':
            zones.extend(_binary_zones(root, kind, warnings))
        else:
            zones.extend(_parse_zones(texts.get(kind), kind))
    from foammesh.core.mesh.empty_zones import carriers
    named = carriers([(zone.name, zone.size) for zone in zones
                      if zone.kind == 'faceZones'],
                     {zone.name for zone in zones if zone.kind == 'cellZones'})
    zones = [zone for zone in zones                             # DP-8965
             if zone.kind != 'faceZones' or zone.name not in named]
    return {'files': tuple(name for name, _size, _time in listed),
            'total': sum(size for _name, size, _time in listed),
            'points': point_count, 'faces': face_count,
            'internal_faces': internal_faces, 'cells': cells,
            'corners': corners,
            'patches': tuple(_parse_named_blocks(
                texts.get('boundary'), boundary=True)),
            'zones': tuple(zones), 'metadata': tuple(metadata),
            'warnings': tuple(dict.fromkeys(warnings)), 'certain': certain}


def _numbers_of(root: Path, name: str, kind: str, width: int = 1):
    """The numbers of an ordinary ASCII list, or None: a file written in any
    other way is read as text. In pieces, so that no other thread waits."""
    from foammesh.core.mesh.poly_mesh_boundary import _stream_numbers
    try:
        found = _stream_numbers(root, name, kind, width=width)
    except OSError:
        return None
    if found is None:
        return None
    values, count, filled, trailing = found
    return values if filled == count * width and trailing == 0 else None


def _is_binary(text: str | None) -> bool:
    return _header(text).get('format', 'ascii').lower() == 'binary'


def _highest_label(root: Path, name: str, head: str | None) -> int | None:
    if head is None or _is_binary(head):
        return None
    values = _numbers_of(root, name, 'label')
    if values is None:
        values = _label_values(_read_text(_list_file(root, name), []))
    return int(max(values) if isinstance(values, list) else values.max()
               ) if len(values) else None


def _corners(root: Path, head: str | None) -> list:
    """The lowest and the highest corner of the box of the points."""
    if head is None or _is_binary(head):
        return []
    points = _numbers_of(root, 'points', 'scalar', width=3)
    if points is None:
        points = _point_values(_read_text(_list_file(root, 'points'), []))
        return [tuple(pick(point[axis] for point in points)
                      for axis in range(3))
                for pick in (min, max)] if points else []
    return _box(points.reshape(-1, 3))


def _box(points) -> list:
    if not len(points):
        return []
    return [tuple(points.min(axis=0).tolist()),
            tuple(points.max(axis=0).tolist())]


def _list_file(root: Path, name: str) -> Path:
    # As the read of the folder: the name that comes last in it stands.
    packed = root / f'{name}.gz'
    return packed if packed.is_file() else root / name


def _decoded_binary(root: Path, texts: dict):
    """``(points, faces, internal faces, cells, corners)`` of a mesh any
    of whose lists is binary or a ``faceCompactList``, else None.

    Plan 50 IP15 (DP-6423). The text read above counts a binary
    ``faceCompactList``'s offsets list -- one longer than the faces -- and
    gives no cells or bounds for binary at all. A binary working case is
    read with the decoding reader instead, so every count is the mesh's own.
    """
    headers = {name: _header(texts.get(name)) for name in _LISTS}
    if not any(header.get('format', 'ascii').lower() == 'binary'
               or header.get('class') == 'faceCompactList'
               for header in headers.values()):
        return None
    from foammesh.core.mesh.poly_mesh_boundary import (
        PolyMeshReadError, read_poly_mesh)
    try:
        mesh = read_poly_mesh(root, layout_expectation='any')
    except (PolyMeshReadError, OSError):
        return None      # the text read's unknowns and warnings stand
    return (int(mesh.points.shape[0]), mesh.face_count,
            mesh.internal_face_count, mesh.cell_count or None,
            _box(mesh.points))


def _binary_zones(root: Path, kind: str, warnings: list[str]) -> list:
    """The zones of a binary zone file, through the decoding reader."""
    from foammesh.core.mesh.poly_mesh_boundary import (
        PolyMeshReadError, _read_zones)
    try:
        zones = _read_zones(root, kind)
    except (PolyMeshReadError, OSError) as error:
        warnings.append(f'{kind}: {error}')
        return []
    return [MeshZone(zone.name, kind, int(zone.labels.size)) for zone in zones]


def _logical_name(name: str) -> str:
    return name[:-3] if name.endswith('.gz') else name


def _read_text(path: Path, warnings: list[str], *, whole: bool = True
               ) -> str | None:
    """The text of a file, or of its head."""
    try:
        if path.suffix == '.gz':
            with gzip.open(path, 'rt', encoding='utf-8', errors='replace') as source:
                if whole:
                    return source.read()
                head = source.read(_HEAD_CHARACTERS)
                while source.buffer.read(4 << 20):
                    go_on()             # whether all of it can be unpacked
                return head
        if not whole:
            with path.open(encoding='utf-8', errors='replace') as source:
                return source.read(_HEAD_CHARACTERS)
        return path.read_text(encoding='utf-8', errors='replace')
    except (OSError, EOFError) as error:
        warnings.append(f'{path.name}: {error}')
        return None


def _without_comments(text: str) -> str:
    text = re.sub(r'/\*.*?\*/', ' ', text, flags=re.S)
    return re.sub(r'//[^\n]*', ' ', text)


def _header(text: str | None) -> dict[str, str]:
    if not text:
        return {}
    match = re.search(r'\bFoamFile\s*\{(.*?)\}', _without_comments(text), flags=re.S)
    if not match:
        return {}
    return {key: value.strip('"') for key, value in re.findall(
        r'([A-Za-z][A-Za-z0-9_]*)\s+("[^"]*"|[^;\s]+)\s*;', match.group(1))}


def _metadata(path: Path, text: str | None) -> FoamFileMetadata:
    header = _header(text)
    return FoamFileMetadata(
        name=_logical_name(path.name), format=header.get('format'),
        file_class=header.get('class'), location=header.get('location'),
        object_name=header.get('object'),
        compression='gzip' if path.suffix == '.gz' else header.get('compression', 'none'))


def _body(text: str | None) -> str:
    if not text:
        return ''
    cleaned = _without_comments(text)
    return re.sub(r'\bFoamFile\s*\{.*?\}', ' ', cleaned, count=1, flags=re.S)


def _declared_count(text: str | None) -> int | None:
    match = re.search(r'(^|\s)(\d+)\s*\(', _body(text))
    return int(match.group(2)) if match else None


def _list_content(text: str | None) -> str:
    body = _body(text)
    match = re.search(r'\d+\s*\(', body)
    if not match:
        return ''
    start = match.end()
    end = body.rfind(')')
    return body[start:end] if end >= start else ''


def _label_values(text: str | None) -> list[int]:
    if _header(text).get('format', 'ascii').lower() == 'binary':
        return []
    return [int(value) for value in re.findall(r'(?<![.eE])\b\d+\b', _list_content(text))]


def _point_values(text: str | None) -> list[tuple[float, float, float]]:
    if _header(text).get('format', 'ascii').lower() == 'binary':
        return []
    return [tuple(float(value) for value in match) for match in re.findall(
        rf'\(\s*({_NUMBER})\s+({_NUMBER})\s+({_NUMBER})\s*\)', _list_content(text))]


def _bounds(points: list[tuple[float, float, float]], unit: str) -> MeshBounds:
    factor = _UNIT_SCALE[unit]
    minimum = tuple(min(point[index] for point in points) * factor for index in range(3))
    maximum = tuple(max(point[index] for point in points) * factor for index in range(3))
    span = tuple(maximum[index] - minimum[index] for index in range(3))
    return MeshBounds(minimum, maximum, span, unit)


_NAMED_BLOCK = re.compile(rf'(?m)^\s*({WORD})\s*\{{([^{{}}]*)\}}')
#: DP-9632. A face zone whose flips are all one is ``flipMap 485{false};``.
_ZONE_BLOCK = re.compile(
    rf'({WORD})\s*\{{((?:[^{{}}]++|\{{[^{{}}]*+\}})*+)\}}')


def _parse_named_blocks(text: str | None, *, boundary=False) -> list[BoundaryPatch]:
    blocks = []
    for name, content in _NAMED_BLOCK.findall(_list_content(text)):
        patch_type = _field(content, 'type')
        count = _integer_field(content, 'nFaces')
        start = _integer_field(content, 'startFace')
        if boundary or patch_type or count is not None:
            blocks.append(BoundaryPatch(name, patch_type, count, start))
    return blocks


def _parse_zones(text: str | None, kind: str) -> list[MeshZone]:
    zones = []
    for name, content in _ZONE_BLOCK.findall(_list_content(text)):
        # DP-6423: OpenFOAM writes ``cellLabels List<label> 2(0 1);``.
        size_match = re.search(
            r'\b(?:cellLabels|faceLabels|pointLabels|labels)\s+'
            r'(?:List<\w+>\s*)?(\d+)\s*[({;]', content)
        zones.append(MeshZone(name, kind, int(size_match.group(1)) if size_match else None))
    return zones


def _field(content: str, name: str) -> str | None:
    match = re.search(rf'\b{re.escape(name)}\s+([^;\s]+)\s*;', content)
    return match.group(1).strip('"') if match else None


def _integer_field(content: str, name: str) -> int | None:
    value = _field(content, name)
    return int(value) if value is not None and value.isdigit() else None


def mesh_and_check_now(case_path, poly_mesh_path) -> tuple[str, dict | None]:
    """DP-8004. The fingerprint of the mesh in ``poly_mesh_path`` now, and
    what the last check of it said ('' and None when it is gone)."""
    if Path(poly_mesh_path).suffix.lower() == '.msh':
        # A run writes its own file: the mesh now is the newest run's.
        from foammesh.core.facade.mesh_presence import native_msh_only
        from foammesh.core.quality.checkmesh_service import (
            fingerprint_mesh_file)
        now = native_msh_only(case_path)
        if now is None:
            return '', None
        return fingerprint_mesh_file(now), _file_quality(Path(case_path), now)
    try:
        digest = fingerprint_poly_mesh(Path(poly_mesh_path)).digest
    except (OSError, ValueError):
        return '', None
    return digest, _quality_summary(Path(case_path), digest)


def _file_quality(case_path: Path, mesh_file: Path) -> dict[str, Any] | None:
    """The SU2 check on file, stale when it was of another run's mesh."""
    from foammesh.core.quality.checkmesh_service import (
        SU2_READINESS_CHECK, MeshCheckService, fingerprint_mesh_file)
    try:
        report = MeshCheckService.load_report(case_path, SU2_READINESS_CHECK)
    except (OSError, ValueError):
        return None
    if report is None:
        return None
    checked = Path(report.mesh_source or '')
    try:
        stale = (checked.resolve().parent != mesh_file.resolve().parent
                 or fingerprint_mesh_file(checked) != report.mesh_fingerprint)
    except OSError:
        stale = True
    from foammesh.core.quality.verdict import case_verdict
    return {
        'checked_at': report.checked_at, 'severity': report.result.severity,
        'level': str(case_verdict(report).get('level') or ''),
        'mesh_ok': report.result.mesh_ok, 'stale': stale,
        'mesh_fingerprint': report.mesh_fingerprint,
    }


def _quality_summary(case_path: Path, fingerprint: str) -> dict[str, Any] | None:
    try:
        from foammesh.core.quality import MeshCheckService
        from foammesh.core.quality.verdict import stored_case_verdict
        report = MeshCheckService.load_report(case_path)
        verdict = stored_case_verdict(case_path) if report else {}
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    if report is None:
        return None
    return {
        'checked_at': report.checked_at, 'severity': report.result.severity,
        'level': str(verdict.get('level') or ''),
        'mesh_ok': report.result.mesh_ok,
        'stale': report.mesh_fingerprint != fingerprint,
        'mesh_fingerprint': report.mesh_fingerprint,
    }
