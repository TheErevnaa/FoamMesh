"""Application settings state kept separate from any case revision domain."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from foammesh.support.utils import replace_retrying
from .errors import RevisionConflictError, ValidationFailedError


def _app_settings():
    """SG17 (defect 9): a patched setting the app knows is stored in the
    app's own settings file, so the GUI, the CLI and a restart all read it.
    Keys the app has no setting for stay in the session only.

    ``(the app's store, the names it knows)``."""
    from foammesh.settings import app_settings
    return (app_settings.appSettings,
            {key.value for key in app_settings.SettingKey})


@dataclass
class ApplicationSession:
    values: dict = field(default_factory=dict)
    settings_revision: int = 0
    persistence_path: Path | None = None
    #: Plan 56. The solver environment last seen: Preferences and the
    #: start-up search change it too, and each change moves the revision.
    _solver_environment_seen: dict | None = field(
        default=None, repr=False, compare=False)

    def __post_init__(self):
        if self.persistence_path is not None:
            self.persistence_path = Path(self.persistence_path)
            self._load()

    def snapshot(self) -> dict:
        self._follow_the_app()
        return self._record()

    def _record(self) -> dict:
        return {'settings_revision': self.settings_revision, 'values': dict(self.values)}

    def _follow_the_app(self) -> None:
        """DP-7283. The settings patched here are the app's: Preferences and
        another window change them too, and that moves the revision."""
        settings, known = _app_settings()
        mine = {name for name in self.values if name in known}
        if not mine:
            return
        held = settings.storedValues()
        now = {name: held[name] if name in known else value
               for name, value in self.values.items()
               if name not in known or held.get(name) is not None}
        if now != self.values:
            self.values = now
            self.settings_revision += 1
            self._save()

    def assert_settings_revision(self, expected_revision: int) -> None:
        if expected_revision != self.settings_revision:
            raise RevisionConflictError('application settings changed', details={
                'expected_settings_revision': expected_revision,
                'current_settings_revision': self.settings_revision,
            })

    def solver_environment_revision(self, current: dict) -> int:
        """Plan 56. The settings revision, moved on when the solver
        environment is not what it was when last asked."""
        seen, self._solver_environment_seen = (
            self._solver_environment_seen, current)
        if seen is not None and seen != current:
            self.settings_revision += 1
            self._save()
        return self.settings_revision

    def patch(self, values: dict, *, expected_revision: int | None = None) -> dict:
        """Store *values*, all or none. ``session_only`` names the ones the
        app has no setting for."""
        from . import settings_values
        self._follow_the_app()
        if expected_revision is not None:
            self.assert_settings_revision(expected_revision)
        settings, known = _app_settings()
        storing, refused = settings_values.check(
            {name: value for name, value in values.items() if name in known},
            settings)
        if refused:
            raise ValidationFailedError(
                '; '.join(refused.values()), details={'refused': refused})
        # DP-7283. Compared with what the app holds, not with what was
        # patched last: Preferences may have changed it since.
        held = settings.storedValues()
        storing = {name: value for name, value in storing.items()
                   if held.get(name) != value}
        session_only = {name: value for name, value in values.items()
                        if name not in known}
        changed = {**storing, **{
            name: value for name, value in session_only.items()
            if self.values.get(name) != value}}
        if storing:
            settings.storeValues(storing)
        self.values.update(session_only)
        for name in {*storing, *values} & known:
            value = storing.get(name, held.get(name))
            if value is None:
                self.values.pop(name, None)
            else:
                self.values[name] = value
        if changed:
            self.settings_revision += 1
            self._save()
        return {'changed_settings': sorted(changed),
                'used_at_next_start': sorted(
                    settings_values.READ_AT_START & set(storing)),
                'session_only': sorted(session_only), **self._record()}

    def _load(self) -> None:
        try:
            stored = json.loads(self.persistence_path.read_text(encoding='utf-8'))
        except (OSError, ValueError, json.JSONDecodeError):
            return
        if isinstance(stored, dict) and isinstance(stored.get('values'), dict):
            self.values = stored['values']
            self.settings_revision = int(stored.get('settings_revision', 0) or 0)

    def _save(self) -> None:
        if self.persistence_path is None:
            return
        self.persistence_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.persistence_path.with_suffix('.tmp')
        try:
            temporary.write_text(
                json.dumps(self._record(), indent=2, sort_keys=True) + '\n', encoding='utf-8')
            replace_retrying(temporary, self.persistence_path)
        finally:
            temporary.unlink(missing_ok=True)
