"""Deterministic case archives with a checksum manifest."""
from __future__ import annotations

import hashlib
import json
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from foammesh.core.case.copying import belongs_to_the_session
from foammesh.support.utils import replace_retrying


@dataclass(frozen=True)
class ArchiveResult:
    archive: Path
    files: int
    manifest: dict[str, str]


@contextmanager
def _naming(path: Path):
    """An error while *path* is read says which file it was: Windows' own
    "Permission denied" for a file locked by another program does not."""
    try:
        yield
    except OSError as error:
        if error.filename is None and error.errno is not None:
            error.filename = str(path)
        raise


class CaseArchiveService:
    def create(self, case_path: str | Path, destination: str | Path, *,
               check=lambda: None, committing=lambda: None) -> ArchiveResult:
        """*check* is asked before every block and *committing* before the
        archive takes its name; either raises to stop it, and nothing is left
        of the archive then (DP-7970)."""
        case = Path(case_path).resolve()
        archive = Path(destination).resolve()
        if not case.is_dir():
            raise FileNotFoundError(f'case does not exist: {case}')
        if archive.exists():
            raise FileExistsError(f'archive already exists: {archive}')
        archive.parent.mkdir(parents=True, exist_ok=True)
        files = sorted(path for path in case.rglob('*') if path.is_file() and not self._excluded(case, path))
        manifest = {}
        temporary = archive.with_suffix(f'{archive.suffix}.tmp')
        try:
            with zipfile.ZipFile(temporary, 'w', compression=zipfile.ZIP_DEFLATED) as output:
                for path in files:
                    name = str(path.relative_to(case)).replace('\\', '/')
                    manifest[name] = self._put(output, path, name, check)
                output.writestr('foammesh-archive-manifest.json', json.dumps(manifest, indent=2, sort_keys=True) + '\n')
            committing()
            replace_retrying(temporary, archive)
        finally:
            if temporary.exists():
                temporary.unlink()
        return ArchiveResult(archive, len(files), manifest)

    @staticmethod
    def _excluded(case: Path, path: Path) -> bool:
        """What the open session wrote for itself is not case content and may
        be locked, so it is never archived. DP-7441: a new case keeps it in
        the case folder itself, not in ``foammesh``."""
        relative = path.relative_to(case)
        return relative.parts[:2] == ('foammesh', 'recovery') or belongs_to_the_session(relative)

    @staticmethod
    def _put(output: zipfile.ZipFile, path: Path, name: str, check) -> str:
        """Write *path* into *output*; the checksum of the bytes written. The
        log of the open case grows meanwhile, so it is read once."""
        digest = hashlib.sha256()
        with _naming(path), path.open('rb') as source:
            item = zipfile.ZipInfo.from_file(path, name)
            item.compress_type = zipfile.ZIP_DEFLATED
            with output.open(item, 'w') as target:
                for chunk in iter(lambda: source.read(1024 * 1024), b''):
                    check()
                    digest.update(chunk)
                    target.write(chunk)
        return digest.hexdigest()

    def verify(self, archive_path: str | Path) -> bool:
        """Verify every archived file against its bundled deterministic manifest."""
        try:
            with zipfile.ZipFile(archive_path) as archive:
                manifest = json.loads(archive.read('foammesh-archive-manifest.json'))
                for name, expected in manifest.items():
                    if hashlib.sha256(archive.read(name)).hexdigest() != expected:
                        return False
            return True
        except (KeyError, OSError, ValueError, zipfile.BadZipFile):
            return False
