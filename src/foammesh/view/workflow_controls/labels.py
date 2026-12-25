"""How a stored value is spelled on screen.

DP-143 wrote the rule here, for the combos this package builds. DP-163 moved
it to `foammesh.core.naming`, because the title a field is shown under is
generated in `core.facade.fields` and was being spelled by a different rule --
`str.title()` -- so a form could read `Max Cpu Cores` above `Keep faceZones
whole`. The one rule now answers both. This module stays as the name the view
already imports it by.
"""
from __future__ import annotations

from foammesh.core.naming import (
    ACRONYMS, AXIS_LETTERS, EXACT_NAMES, PROPER_WORDS, humanise_option,
    split_words)
from foammesh.db.configurations_schema import (
    DEFAULT_LAYER_PATTERN_KEY, DEFAULT_WALLS_GROUP_KEY)

__all__ = ['ACRONYMS', 'AXIS_LETTERS', 'EXACT_NAMES', 'PROPER_WORDS',
           'humanise_option', 'setting_names', 'split_words']

#: What a group of stored settings is called where its stored name does not
#: say it.
_GROUPS = {'addLayers': 'Layers', 'meshQuality': 'Quality',
           'geometryPreparation': 'Preparation',
           'region': 'Regions', 'refinementSurfaces': 'Surface refinements',
           'refinementVolumes': 'Volume refinements',
           'vertices': 'Base grid vertices', 'blocks': 'Base grid blocks',
           'edges': 'Base grid edges', 'patches': 'Base grid patches',
           'mergePairs': 'Base grid merge pairs'}

#: DP-8205. What the program works out and keeps beside the settings. Nobody
#: sets it, so nobody is told that it changed.
_WORKED_OUT = ('surfaceIntent', DEFAULT_LAYER_PATTERN_KEY,
               DEFAULT_WALLS_GROUP_KEY)

#: DP-8846. The same, of the step that is open and the prepared geometry.
_WORKED_OUT_PATHS = frozenset({
    'step', 'geometryPreparation/decision',
    'geometryPreparation/geometryFingerprint',
    'geometryPreparation/acknowledgment', 'geometryPreparation/rulesVersion'})


def _group(stored: str) -> str:
    return _GROUPS.get(stored) or humanise_option(stored)


def setting_names(paths) -> list[str]:
    """The settings stored under *paths*, in the words of the pages.

    DP-7721. One line per setting ("Global sizing: Target size"), and one per
    table for its rows ("Surface sizes (2 rows)"), in the order given.
    """
    from foammesh.core.facade.fields import REGISTRY

    tables = {item.storage_path for item in REGISTRY.collections.values()}
    names: list[str] = []
    rows: dict[str, set] = {}
    for path in map(str, paths):
        if (path.split('/')[0] in _WORKED_OUT
                or path in _WORKED_OUT_PATHS):
            continue
        table = next((item for item in tables
                      if path == item or path.startswith(item + '/')), None)
        if table is None:
            field = REGISTRY.by_storage_path(path)
            *groups, last = path.split('/')
            title = str(getattr(field, 'title', '') or humanise_option(last))
            names.append(f'{_group(groups[-1])}: {title}' if groups
                         else title)
            continue
        name = _group(table.rsplit('/', 1)[-1])
        if name not in rows:
            rows[name] = set()
            names.append(name)
        rows[name].add(path[len(table) + 1:].split('/')[0])
    return [f'{name} ({len(rows[name])} rows)'
            if len(rows.get(name, ())) > 1 else name for name in names]
