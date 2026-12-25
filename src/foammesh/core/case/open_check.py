"""DP-7259. Whether a case folder would open, asked while another is open.

The window closes the case on screen before it opens the next one, because
only one can be open. Everything that makes a file unusable is therefore read
here first: nothing is written, locked or kept, so the case that is open is
not touched. A refusal is raised as the open itself would raise it.

What only the open can find (another program's lock, a full disk) is not
looked for here; the window then opens the earlier case again.
"""
from __future__ import annotations

from pathlib import Path

from .model import CaseKind, classify_case
from .sidecar import storage_folder


def check_case_opens(path) -> None:
    """Raise why the case folder *path* would not open; None when it would."""
    path = Path(path).resolve()
    if not path.exists():
        raise FileNotFoundError(str(path))
    classification = classify_case(path)
    if classification.kind is CaseKind.INVALID:
        details = ('; '.join(classification.reasons)
                   or classification.kind.value)
        raise ValueError(f'cannot open case: {details}')
    if classification.kind is CaseKind.FOAMMESH_CASE:
        # DP-7757. A case made without the window may still keep them in the
        # case folder; the open moves them.
        check_settings(storage_folder(path))


def check_settings(storage: Path) -> None:
    """The checks ``Configurations.load`` makes of the stored settings. The
    stored shapes are left out: reading them takes long on a large case."""
    import yaml

    from foammesh.db.configurations import (
        FILE_NAME, ConfigurationReadError, Configurations,
        ConfigurationVersionError)
    from foammesh.db.configurations_schema import (
        CONFIGURATIONS_VERSION_KEY, CURRENT_CONFIGURATIONS_VERSION,
        migrateDocument, schema)
    from foammesh.db.file_db import readDocument
    from foammesh.support.simple_db.simple_schema import ValidationError

    settings = storage / FILE_NAME
    if not settings.is_file():
        raise ValueError('cannot open case in place: FoamMesh sidecar '
                         'configuration is missing')
    try:
        document = yaml.full_load(readDocument(settings))
        version = int(document.get(CONFIGURATIONS_VERSION_KEY, 0))
    except (OSError, KeyError, AttributeError, TypeError,
            yaml.YAMLError) as error:
        raise ValueError(f'cannot open case: its settings file '
                         f'({FILE_NAME}) cannot be read') from error
    if version != CURRENT_CONFIGURATIONS_VERSION:
        raise ConfigurationVersionError(version, CURRENT_CONFIGURATIONS_VERSION)
    try:
        Configurations(schema).validateData(
            migrateDocument(document, []), fillWithDefault=True)
    except ValidationError as error:
        raise ConfigurationReadError(settings, error) from error


__all__ = ['check_case_opens', 'check_settings']
