"""Typed facade command envelope shared by GUI, CLI, and transport adapters."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from uuid import uuid4
import hashlib
import json


class ActorKind(str, Enum):
    """Who sent a command: a person at the window, or a program.

    DP-6579. A program driving FoamMesh is an ``API_CLIENT`` (or ``CLI``)
    whatever it is, and an in-process driver says
    so with ``CommandSource.AUTOMATION``.
    """
    HUMAN = 'human'
    API_CLIENT = 'api_client'
    CLI = 'cli'
    SYSTEM = 'system'


class CommandSource(str, Enum):
    GUI = 'gui'
    REST = 'rest'
    CLI = 'cli'
    AUTOMATION = 'automation'
    SYSTEM = 'system'


class RowFields(dict):
    """``{row: its fields}``, for one patch of many rows of a collection.

    DP-8265. The window binds the 200 faces of a part to a group in one
    command and one step of the history. It is made in the process of the
    window only: a request holds plain JSON, so ``geometry.items.patch`` is
    for everybody else what it was, one row at a time.
    """


def rows_of(command) -> RowFields | None:
    """The rows a patch of many is for, else ``None``."""
    rows = command.parameters.get('rows')
    return rows if isinstance(rows, RowFields) and rows else None


@dataclass(frozen=True)
class Actor:
    id: str
    kind: ActorKind


@dataclass(frozen=True)
class Command:
    operation: str
    case_id: str
    parameters: dict = field(default_factory=dict)
    actor: Actor = field(default_factory=lambda: Actor('system', ActorKind.SYSTEM))
    source: CommandSource = CommandSource.SYSTEM
    expected_revision: int | None = None
    idempotency_key: str | None = None
    command_id: str = field(default_factory=lambda: str(uuid4()))
    correlation_id: str | None = None
    authorization: dict | None = None
    scope: str = 'case'  # 'case' | 'application' | 'presentation' (§6.3)
    #: DP-9455. The program asked for this call not to be shown or held.
    unshown: bool = False

    @property
    def is_human_gui_command(self) -> bool:
        return self.actor.kind is ActorKind.HUMAN and self.source is CommandSource.GUI

    def fingerprint(self) -> str:
        """Stable identity used to prevent cross-command idempotency replay."""
        value = {
            'operation': self.operation, 'case_id': self.case_id,
            'parameters': self.parameters, 'actor': {'id': self.actor.id, 'kind': self.actor.kind.value},
            'source': self.source.value, 'expected_revision': self.expected_revision,
        }
        encoded = json.dumps(value, sort_keys=True, separators=(',', ':'), default=str).encode()
        return hashlib.sha256(encoded).hexdigest()
