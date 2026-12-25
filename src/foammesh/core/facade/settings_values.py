"""DP-7283. What a connected program may write into the app's settings.

Preferences offers only values the app can use; ``application.settings.patch``
takes whatever it is sent, and wrote a theme of ``12345`` into the
preferences file. Each app setting has its check here, against the choices
the app itself uses. ``None`` puts any of them back to its default.
"""
from __future__ import annotations

import math
import re
from pathlib import Path

from foammesh.settings.app_settings import (SHEET_MAXIMUM, SHEET_MINIMUM,
                                            THEMES, AppSettings, SettingKey)

#: The choices of ``view.theming.appearance``, which the facade does not import
#: (the DP-7283 test keeps the two the same).
SCALE_MIN, SCALE_MAX = 0.9, 1.5
DENSITIES = ('comfortable', 'compact')
FONTS = ('pretendard', 'system')
HIDPI_POLICIES = ('pass_through', 'round', 'round_prefer_floor', 'ceil', 'floor')

#: What FoamMesh keeps for itself in the same file.
THE_APPS_OWN = {SettingKey.FORMAT_VERSION, SettingKey.LAYOUT_VERSION,
                SettingKey.LAYOUT_BACKUP, SettingKey.GPU_PREFERENCE_STATE}

#: DP-7449. What is read when FoamMesh starts and not again: the answer of a
#: patch names these, since the open window goes on as it is.
READ_AT_START = {key.value for key in (
    SettingKey.SCALE, SettingKey.HIDPI_POLICY, SettingKey.LOCALE,
    SettingKey.USE_DEDICATED_GPU, SettingKey.LAST_MAIN_WINDOW_GEOMETRY,
    SettingKey.THREE_REGION_LAYOUT, SettingKey.DOCK_LAYOUT,
    SettingKey.SETTINGS_SHEET)}


def _is_number(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _is_whole(value, lowest=0) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool)
            and value >= lowest)


def _yes_no(value):
    return '' if isinstance(value, bool) else 'is true or false'


def _text(value):
    return '' if isinstance(value, str) else 'is text'


def _one_of(choices):
    """*choices*: the names, or a function that gives them when asked."""
    def check(value):
        names = tuple(choices() if callable(choices) else choices)
        return ('' if isinstance(value, str) and value in names
                else 'is one of: ' + ', '.join(names))
    return check


def _number(lowest, highest, *, or_zero=False):
    def check(value):
        if _is_number(value) and (lowest <= value <= highest
                                  or or_zero and value == 0):
            return ''
        return (f'is {"0 or " if or_zero else ""}a number from {lowest:g} '
                f'to {highest:g}')
    return check


def _scale(value):
    try:
        # The setting has been kept as text and as a number.
        number = float(value) if isinstance(value, str) else value
    except ValueError:
        number = None
    return _number(SCALE_MIN, SCALE_MAX)(number)


def _render_qualities():
    from foammesh.rendering.render_style import PRESETS
    return PRESETS


def _budget_policies():
    from foammesh.core.geometry.diagnostics.budget import BudgetPolicy
    return [policy.value for policy in BudgetPolicy]


def _qualification_modes():
    from foammesh.core.quality.qualification import QualificationMode
    return [mode.value for mode in QualificationMode]


def _units():
    from foammesh.core.geometry.units import UNIT_TO_M
    return UNIT_TO_M


def _folder(value):
    if isinstance(value, str) and (
            not value.strip()
            or Path(value.strip()).expanduser().is_absolute()):
        return ''
    return 'is the full path of a folder, or empty for the default'


def _work_folder(value):
    """DP-7792. A folder that cannot be made is refused, as Preferences
    refuses it."""
    refused = _folder(value)
    if refused or not value.strip():
        return refused
    from foammesh.core.case import project_files
    problem = project_files.work_folder_problem(value.strip())
    return f'is a folder FoamMesh can write into. {problem}' if problem else ''


def _seconds_or_no_limit(value):
    return '' if _is_whole(value) else 'is whole seconds, or 0 for no limit'


def _recent_cases(value):
    return ('' if isinstance(value, list) and all(
        isinstance(item, dict) and isinstance(item.get('path'), str)
        for item in value) else 'is a list of {path, last_opened}')


def _window_place(value):
    return ('' if isinstance(value, list) and len(value) == 4
            and all(_is_whole(item, -10 ** 6) for item in value)
            and min(value[2:]) > 0
            else 'is four whole numbers: x, y, width, height')


def _route(value):
    from foammesh.core.case import route
    if not isinstance(value, dict):
        return 'is {engine_id, target_solver}'
    engine, target = value.get('engine_id'), value.get('target_solver')
    if engine not in route.MESHERS or target not in route.TARGETS:
        return (f'has engine_id one of: {", ".join(route.MESHERS)}, and '
                f'target_solver one of: {", ".join(route.TARGETS)}')
    reason = route.refusal(engine, target)
    return f'is a pair that cannot be meshed: {reason}' if reason else ''


def _colour_standard(value):
    from foammesh.rendering import label_style
    from foammesh.support import colour_standard
    if not isinstance(value, dict):
        return 'is a record of scale, reverse, bands, range, legend and labels'
    used = colour_standard.normalise(value).to_record()
    for name, given in value.items():
        if name == 'labels':
            if (not isinstance(given, dict)
                    or given.get('font') not in label_style.FONTS
                    or given.get('size') not in label_style.SIZES):
                return ('has labels with font one of: '
                        f'{", ".join(label_style.FONTS)}, and size one of: '
                        f'{", ".join(label_style.SIZES)}')
        elif name not in used or used[name] != given:
            return f'cannot use {name} = {given!r}'
    return ''


def _record(described, **fields):
    """A record whose named members, when given, pass their own test."""
    def check(value):
        if isinstance(value, dict) and all(
                test(value[name]) for name, test in fields.items()
                if name in value):
            return ''
        return f'is {described}'
    return check


def _in(*choices):
    return lambda value: value in choices


def _bool(value):
    return isinstance(value, bool)


def _colour(value):
    return isinstance(value, str) and bool(
        re.fullmatch(r'#[0-9a-fA-F]{6}', value))


def _dict(value):
    return isinstance(value, dict)


def _names_to(test, described):
    return lambda value: ('' if isinstance(value, dict)
                          and all(isinstance(name, str) and test(item)
                                  for name, item in value.items())
                          else f'is {described}')


#: Setting -> what says why a value cannot be used ('' when it can). The
#: solver environment has its own checks (``solver_environment``).
CHECKS = {
    SettingKey.SCALE: _scale,
    SettingKey.DENSITY: _one_of(DENSITIES),
    SettingKey.UI_FONT: _one_of(FONTS),
    SettingKey.HIDPI_POLICY: _one_of(HIDPI_POLICIES),
    SettingKey.LOCALE: _one_of(('en',)),
    SettingKey.RECENT_DIRECTORY: _folder,
    SettingKey.RECENT_CASES: _recent_cases,
    SettingKey.RECENT_IMPORT_DIRECTORY: _folder,
    SettingKey.RECENT_IMPORT_UNIT: _one_of(_units),
    SettingKey.LAST_ROUTE: _route,
    SettingKey.WORK_FOLDER: _work_folder,
    SettingKey.LAST_MAIN_WINDOW_GEOMETRY: _window_place,
    SettingKey.THEME: _one_of(THEMES),
    SettingKey.OPENFOAM_PROFILE_ID: _text,
    SettingKey.OPENFOAM_STAGE_TIMEOUT: _seconds_or_no_limit,
    SettingKey.THREE_REGION_LAYOUT: _record(
        'a layout record: version, sizes, active_output, console, '
        'quality_views, view_menu',
        sizes=lambda sizes: sizes is None or (
            isinstance(sizes, list) and len(sizes) == 3
            and all(map(_is_whole, sizes))),
        active_output=lambda name: isinstance(name, str),
        console=_dict, quality_views=_dict, view_menu=_dict),
    SettingKey.DOCK_LAYOUT: _record(
        'a layout record: version, state, screens',
        state=lambda state: isinstance(state, str), screens=_dict),
    SettingKey.SETTINGS_SHEET: _record(
        'a record of mode (floating, pinned), side (left, right), width '
        f'({SHEET_MINIMUM} to {SHEET_MAXIMUM}, or null) and minimised',
        mode=_in('floating', 'pinned'), side=_in('left', 'right'),
        width=lambda width: width is None or (
            _is_whole(width, SHEET_MINIMUM) and width <= SHEET_MAXIMUM),
        minimised=_bool),
    SettingKey.DESKTOP_NOTIFICATIONS: _yes_no,
    SettingKey.VIEWPORT_RAIL: _record(
        'a record of rail and labels, each true or false',
        rail=_bool, labels=_bool),
    SettingKey.RESOURCE_METERS: _yes_no,
    SettingKey.SHOW_STEPS: _number(0.25, 10, or_zero=True),
    SettingKey.GRID_LINES: _record(
        'a record of slices (0, 1 or 3) and axis (x, y or z)',
        slices=lambda count: _is_whole(count) and count in (0, 1, 3),
        axis=_in('x', 'y', 'z')),
    SettingKey.SHORTCUTS: _names_to(
        lambda keys: isinstance(keys, list)
        and all(isinstance(key, str) for key in keys),
        'a record of command id: [keys]'),
    SettingKey.DIAGNOSTIC_BUDGET_POLICY: _one_of(_budget_policies),
    SettingKey.DIAGNOSTIC_BUDGET_MAX_SECONDS: _number(1, 24 * 3600),
    SettingKey.GEOMETRY_QUALIFICATION_MODE: _one_of(_qualification_modes),
    SettingKey.MESH_LINE_STYLE: _record(
        'a record of opacity (0 to 1), color (#rrggbb) and width (above 0)',
        opacity=lambda value: _is_number(value) and 0 <= value <= 1,
        color=_colour, width=lambda value: _is_number(value) and value > 0),
    SettingKey.VIEWPORT_BACKGROUND: _record(
        'a record of bottom and top, each a colour as #rrggbb',
        bottom=_colour, top=_colour),
    SettingKey.RENDER_QUALITY: _one_of(_render_qualities),
    SettingKey.USE_DEDICATED_GPU: _yes_no,
    SettingKey.LOCAL_API_ENABLED: _yes_no,
    SettingKey.STEP_RIBBON: _record(
        'a record of numbers_only, colour_by_state and show_locks, each true '
        'or false',
        numbers_only=_bool, colour_by_state=_bool, show_locks=_bool),
    SettingKey.COLOUR_STANDARD: _colour_standard,
    SettingKey.MESH_RESOURCES: _record(
        'a record of mode (auto, serial, parallel) and cores (0 or more)',
        mode=_in(*AppSettings.MESH_RESOURCE_MODES), cores=_is_whole),
    SettingKey.SHOW_MESH_SETTINGS_ON_OPEN: _yes_no,
    SettingKey.FLOW_PROGRAMS: _names_to(
        lambda path: isinstance(path, str),
        'a record of program name: program path'),
}


def check(values: dict, settings) -> tuple[dict, dict]:
    """``(what to store, {name: why it is refused})`` for app settings.

    The solver environment's keys are checked together, as Preferences checks
    them: naming another WSL machine also forgets the old one's user and
    OpenFOAM path.
    """
    from foammesh.core import solver_environment
    keys = {key.value: key for key in SettingKey}
    solver = {key.value: name for name, key in
              AppSettings.SOLVER_ENVIRONMENT_KEYS.items()}
    storing, refused = {}, {}
    for name, value in values.items():
        if keys[name] in THE_APPS_OWN:
            refused[name] = f'{name} is kept by FoamMesh itself'
        elif name not in solver:
            reason = '' if value is None else CHECKS[keys[name]](value)
            if reason:
                refused[name] = f'{name} {reason}'
            else:
                storing[name] = value
    given = {solver[name]: value for name, value in values.items()
             if name in solver}
    if given:
        clean, _after, refusals = solver_environment.check_change(
            given, settings)
        stored_as = {short: name for name, short in solver.items()}
        for refusal in refusals:
            refused[stored_as[refusal.key]] = refusal.text
        for short, value in clean.items():
            # Empty forgets the key, as Preferences does.
            storing[stored_as[short]] = None if value == '' else value
    return storing, refused
