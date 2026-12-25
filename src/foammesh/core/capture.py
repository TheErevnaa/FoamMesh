"""Viewport captures and the record that makes one worth keeping.

There has never been a working path to a picture of a mesh in this app. The
only trigger was a keyboard shortcut that Qt refused to fire because it was
bound twice, it appeared in no menu and on no button, and users fell back to OS
screen capture -- losing resolution, and losing any record of *which* mesh the
picture shows.

A bare PNG has the second problem too. Each capture is therefore written with a
small JSON sidecar holding the camera, what was visible, the active section and
the mesh fingerprint. That sidecar is what lets the gallery restore the view,
and what lets a stale picture be labelled as one instead of being mistaken for
the current mesh.

Presentation-neutral on purpose: the CLI and the report writer read these
records, and neither has Qt.
"""
from __future__ import annotations

import contextlib
import json
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from foammesh.support.utils import replace_retrying

#: Where captures live inside a case. Beside the other FoamMesh sidecars, so a
#: case stays one directory a user can copy.
CAPTURES_DIRNAME = Path('foammesh') / 'captures'
SIDECAR_SUFFIX = '.json'
RECORD_VERSION = 1


class CaptureError(RuntimeError):
    """A capture could not be written or read."""


@dataclass
class CaptureRecord:
    """Everything needed to explain and to restore one picture."""

    image: str
    created: str
    label: str = ''
    camera: dict = field(default_factory=dict)
    visible_actors: list = field(default_factory=list)
    section: dict = field(default_factory=dict)
    scalar: str = ''
    scalar_band: list = field(default_factory=list)
    mesh_fingerprint: str = ''
    #: CP-09 item 8. Which run and which artifact the picture is of. The
    #: fingerprint says whether the mesh has moved on; it does not say *which*
    #: mesh, so a shot of a refused Gmsh candidate and a shot of the accepted
    #: polyMesh sat in the gallery as two unlabelled pictures of a duct.
    run_id: str = ''
    artifact_id: str = ''
    #: The run's own one-line description, kept verbatim so the caption does
    #: not have to be reconstructed from a run that may since have been
    #: discarded.
    result: str = ''
    #: Plan 43 LY15. How the picture was made: the file format, the size
    #: multiple and pixel size (raster), the labels font and size, and which of
    #: the legend, worst values, caption, axes triad and transparent
    #: background it carries.  Empty on a record from before the snapshot.
    format: str = ''
    scale: int = 0
    size_px: list = field(default_factory=list)
    font: str = ''
    text_size: str = ''
    includes: dict = field(default_factory=dict)
    version: int = RECORD_VERSION

    def is_stale(self, fingerprint: str | None) -> bool:
        """Whether the mesh has moved on since this picture was taken.

        Unknown on either side is *not* stale: claiming staleness without
        evidence is the same class of dishonesty as hiding it.
        """
        if not self.mesh_fingerprint or not fingerprint:
            return False
        return self.mesh_fingerprint != fingerprint

    def identity(self) -> str:
        """A one-line "this is the exact run this shows", or ''.

        Empty when the picture predates the identity or was taken with no
        result loaded -- a caption invented for such a shot would be the
        dishonesty this field exists to remove.
        """
        if self.result:
            return self.result
        if self.run_id:
            return self.run_id
        return ''


class CapturesFolderRefused(OSError):
    """The folder for new pictures is not there and cannot be made."""


def captures_dir(case_root: Path | str) -> Path:
    """Where new pictures and reports go: a folder of the case, or, for the
    working copy of a project file (Close removes it, DP-7969), of the
    project's exports folder."""
    exports = _exports(case_root)
    return Path(case_root) / CAPTURES_DIRNAME if exports is None \
        else exports / CAPTURES_DIRNAME.name


def _exports(case_root: Path | str) -> Path | None:
    """*case_root* is the project's working folder, or its OpenFOAM case."""
    from foammesh.core.case import project as projects
    root = Path(case_root)
    exports = projects.exports_folder(root)
    if exports is None and root.name == 'case':
        exports = projects.exports_folder(root.parent)
    return exports


def kept_with_the_project(case_root: Path | str | None) -> bool:
    """Whether the pictures of the case go beside its project file."""
    return bool(case_root) and _exports(case_root) is not None


def ensure_captures_dir(case_root: Path | str) -> Path:
    """Create the capture directory. Owning this here keeps the view read-only.

    The view layer is not allowed to mutate the filesystem -- an architecture
    gate enforces it -- and that rule is the reason every artefact in this app
    has a single writer.
    """
    directory = captures_dir(case_root)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:                                 # DP-8567
        raise CapturesFolderRefused(
            f'the folder for pictures, {directory}, cannot be made: '
            f'{str(error.strerror or error).rstrip(".")}.') from error
    return directory


@contextlib.contextmanager
def all_or_none(case_root: Path | str):
    """A folder for the pictures of one recording and their records: they all
    go to the captures at the end, or none when it is broken off (DP-8125)."""
    directory = ensure_captures_dir(case_root)
    with tempfile.TemporaryDirectory(dir=directory, prefix='.recording-',
                                     ignore_cleanup_errors=True) as folder:
        yield Path(folder)
        for made in sorted(Path(folder).iterdir()):
            replace_retrying(made, directory / made.name)


def capture_paths(case_root: Path | str, stamp: str) -> tuple[Path, Path]:
    """(image, sidecar) for a capture named ``stamp``."""
    directory = captures_dir(case_root)
    return directory / f'{stamp}.png', directory / f'{stamp}{SIDECAR_SUFFIX}'


#: The six picture formats a snapshot writes (Plan 43 LY15).
IMAGE_SUFFIXES = ('.png', '.jpg', '.jpeg', '.svg', '.pdf', '.eps', '.ps')


def sidecar_for(image: Path | str) -> Path:
    """The record beside *image*.

    A PNG keeps the name it always had (``name.json``).  Any other format
    keeps its suffix (``name.svg.json``), so ``name.png`` and ``name.svg``
    taken from one view do not share a record.
    """
    image = Path(image)
    if image.suffix.lower() == '.png':
        return image.with_suffix(SIDECAR_SUFFIX)
    return image.with_name(image.name + SIDECAR_SUFFIX)


def new_stamp(moment: datetime | None = None) -> str:
    moment = moment or datetime.now(timezone.utc)
    return moment.strftime('%Y%m%d-%H%M%S-%f')[:-3]


def write_record(sidecar: Path, record: CaptureRecord) -> Path:
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text(
        json.dumps(asdict(record), indent=2, sort_keys=True), encoding='utf-8')
    return sidecar


def drop_record(image: Path | str) -> None:
    """Take away the record of a picture that was not written (DP-8124)."""
    sidecar_for(image).unlink(missing_ok=True)


def read_record(sidecar: Path) -> CaptureRecord | None:
    try:
        document = json.loads(Path(sidecar).read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(document, dict):
        return None
    known = {name: document[name] for name in CaptureRecord.__annotations__
             if name in document}
    try:
        return CaptureRecord(**known)
    except TypeError:
        return None


def list_captures(case_root: Path | str) -> list[CaptureRecord]:
    """Every capture in the case, newest first.

    A PNG whose sidecar is missing or unreadable is still listed -- the picture
    exists and dropping it silently would be worse than listing it without a
    view to restore.

    ``image`` is a name in :func:`captures_dir`, or the whole path of a
    picture an earlier version put in the working copy of a project file.
    """
    records = []
    directory = captures_dir(case_root)
    inside = Path(case_root) / CAPTURES_DIRNAME
    for folder in dict.fromkeys((directory, inside)):
        records += _captures_in(folder, whole=folder != directory)
    records.sort(key=lambda item: item.created, reverse=True)
    return records


def _captures_in(directory: Path, *, whole: bool) -> list[CaptureRecord]:
    if not directory.is_dir():
        return []
    records = []
    for image in sorted(path for path in directory.iterdir()
                        if path.suffix.lower() in IMAGE_SUFFIXES):
        name = str(image) if whole else image.name
        sidecar = sidecar_for(image)
        record = read_record(sidecar) if sidecar.is_file() else None
        if record is None:
            record = CaptureRecord(
                image=name,
                created=datetime.fromtimestamp(
                    image.stat().st_mtime, timezone.utc).isoformat())
        else:
            record.image = name
        records.append(record)
    return records


def delete_capture(case_root: Path | str, image_name: str) -> bool:
    inside = Path(case_root) / CAPTURES_DIRNAME
    directory = inside if Path(image_name).parent == inside \
        else captures_dir(case_root)
    image = directory / Path(image_name).name
    if not image.is_file():
        return False
    sidecar = sidecar_for(image)
    image.unlink()
    if sidecar.is_file():
        sidecar.unlink()
    return True
