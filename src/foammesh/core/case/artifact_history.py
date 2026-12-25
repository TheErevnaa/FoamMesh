"""Append-only audit history for non-undoable mesh artifact operations."""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from foammesh.support import own_writes
from foammesh.support.utils import replace_retrying


ARTIFACT_HISTORY_FILE = 'artifact_history.json'


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


@dataclass(frozen=True)
class ArtifactHistoryEntry:
    operation: str
    status: str
    command: tuple[str, ...] = ()
    before_fingerprint: str | None = None
    after_fingerprint: str | None = None
    recovery_id: str | None = None
    recovery_status: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
    entry_id: str = field(default_factory=lambda: f'ART-{uuid.uuid4().hex[:12]}')
    timestamp: str = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value['command'] = list(self.command)
        value['kind'] = 'artifact'
        return value

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> 'ArtifactHistoryEntry':
        data = dict(value)
        data.pop('kind', None)
        data['command'] = tuple(str(item) for item in data.get('command', ()))
        return cls(**data)


class ArtifactHistoryStore:
    """Persist artifact events independently of the ProjectState undo stack."""

    def __init__(self, case_path: str | Path):
        self.case_path = Path(case_path)
        self.path = self.case_path / 'foammesh' / ARTIFACT_HISTORY_FILE

    def entries(self) -> tuple[ArtifactHistoryEntry, ...]:
        if not self.path.is_file():
            return ()
        try:
            document = json.loads(self.path.read_text(encoding='utf-8'))
            if document.get('schema_version') != 1 or not isinstance(document.get('entries'), list):
                raise ValueError('artifact history schema is unsupported')
            return tuple(ArtifactHistoryEntry.from_dict(item) for item in document['entries'])
        except (OSError, TypeError, KeyError, json.JSONDecodeError) as error:
            raise ValueError(f'cannot read artifact history: {error}') from error

    def append(self, entry: ArtifactHistoryEntry) -> ArtifactHistoryEntry:
        self._write([*(item.to_dict() for item in self.entries()),
                     entry.to_dict()])
        return entry

    def mark(self, status: str, wanted) -> int:
        """Give the entries *wanted* says yes to another *status* (DP-7935:
        an export that was undone was not applied). Answers how many."""
        entries = self.entries()
        found = sum(1 for item in entries if wanted(item))
        if found:
            self._write([
                dict(item.to_dict(), status=status) if wanted(item)
                else item.to_dict() for item in entries])
        return found

    def _write(self, entries: list) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # DP-6984. Each writer has its own temporary file, and the replace is
        # retried while a reader on Windows still holds the history open
        # ([WinError 5] stopped a Base grid run on ERE-5, walk58).
        temporary = self.path.with_name(
            f'{self.path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp')
        try:
            with temporary.open('w', encoding='utf-8', newline='\n') as output:
                json.dump({'schema_version': 1, 'entries': entries}, output,
                          indent=2, sort_keys=True)
                output.write('\n')
                output.flush()
                os.fsync(output.fileno())
            replace_retrying(temporary, self.path)
            own_writes.record(self.path)
        finally:
            if temporary.exists():
                temporary.unlink()


#: What changes the mesh of a case and leaves it the same mesh.
_SAME_MESH = ('transform:', 'repair:', 'export:openfoam_format:')


def import_of_mesh(case_path: str | Path, fingerprint: str
                   ) -> ArtifactHistoryEntry | None:
    """DP-8008. The import that brought the mesh with this *fingerprint* into
    the case, or None. A mesh moved, repaired or rewritten since is followed
    back to the one it was."""
    try:
        entries = ArtifactHistoryStore(case_path).entries()
    except ValueError:
        return None
    for entry in reversed(entries):
        if (entry.status != 'applied' or not fingerprint
                or entry.after_fingerprint != fingerprint):
            continue
        if entry.operation.startswith('import:'):
            return entry
        if entry.operation.startswith(_SAME_MESH):
            fingerprint = entry.before_fingerprint or ''
    return None


def record_artifact_event(case_path: str | Path, *, operation: str, status: str,
                          command=(), before_fingerprint=None, after_fingerprint=None,
                          recovery_id=None, recovery_status=None, details=None):
    return ArtifactHistoryStore(case_path).append(ArtifactHistoryEntry(
        operation=operation,
        status=status,
        command=tuple(str(item) for item in command),
        before_fingerprint=before_fingerprint,
        after_fingerprint=after_fingerprint,
        recovery_id=recovery_id,
        recovery_status=recovery_status,
        details=dict(details or {}),
    ))
