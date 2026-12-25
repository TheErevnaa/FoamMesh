#!/usr/bin/env python
# -*- coding: utf-8 -*-

import contextlib
import copy
from enum import Enum
import functools
import logging
import os
import re
import threading
import time
from pathlib import Path
from datetime import datetime, timezone

import yaml
from PySide6.QtCore import QLocale, QRect

from foammesh.support import shares

#: libyaml's emitter when PyYAML was built with it (same output, faster).
_DUMPER = getattr(yaml, 'CDumper', yaml.Dumper)
#: And its parser: the same values, read in a tenth of the time.
_LOADER = getattr(yaml, 'CFullLoader', yaml.FullLoader)

logger = logging.getLogger(__name__)

SETTINGS_FILE_NAME = 'foammesh.settings.yaml'
#: DP-7236. Where a damaged file is kept when the defaults take its place.
UNREADABLE_FILE_NAME = SETTINGS_FILE_NAME + '.unreadable'
#: How long a write waits for another FoamMesh window's; both take a few ms.
LOCK_WAIT_SECONDS = 1.0

FORMAT_VERSION = 1
#: Plan 43 LY3. Raised from 1 (1.1) when the settings column became a sheet.
#: A layout saved under an older version is not applied: it is kept under
#: ``layout_backup`` for one release and the standard layout opens.
LAYOUT_VERSION = 2
SHEET_MINIMUM = 280
SHEET_MAXIMUM = 960
RECENT_PROJECTS_NUMBER = 50
#: The theme names ``ThemeMode`` has.
THEMES = ('system', 'light', 'dark')


class SettingKey(Enum):
    FORMAT_VERSION = 'format_version'
    SCALE = 'display_scale'
    DENSITY = 'ui_density'
    UI_FONT = 'ui_font'
    HIDPI_POLICY = 'hidpi_rounding_policy'
    LOCALE = 'default_language'
    RECENT_DIRECTORY = 'recent_directory'
    RECENT_CASES = 'recent_cases'
    RECENT_IMPORT_DIRECTORY = 'recent_import_directory'
    RECENT_IMPORT_UNIT = 'recent_import_unit'
    # Plan 54 R1. The target and mesher of the last case made: the default
    # of the next project sheet ({engine_id, target_solver}).
    LAST_ROUTE = 'last_route'
    # Plan 54 Addendum A (A3). Where a project file is unpacked while it is
    # open; '' is %LOCALAPPDATA%\FoamMesh\work.
    WORK_FOLDER = 'work_folder'
    LAST_MAIN_WINDOW_GEOMETRY = 'LAST_MAIN_WINDOW_GEOMETRY'
    THEME = 'theme'
    OPENFOAM_PROFILE_ID = 'openfoam_profile_id'
    OPENFOAM_WSL_DISTRO = 'openfoam_wsl_distro'
    OPENFOAM_WSL_USER = 'openfoam_wsl_user'
    OPENFOAM_BASHRC = 'openfoam_bashrc'
    OPENFOAM_STAGE_TIMEOUT = 'openfoam_stage_timeout'
    # Plan 56. The solver environment's keys older versions do not have; the
    # WSL machine, its user and the bashrc are the four keys above.
    SOLVER_EXEC_MODE = 'solver_exec_mode'
    SOLVER_WSL_MODE = 'solver_wsl_mode'
    SOLVER_GMSH = 'solver_gmsh'
    SOLVER_MAX_CORES = 'solver_max_cores'
    THREE_REGION_LAYOUT = 'three_region_layout'
    DOCK_LAYOUT = 'dock_layout'
    # Plan 43 LY3. The settings sheet (floating or pinned, side, widths), the
    # version of the saved layout, and the layout 1.1 saved, kept for one release.
    SETTINGS_SHEET = 'settings_sheet'
    LAYOUT_VERSION = 'layout_version'
    LAYOUT_BACKUP = 'layout_backup'
    DESKTOP_NOTIFICATIONS = 'desktop_notifications'
    # Plan 40 UXE2. Customise on the viewport rail: labels, rail shown.
    VIEWPORT_RAIL = 'viewport_rail'
    # Plan 57 TB3. View > Show resource usage: the CPU and RAM meters in the
    # title bar. A key of its own: the panel's was stored off by default.
    RESOURCE_METERS = 'resource_meters'
    # Plan 60. View > Show steps made by a connected program: the seconds
    # each step is held on screen (0 off, 0.25-10, default 1).
    SHOW_STEPS = 'show_steps'
    # Plan 58 GL. The base grid's lines in the viewport: {slices, axis}.
    GRID_LINES = 'grid_lines'
    # Plan 40 UXE1. Keys the user rebound: {command id: [keys]}.
    SHORTCUTS = 'shortcuts'
    # How surface diagnostics behave when a check overruns. See
    # foammesh.core.geometry.diagnostics.budget.
    DIAGNOSTIC_BUDGET_POLICY = 'diagnostic_budget_policy'
    DIAGNOSTIC_BUDGET_MAX_SECONDS = 'diagnostic_budget_max_seconds'
    # Whether geometry-fidelity and resolution verdicts gate anything, or only
    # report. See foammesh.core.quality.qualification.
    GEOMETRY_QUALIFICATION_MODE = 'geometry_qualification_mode'
    # DP-710. How interior mesh lines are drawn in the viewport.
    MESH_LINE_STYLE = 'mesh_line_style'
    # DP-701. The viewport gradient colours the user picked, if any.
    VIEWPORT_BACKGROUND = 'viewport_background'
    # DP-726. The viewport's Render quality preset.
    RENDER_QUALITY = 'render_quality'
    # GPUPREF. Use the dedicated GPU when available (default on) and what
    # FoamMesh wrote to Windows' per-app graphics preference.
    USE_DEDICATED_GPU = 'use_dedicated_gpu'
    GPU_PREFERENCE_STATE = 'gpu_preference_state'
    # Plan 46. Programs on this PC may connect to the open case (default off).
    LOCAL_API_ENABLED = 'local_api_enabled'
    # Plan 43 LY2. The step ribbon: numbers only, colour by state, show locks.
    STEP_RIBBON = 'step_ribbon'
    # Plan 43 LY12. The colour standard: scale, reverse, bands, range, legend,
    # label font and size. Absent means the app standard (Rainbow, Jet).
    COLOUR_STANDARD = 'colour_standard'
    # Plan 54 W1 (R0 decision 3, Q13 a). The header's mode and cores: this
    # machine's, not the case's; written into the case when a run starts.
    MESH_RESOURCES = 'mesh_resources'
    # Plan 54 W1 (Q13 a). Show the Mesh settings sheet when a project opens.
    SHOW_MESH_SETTINGS_ON_OPEN = 'show_mesh_settings_on_open'
    # DP-7039. Where FoamFlow and SU2Flow are, as the Export page's Open in
    # button last found them: {app id: program path}.
    FLOW_PROGRAMS = 'flow_programs'


from types import SimpleNamespace  # noqa: E402

#: Plan 43 §4. The colour standard; LY15 keeps the labels font and size in it.
COLOUR_STANDARD_KEY = SimpleNamespace(value='colour_standard')

#: The store every surface shares, as the GUI bootstrap names it.
#:
#: Only ``app.py`` used to call :meth:`AppSettings.load`, so a CLI, API or
#: headless process read an unloaded store and every ``_get`` raised. Callers
#: that wrapped the read in ``except Exception`` -- the diagnostic budget, and
#: then the qualification mode -- silently got their defaults instead of the
#: user's settings, which made those preferences GUI-only in practice and
#: quietly violated the parity rule they were created to satisfy.
DEFAULT_APP_NAME = 'FoamMesh'


#: Plan 45 boot. Several callers build a fresh ``AppSettings()`` for one read
#: (the runtime target, the qualification mode, the diagnostic budget), and a
#: case open makes dozens of those reads, each parsing the same 11 KB YAML file
#: (35 ms apiece, about 0.9 s of the GUI thread). The parse is kept against the
#: file's size and modification time and every caller still gets a copy of its
#: own, so one instance changing a value never shows in another.
_SETTINGS_CACHE: dict = {}


def _file_stamp(path):
    """What tells one version of the file from the next, or None: no file.

    Every write is a new file (DP-7236), so its number differs even when the
    size and the clock do not.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (os.path.normcase(os.path.abspath(path)), st.st_size,
            st.st_mtime_ns, st.st_ino)


def _patiently(action):
    """*action*, tried again for a moment while Windows says the file is in
    use: another window or a virus scanner has it open."""
    for seconds in (0.01, 0.02, 0.05, 0.1, 0.2):
        try:
            return action()
        except PermissionError:
            time.sleep(seconds)
    return action()


def _read_settings_file(path):
    key = _file_stamp(path)
    held = _SETTINGS_CACHE.get(key)
    if held is not None:
        return copy.deepcopy(held)

    def read():
        with open(path) as file:
            return file.read()

    loaded = yaml.load(_patiently(read), Loader=_LOADER)
    if key is not None:
        _SETTINGS_CACHE.clear()
        _SETTINGS_CACHE[key] = copy.deepcopy(loaded)
    return loaded


def _from_the_file(method):
    """DP-7236. The method works out a value from the stored one (the recent
    cases, a part of a record): it starts from the file as it is now, and no
    other window writes until the new value is in it."""
    @functools.wraps(method)
    def changing(self, *args, **kwargs):
        self._ensureLoaded()
        if self._settingsFile is None:                  # held in memory only
            return method(self, *args, **kwargs)
        with self._locked():
            self._refresh()
            return method(self, *args, **kwargs)
    return changing


class AppSettings:
    _settingsFile = None

    def __init__(self):
        self._settings = None

        self._settingsPath = None
        self._settingsFile = None
        #: DP-7236. What the file held when this store last read or wrote it,
        #: and its stamp then: what differs from it is this store's change.
        self._base = {}
        self._stamp = None
        self._baseFile = None
        self._busy = threading.RLock()
        self._lockDepth = 0
        self._fileProblem = ''

    def _ensureLoaded(self):
        """Load the shared store on first access outside the GUI bootstrap."""
        if self._settings is None:
            self.load(DEFAULT_APP_NAME)

    def load(self, name=DEFAULT_APP_NAME):
        self._settingsPath = Path.home() / f'.{name}'
        self._settingsFile = self._settingsPath / SETTINGS_FILE_NAME

        # DP-7236. A damaged file never stops a start: it is set aside and
        # the defaults are used. One that cannot be read is left alone, and
        # not written over either (see _refresh).
        stored, stamp = None, None
        try:
            stored, stamp = self._readStored()
        except OSError as error:
            logger.warning('%s could not be read: %s', self._settingsFile, error)
            self._fileProblem = (
                'The preferences file could not be read, so the standard '
                'preferences are used and changes to them are not kept: '
                f'{self._settingsFile}')
        self._baseFile = self._settingsFile
        self._stamp = stamp
        self._base = copy.deepcopy(stored) if stored is not None else {}
        if stored is None:
            self._settingsPath.mkdir(exist_ok=True)
            stored = {SettingKey.FORMAT_VERSION.value: FORMAT_VERSION}
        self._settings = stored

    def takeFileProblem(self) -> str:
        """DP-7236. Why the defaults took the place of the stored
        preferences, for the window to say; '' the next time, and when all
        is well."""
        problem, self._fileProblem = self._fileProblem, ''
        return problem

    def _readStored(self):
        """The file's settings and its stamp; ``(None, None)`` for none.

        A damaged file (not YAML, or not a mapping) is set aside. It is read
        again first: an older FoamMesh writes over the file in place, and may
        be halfway. OSError: the file is there and cannot be read.
        """
        for seconds in (0.05, 0.1, None):
            stamp = _file_stamp(self._settingsFile)
            if stamp is None:
                return None, None
            try:
                stored = _read_settings_file(self._settingsFile)
                if isinstance(stored, dict):
                    return stored, stamp
                reason = 'it holds no named settings'
            except FileNotFoundError:
                return None, None
            except OSError:
                raise
            except Exception as error:  # noqa: BLE001 - PyYAML raises many kinds
                reason = ' '.join(str(error).split())
            if seconds is not None:
                time.sleep(seconds)
        with self._locked():
            if _file_stamp(self._settingsFile) != stamp:
                return self._readStored()       # another window wrote it
            aside = Path(self._settingsFile).with_name(UNREADABLE_FILE_NAME)
            _patiently(lambda: os.replace(self._settingsFile, aside))
        logger.warning('%s is damaged (%s); it is kept as %s',
                       self._settingsFile, reason, aside.name)
        self._fileProblem = (
            'The preferences file was damaged, so the standard preferences '
            f'are used. The damaged file is kept as {aside}')
        return None, None

    @contextlib.contextmanager
    def _locked(self):
        """Hold the file against every other FoamMesh window and thread.

        A folder that cannot be locked, or a lock held too long, does not
        lose the choice: the write goes ahead, and is still whole.
        """
        with self._busy:
            lock = None
            if not self._lockDepth:
                from filelock import FileLock, Timeout
                lock = FileLock(f'{self._settingsFile}.lock')
                try:
                    lock.acquire(timeout=LOCK_WAIT_SECONDS, poll_interval=0.01)
                except (OSError, NotImplementedError, Timeout) as error:
                    logger.warning('the preferences are written without a '
                                   'lock: %s', error)
                    lock = None
            self._lockDepth += 1
            try:
                yield
            finally:
                self._lockDepth -= 1
                if lock is not None:
                    lock.release()

    def _refresh(self) -> bool:
        """Take in what another window (or another store of this program)
        wrote since; what this store changed and has not written yet stays.

        False when the file is there and cannot be read: it must not be
        written over then.
        """
        if self._settingsFile is None:                  # held in memory only
            return True
        if self._baseFile != self._settingsFile:
            self._baseFile, self._base, self._stamp = self._settingsFile, {}, None
        stamp = _file_stamp(self._settingsFile)
        if stamp is not None and stamp == self._stamp:
            return True
        try:
            stored, stamp = self._readStored()
        except OSError as error:
            logger.warning('%s could not be read, so it is not changed: %s',
                           self._settingsFile, error)
            return False
        if stored is None:
            # Gone, or damaged since: what is held here is written whole.
            self._base, self._stamp, self._fileProblem = {}, None, ''
            return True
        merged = copy.deepcopy(stored)
        for name in self._base:
            if name not in self._settings:
                merged.pop(name, None)
        for name, value in self._settings.items():
            if name not in self._base or self._base[name] != value:
                merged[name] = value
        self._settings, self._base, self._stamp = merged, stored, stamp
        return True

    def settingsPath(self) -> Path:
        assert self._settingsPath is not None, 'AppSettings.load() must be called first'
        return self._settingsPath

    def getRecentLocation(self):
        """The folder the next case is proposed in: the project folder of
        the program that started FoamMesh (Plan 57), else the last project
        folder -- never its ``FoamMesh`` subfolder (DP-7019)."""
        from foammesh.core.case import project
        host = project.host_project()
        if host is not None:
            return str(host)
        held = self._get(SettingKey.RECENT_DIRECTORY) or str(Path.home())
        # DP-7472. A share is not asked here; who needs to know what the
        # folder holds asks on a worker thread.
        return held if shares.on_share(held) \
            else str(project.project_root(held))

    def getRecentProjects(self):
        return [item['path'] for item in self.getRecentCases()]

    def getRecentCases(self):
        """Return validated structured recent-project records. The working
        folder of a project file is none: up to 1.1.18 one could be listed,
        and it cannot be opened (DP-8547)."""
        from foammesh.core.case.project import is_working_folder
        records = []
        stored = self._get(SettingKey.RECENT_CASES, [])
        for item in stored if isinstance(stored, list) else ():
            if isinstance(item, dict) and isinstance(item.get('path'), str):
                path = item['path']
                opened = item.get('last_opened')
                if is_working_folder(path):
                    continue
            else:
                continue
            records.append({
                'path': path,
                'display_name': str(item.get('display_name') or '')
                                or Path(path).name or path,
                'last_opened': opened,
            })
        return records[:RECENT_PROJECTS_NUMBER]

    @_from_the_file
    def updateRecents(self, path, new=False):
        # DP-7472. The cases listed already are compared by their text: one
        # on a share that is gone held the window 21 seconds for each look.
        path = Path(shares.full_path(path))
        if new:
            from foammesh.core.case.project import project_of_version
            self._settings[SettingKey.RECENT_DIRECTORY.value] = str(
                project_of_version(path) or path.parent)

        p = str(path)
        recentCases = [item for item in self.getRecentCases()
                       if shares.same_text(item['path']) != shares.same_text(p)]
        recentCases.insert(0, {
            'path': p,
            'display_name': path.name or p,
            'last_opened': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        })
        self._settings[SettingKey.RECENT_CASES.value] = recentCases[:RECENT_PROJECTS_NUMBER]
        self._save()

    @_from_the_file
    def clearRecents(self):
        self._settings[SettingKey.RECENT_CASES.value] = []
        self._save()

    @_from_the_file
    def removeRecent(self, path):
        targets = {shares.same_text(path),
                   shares.same_text(shares.full_path(path))}      # DP-7472
        self._settings[SettingKey.RECENT_CASES.value] = [
            item for item in self.getRecentCases()
            if shares.same_text(item['path']) not in targets]
        self._save()

    def getRecentImportDirectory(self):
        return (self._get(SettingKey.RECENT_IMPORT_DIRECTORY)
                or str(Path.home()))

    def updateRecentImportDirectory(self, path):
        self._set(SettingKey.RECENT_IMPORT_DIRECTORY, str(path))

    def getRecentImportUnit(self):
        """Default import unit. Millimetres, because most CAD exports are.

        The suggestion heuristic overrides this as soon as a file is chosen;
        this is only what the combo reads before there is anything to measure.
        """
        return self._get(SettingKey.RECENT_IMPORT_UNIT, 'mm')

    def updateRecentImportUnit(self, unit):
        self._set(SettingKey.RECENT_IMPORT_UNIT, str(unit))

    def getLastRoute(self):
        """Plan 54 R1. ``{engine_id, target_solver}`` of the last case made,
        or None before any was (the sheet then offers OpenFOAM +
        snappyHexMesh; ``core.case.route.resolve`` decides)."""
        held = self._get(SettingKey.LAST_ROUTE, None)
        if not isinstance(held, dict):
            return None
        return {'engine_id': str(held.get('engine_id') or ''),
                'target_solver': str(held.get('target_solver') or '')}

    def updateLastRoute(self, engine_id, target_solver):
        self._set(SettingKey.LAST_ROUTE, {
            'engine_id': str(engine_id), 'target_solver': str(target_solver)})

    def getWorkFolder(self) -> str:
        """Plan 54 Addendum A (A3). The working-folder root the user chose
        in Preferences; '' for the default (``core.case.project_files
        .work_root`` turns it into a folder)."""
        held = self._get(SettingKey.WORK_FOLDER, '')
        return held if isinstance(held, str) else ''

    def setWorkFolder(self, path) -> None:
        self._set(SettingKey.WORK_FOLDER, str(path or '').strip())

    def getFlowProgram(self, app_id: str) -> str:
        """DP-7039. The FoamFlow or SU2Flow program the Export page's Open
        in button last used; '' when none was chosen."""
        held = self._get(SettingKey.FLOW_PROGRAMS, {})
        value = held.get(app_id, '') if isinstance(held, dict) else ''
        return value if isinstance(value, str) else ''

    @_from_the_file
    def setFlowProgram(self, app_id: str, path) -> None:
        held = self._get(SettingKey.FLOW_PROGRAMS, {})
        held = dict(held) if isinstance(held, dict) else {}
        held[str(app_id)] = str(path or '').strip()
        self._set(SettingKey.FLOW_PROGRAMS, held)

    #: Plan 54 W1. The modes a run can be asked for (``mesh/execution/mode``).
    MESH_RESOURCE_MODES = ('auto', 'serial', 'parallel')

    def getMeshResources(self):
        """Plan 54 W1 (R0 decision 3). ``{mode, cores}`` this machine runs
        with, or None before any was set (the case's own values are then
        the first suggestion). ``cores`` 0 means no ceiling (Auto)."""
        held = self._get(SettingKey.MESH_RESOURCES, None)
        if not isinstance(held, dict):
            return None
        mode = str(held.get('mode') or 'auto').lower()
        if mode not in self.MESH_RESOURCE_MODES:
            mode = 'auto'
        try:
            cores = max(0, int(held.get('cores') or 0))
        except (TypeError, ValueError):
            cores = 0
        return {'mode': mode, 'cores': cores}

    def setMeshResources(self, mode, cores):
        mode = str(mode or 'auto').lower()
        if mode not in self.MESH_RESOURCE_MODES:
            raise ValueError(f'mode is one of {self.MESH_RESOURCE_MODES}')
        return self._set(SettingKey.MESH_RESOURCES, {
            'mode': mode, 'cores': max(0, int(cores or 0))})

    def getShowMeshSettingsOnOpen(self) -> bool:
        """Plan 54 W1 (Q13 a). Off by default: no sheet blocks an open."""
        return bool(self._get(SettingKey.SHOW_MESH_SETTINGS_ON_OPEN, False))

    def setShowMeshSettingsOnOpen(self, shown) -> bool:
        return self._set(SettingKey.SHOW_MESH_SETTINGS_ON_OPEN, bool(shown))

    def getLastMainWindowGeometry(self) -> QRect:
        try:
            x, y, width, height = map(int, self._get(
                SettingKey.LAST_MAIN_WINDOW_GEOMETRY, ()))
        except (TypeError, ValueError):                 # none yet, or damaged
            x, y, width, height = 200, 100, 1280, 770
        return QRect(x, y, width, height)

    def updateLastMainWindowGeometry(self, geometry: QRect):
        self._set(SettingKey.LAST_MAIN_WINDOW_GEOMETRY, [geometry.x(), geometry.y(), geometry.width(), geometry.height()]
                  )

    def getThreeRegionLayout(self):
        """Return only a valid current-schema three-region layout record.

        FoamMesh is a new-build application.  Obsolete sidebar and dock keys
        are deliberately not interpreted or migrated.

        DP-134.  Schema 1 wrote the splitter's sizes on every close, whether or
        not anyone had touched the handle, so a width the clamp merely happened
        to produce came back looking like a width someone had chosen -- and,
        being honoured, could never widen again.  Schema 2 records sizes only
        for a handle that was actually dragged.  A schema 1 record is therefore
        dropped rather than migrated: its sizes carry no intent to preserve.
        """
        value = self._get(SettingKey.THREE_REGION_LAYOUT, {})
        if not isinstance(value, dict) or value.get('version') != 2:
            return {'version': 2, 'sizes': None, 'active_output': 'mesh'}
        sizes = value.get('sizes')
        if (not isinstance(sizes, (list, tuple)) or len(sizes) != 3
                or any(not isinstance(item, int) or item < 0
                       for item in sizes)):
            sizes = None
        active_output = str(value.get('active_output') or 'mesh')
        return {
            'version': 2,
            'sizes': list(sizes) if sizes is not None else None,
            'active_output': active_output,
        }

    @_from_the_file
    def updateThreeRegionLayout(self, *, sizes, active_output: str):
        """Record the layout.  ``sizes`` is ``None`` unless a drag chose them.

        DP-134.  Handing this the splitter's current sizes unconditionally is
        what froze Region A at whatever the clamp last produced, so the caller
        now has to say that a person moved the handle.
        """
        if sizes is None:
            values = None
        else:
            values = [int(value) for value in sizes]
            if len(values) != 3 or any(value < 0 for value in values):
                raise ValueError('three-region layout requires three non-negative sizes')
        record = {
            'version': 2,
            'sizes': values,
            'active_output': str(active_output or 'mesh'),
        }
        # Plan 43 LY4: the console's choices live beside the sizes and
        # survive a layout update.
        previous = self._get(SettingKey.THREE_REGION_LAYOUT, {})
        if isinstance(previous, dict) and isinstance(
                previous.get('console'), dict):
            record['console'] = previous['console']
        # Plan 43 LY10: and so do the quality views.
        if isinstance(previous, dict) and isinstance(
                previous.get('quality_views'), dict):
            record['quality_views'] = previous['quality_views']
        if isinstance(previous, dict) and isinstance(
                previous.get('view_menu'), dict):
            record['view_menu'] = previous['view_menu']
        return self._set(SettingKey.THREE_REGION_LAYOUT, record)

    def getConsoleLayout(self) -> dict:
        """Plan 43 LY4. The reader's console choices, kept in the
        ``console`` member of the three-region record (per user, never in a
        project). A missing or bad record is the standard layout."""
        value = self._get(SettingKey.THREE_REGION_LAYOUT, {})
        console = value.get('console') if isinstance(value, dict) else None
        return dict(console) if isinstance(console, dict) else {}

    @_from_the_file
    def updateConsoleLayout(self, console: dict):
        value = self._get(SettingKey.THREE_REGION_LAYOUT, {})
        record = dict(value) if isinstance(value, dict) else {}
        record.setdefault('version', 2)
        record.setdefault('sizes', None)
        record.setdefault('active_output', 'mesh')
        record['console'] = dict(console)
        return self._set(SettingKey.THREE_REGION_LAYOUT, record)

    def getDesktopNotifications(self) -> bool:
        """Plan 40 UXC4. Opt-in: a desktop notification when a run ends unfocused."""
        return bool(self._get(SettingKey.DESKTOP_NOTIFICATIONS, False))

    def updateDesktopNotifications(self, enabled):
        return self._set(SettingKey.DESKTOP_NOTIFICATIONS, bool(enabled))

    def getMeshQualityViews(self) -> dict:
        """Plan 43 LY10. ``{'layout': 'B', 'worst_values': True, 'caption':
        True}``, kept in the ``quality_views`` member of the three-region
        record (per user, never in a project). A missing or damaged record
        gives the defaults: layout B, the worst values and the caption on."""
        whole = self._get(SettingKey.THREE_REGION_LAYOUT, {})
        value = whole.get('quality_views') if isinstance(whole, dict) else None
        value = value if isinstance(value, dict) else {}
        layout = str(value.get('layout') or 'B').upper()
        return {
            'layout': layout if layout in ('A', 'B', 'C') else 'B',
            'worst_values': bool(value.get('worst_values', True)),
            'caption': bool(value.get('caption', True)),
        }

    @_from_the_file
    def updateMeshQualityViews(self, **changes):
        whole = self._get(SettingKey.THREE_REGION_LAYOUT, {})
        record = dict(whole) if isinstance(whole, dict) else {}
        record.setdefault('version', 2)
        record.setdefault('sizes', None)
        record.setdefault('active_output', 'mesh')
        current = self.getMeshQualityViews()
        current.update(changes)
        record['quality_views'] = current
        return self._set(SettingKey.THREE_REGION_LAYOUT, record)

    def getDockLayout(self):
        """Plan 40 UXC3. The saved dock arrangement, or ``None``.

        ``{'state': <base64 of the Qt-ADS state>, 'screens': {dock: screen}}``.
        Anything unreadable is dropped, so a damaged record opens the default
        layout rather than an error. Plan 43 LY3: only a record of the
        current ``LAYOUT_VERSION`` is applied.
        """
        value = self._get(SettingKey.DOCK_LAYOUT, None)
        if (not isinstance(value, dict)
                or value.get('version') != LAYOUT_VERSION
                or not isinstance(value.get('state'), str)
                or not value['state']):
            return None
        screens = value.get('screens')
        if not isinstance(screens, dict):
            screens = {}
        return {'version': LAYOUT_VERSION, 'state': value['state'],
                'screens': {str(k): str(v) for k, v in screens.items()}}

    def updateDockLayout(self, record):
        """Store the dock arrangement; ``None`` forgets it (Reset layout)."""
        if record is None:
            return self._set(SettingKey.DOCK_LAYOUT, None)
        return self._set(SettingKey.DOCK_LAYOUT, {
            'version': LAYOUT_VERSION,
            'state': str(record['state']),
            'screens': {str(k): str(v)
                        for k, v in dict(record.get('screens') or {}).items()},
        })

    @_from_the_file
    def migrateLayout(self) -> bool:
        """Plan 43 LY3. Raise the saved-layout version; True when a note is due.

        A layout saved by 1.1 (dock arrangement, region sizes) belongs to the
        old three-column window. It is moved to ``layout_backup`` (kept for one
        release) and forgotten, so the standard layout opens. The note is due
        only for someone who had a layout: a first start has nothing to
        explain. Called once at start; the second call returns False.
        """
        self._ensureLoaded()
        if self._settings.get(SettingKey.LAYOUT_VERSION.value) == LAYOUT_VERSION:
            return False
        old = {key.value: self._settings[key.value]
               for key in (SettingKey.DOCK_LAYOUT,
                           SettingKey.THREE_REGION_LAYOUT)
               if self._settings.get(key.value) is not None}
        due = bool(old)
        if due:
            self._settings[SettingKey.LAYOUT_BACKUP.value] = old
            for name in old:
                self._settings.pop(name, None)
        self._settings[SettingKey.LAYOUT_VERSION.value] = LAYOUT_VERSION
        self._save()
        return due

    def getSettingsSheet(self) -> dict:
        """Plan 43 LY3. How the settings sheet is shown.

        ``{'mode': 'floating'|'pinned', 'side': 'left'|'right', 'width': int
        or None, 'minimised': bool}``. Anything unreadable falls back to
        the standard (floating, left, no chosen width), field by field.
        """
        value = self._get(SettingKey.SETTINGS_SHEET, None)
        record = {'mode': 'floating', 'side': 'left', 'width': None,
                  'minimised': False}
        if not isinstance(value, dict):
            return record
        if value.get('mode') in ('floating', 'pinned'):
            record['mode'] = value['mode']
        if value.get('side') in ('left', 'right'):
            record['side'] = value['side']
        width = value.get('width')
        if isinstance(width, int) and not isinstance(width, bool):
            record['width'] = min(max(width, SHEET_MINIMUM), SHEET_MAXIMUM)
        # Each page had a width of its own; the widest is now every page's
        # (the next write leaves the old record out).
        memory = value.get('memory')
        widths = [v for v in (memory.values() if isinstance(memory, dict) else ())
                  if isinstance(v, int) and not isinstance(v, bool)]
        if widths:
            record['width'] = min(max(max(widths), SHEET_MINIMUM), SHEET_MAXIMUM)
        if isinstance(value.get('minimised'), bool):
            record['minimised'] = value['minimised']
        return record

    def updateSettingsSheet(self, record):
        """Store the settings sheet's choices (see ``getSettingsSheet``)."""
        if record is None:
            return self._set(SettingKey.SETTINGS_SHEET, None)
        return self._set(SettingKey.SETTINGS_SHEET, {
            'mode': str(record.get('mode', 'floating')),
            'side': str(record.get('side', 'left')),
            'width': record.get('width'),
            'minimised': bool(record.get('minimised', False)),
        })

    def getViewportRail(self) -> dict:
        """Plan 40 UXE2. What *Customise* set on the viewport rail.

        ``{'rail': bool, 'labels': bool}``; a missing or damaged record gives
        the defaults (rail shown, icons only).
        """
        value = self._get(SettingKey.VIEWPORT_RAIL, None)
        record = {'rail': True, 'labels': False}
        if isinstance(value, dict):
            for key in record:
                if isinstance(value.get(key), bool):
                    record[key] = value[key]
        return record

    def updateViewportRail(self, record):
        """Store the rail's *Customise* choices."""
        return self._set(SettingKey.VIEWPORT_RAIL, {
            'rail': bool(record.get('rail', True)),
            'labels': bool(record.get('labels', False))})

    def getResourceMeters(self) -> bool:
        """Whether the title bar shows the CPU and RAM meters (default on)."""
        return self._get(SettingKey.RESOURCE_METERS, True) is not False

    def updateResourceMeters(self, shown):
        return self._set(SettingKey.RESOURCE_METERS, bool(shown))

    def getShowSteps(self) -> float:
        """Plan 60. Seconds each step a connected program takes is held on
        screen: 0 is off, at most 10, default 1."""
        value = self._get(SettingKey.SHOW_STEPS, 1.0)
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            return 1.0
        if seconds != seconds or seconds < 0:
            return 1.0
        return min(seconds, 10.0)

    def updateShowSteps(self, seconds):
        return self._set(SettingKey.SHOW_STEPS, float(seconds))

    def getGridLines(self) -> dict:
        """How many slices the base grid is drawn on (0, 1 or 3), and the
        axis of the one slice."""
        value = self._get(SettingKey.GRID_LINES, None)
        value = value if isinstance(value, dict) else {}
        slices, axis = value.get('slices'), value.get('axis')
        return {'slices': slices if slices in (0, 1, 3) else 3,
                'axis': axis if axis in ('x', 'y', 'z') else 'y'}

    def updateGridLines(self, slices: int, axis: str):
        return self._set(SettingKey.GRID_LINES,
                         {'slices': int(slices), 'axis': str(axis)})

    def getShortcuts(self) -> dict:
        """Plan 40 UXE1. The keys the user rebound, ``{command id: [keys]}``.

        A damaged record gives ``{}`` and a damaged entry is dropped alone.
        """
        value = self._get(SettingKey.SHORTCUTS, None)
        if not isinstance(value, dict):
            return {}
        return {str(key): [str(k) for k in keys if isinstance(k, str)]
                for key, keys in value.items() if isinstance(keys, list)}

    def updateShortcuts(self, record):
        """Store the rebound keys; commands left at their default are absent."""
        return self._set(SettingKey.SHORTCUTS, {
            str(key): [str(k) for k in keys]
            for key, keys in dict(record).items()})

    def getMeshLineStyle(self) -> dict:
        """DP-710. The Mesh lines opacity, colour and width the user chose.

        Anything unreadable is dropped key by key, so one bad value cannot
        take the other two with it; the viewport clamps what it is given.
        """
        value = self._get(SettingKey.MESH_LINE_STYLE, {})
        if not isinstance(value, dict):
            return {}
        style = {}
        for key in ('opacity', 'width'):
            try:
                style[key] = float(value[key])
            except (KeyError, TypeError, ValueError):
                pass
        if isinstance(value.get('color'), str):
            style['color'] = value['color']
        return style

    def updateMeshLineStyle(self, *, opacity: float, color: str, width: float):
        return self._set(SettingKey.MESH_LINE_STYLE, {
            'opacity': float(opacity), 'color': str(color),
            'width': float(width)})

    def getViewportBackground(self) -> dict:
        """DP-701. The gradient ends the user picked, as ``#rrggbb``.

        Keys are ``bottom`` and ``top``; an end never picked, or stored in a
        form this cannot read, is left out so the theme's colour shows.
        """
        value = self._get(SettingKey.VIEWPORT_BACKGROUND, {})
        if not isinstance(value, dict):
            return {}
        return {key: value[key] for key in ('bottom', 'top')
                if isinstance(value.get(key), str)
                and re.fullmatch(r'#[0-9a-fA-F]{6}', value[key])}

    @_from_the_file
    def updateViewportBackground(self, *, bottom: str | None = None,
                                 top: str | None = None):
        value = dict(self.getViewportBackground())
        if bottom is not None:
            value['bottom'] = str(bottom)
        if top is not None:
            value['top'] = str(top)
        return self._set(SettingKey.VIEWPORT_BACKGROUND, value)

    def clearViewportBackground(self):
        """DP-739. Forget the picked gradient; the theme's shows again."""
        return self._set(SettingKey.VIEWPORT_BACKGROUND, {})

    def getColourStandard(self):
        """Plan 43 LY12. The user's saved colour standard, or ``None``."""
        value = self._get(SettingKey.COLOUR_STANDARD, None)
        if not isinstance(value, dict):
            return None
        # The labels font and size (LY15) share the record but are not part
        # of the colour standard.
        record = {k: v for k, v in value.items() if k != 'labels'}
        return record or None

    @_from_the_file
    def updateColourStandard(self, record):
        from foammesh.support import colour_standard
        stored = self._get(SettingKey.COLOUR_STANDARD, None)
        merged = colour_standard.normalise(record).to_record()
        if isinstance(stored, dict) and 'labels' in stored:
            merged['labels'] = stored['labels']
        return self._set(SettingKey.COLOUR_STANDARD, merged)

    @_from_the_file
    def clearColourStandard(self):
        """Remove the user's entry: the app standard shows again."""
        self._ensureLoaded()
        stored = self._settings.get(SettingKey.COLOUR_STANDARD.value)
        if stored is None:
            return False
        if isinstance(stored, dict) and 'labels' in stored:
            self._settings[SettingKey.COLOUR_STANDARD.value] = {
                'labels': stored['labels']}
        else:
            del self._settings[SettingKey.COLOUR_STANDARD.value]
        self._save()
        return True

    def getRenderQuality(self) -> str:
        """DP-726. ``performance``, ``balanced`` or ``quality``."""
        from foammesh.rendering import render_style
        value = self._get(SettingKey.RENDER_QUALITY, render_style.DEFAULT_PRESET)
        return value if value in render_style.PRESETS else render_style.DEFAULT_PRESET

    def updateRenderQuality(self, name: str):
        from foammesh.rendering import render_style
        return self._set(SettingKey.RENDER_QUALITY,
                         render_style.quality(name).name)

    def getOpenFoamRuntime(self):
        try:
            stage_timeout = max(0, int(
                self._get(SettingKey.OPENFOAM_STAGE_TIMEOUT, 0)))
        except (TypeError, ValueError):                 # damaged: no limit
            stage_timeout = 0
        return {
            'profile_id': self._get(
                SettingKey.OPENFOAM_PROFILE_ID,
                'wsl-ubuntu22-openfoam-13' if os.name == 'nt'
                else 'native-path-openfoam'),
            'wsl_distro': self._get(
                SettingKey.OPENFOAM_WSL_DISTRO) or 'OpenFOAM13Runtime',
            'wsl_user': self._get(
                SettingKey.OPENFOAM_WSL_USER) or 'foamuser',
            'bashrc': self._get(
                SettingKey.OPENFOAM_BASHRC) or '/opt/openfoam13/etc/bashrc',
            # Plan 50 IP2 (DP-6230): no limit unless the user sets one. An
            # hour was a hidden cell cap on a large far field.
            'stage_timeout': stage_timeout,
        }

    def hasOpenFoamRuntime(self) -> bool:
        """Whether a runtime has been stored, by Preferences or by detection."""
        return bool(self._get(SettingKey.OPENFOAM_WSL_DISTRO))

    #: Plan 56. The solver environment (``core/solver_environment.py``): its
    #: key names, and where each is stored.
    SOLVER_ENVIRONMENT_KEYS = {
        'exec_mode': SettingKey.SOLVER_EXEC_MODE,
        'wsl_mode': SettingKey.SOLVER_WSL_MODE,
        'wsl_distro': SettingKey.OPENFOAM_WSL_DISTRO,
        'wsl_user': SettingKey.OPENFOAM_WSL_USER,
        'bashrc': SettingKey.OPENFOAM_BASHRC,
        'gmsh': SettingKey.SOLVER_GMSH,
        'max_cores': SettingKey.SOLVER_MAX_CORES,
    }

    def getSolverEnvironment(self) -> dict:
        """The stored keys as they are; a key nobody set is left out."""
        found = {name: self._get(key)
                 for name, key in self.SOLVER_ENVIRONMENT_KEYS.items()}
        return {name: value for name, value in found.items()
                if value not in (None, '')}

    @_from_the_file
    def updateSolverEnvironment(self, values: dict) -> bool:
        """Store the given keys; an empty value forgets the key. Keys not
        given keep their value. Checking them is the caller's
        (``solver_environment.check_change``)."""
        self._ensureLoaded()
        before = dict(self._settings)
        for name, value in dict(values).items():
            key = self.SOLVER_ENVIRONMENT_KEYS[name].value
            if value in (None, ''):
                self._settings.pop(key, None)
            else:
                self._settings[key] = value
        if self._settings == before:
            return False
        self._save()
        return True

    @_from_the_file
    def updateOpenFoamRuntime(self, *, profile_id: str, wsl_distro: str,
                              wsl_user: str, bashrc: str,
                              stage_timeout: int = 0):
        # Plan 37 #7. 0 is "no limit": a far field of millions of cells can
        # castellate for longer than any fixed limit, and the product never
        # refuses on size -- so the user may take the limit away.
        if int(stage_timeout) < 0:
            raise ValueError(
                'OpenFOAM stage timeout must be positive, or 0 for no limit')
        self._settings.update({
            SettingKey.OPENFOAM_PROFILE_ID.value: str(profile_id),
            SettingKey.OPENFOAM_WSL_DISTRO.value: str(wsl_distro),
            SettingKey.OPENFOAM_WSL_USER.value: str(wsl_user),
            SettingKey.OPENFOAM_BASHRC.value: str(bashrc),
            SettingKey.OPENFOAM_STAGE_TIMEOUT.value: int(stage_timeout),
        })
        self._save()

    def setOpenFoamStageTimeout(self, seconds: int) -> None:
        """Plan 56. The time limit alone, leaving the runtime's keys as they
        are (they may be fixed for this session and must not be stored)."""
        if int(seconds) < 0:
            raise ValueError(
                'OpenFOAM stage timeout must be positive, or 0 for no limit')
        self._set(SettingKey.OPENFOAM_STAGE_TIMEOUT, int(seconds))

    def getDiagnosticBudget(self):
        """How long surface checks may run, and what happens when they overrun.

        ``abort`` is the default because an unbounded check can wedge the
        application indefinitely; ``warn_only`` and ``never_limit`` exist for
        anyone who would rather wait than have an STL go unchecked.
        """
        from foammesh.core.geometry.diagnostics.budget import (
            BudgetPolicy, DEFAULT_MAXIMUM_SECONDS,
        )

        stored = self._get(SettingKey.DIAGNOSTIC_BUDGET_POLICY,
                           BudgetPolicy.ABORT.value)
        try:
            policy = BudgetPolicy(str(stored))
        except ValueError:
            policy = BudgetPolicy.ABORT
        seconds = self._get(SettingKey.DIAGNOSTIC_BUDGET_MAX_SECONDS,
                            DEFAULT_MAXIMUM_SECONDS)
        try:
            seconds = float(seconds)
        except (TypeError, ValueError):
            seconds = DEFAULT_MAXIMUM_SECONDS
        return policy, seconds

    def getQualificationMode(self):
        """Whether geometry verdicts gate anything, or only report.

        ``report_only`` is the default and the state the capability ships in:
        the checks run and persist, but nothing they say can block a pipeline
        or an export until WP8 has calibrated thresholds against the corpus.
        """
        from foammesh.core.quality.qualification import DEFAULT_MODE, coerce

        return coerce(self._get(SettingKey.GEOMETRY_QUALIFICATION_MODE,
                                DEFAULT_MODE.value))

    def setQualificationMode(self, mode) -> None:
        from foammesh.core.quality.qualification import coerce

        self._set(SettingKey.GEOMETRY_QUALIFICATION_MODE, coerce(mode).value)
        self._save()

    def updateDiagnosticBudget(self, policy, maximum_seconds):
        self._set(SettingKey.DIAGNOSTIC_BUDGET_POLICY,
                  getattr(policy, 'value', str(policy)))
        self._set(SettingKey.DIAGNOSTIC_BUDGET_MAX_SECONDS,
                  float(maximum_seconds))
        self._save()

    def getScale(self):
        return self._get(SettingKey.SCALE, '1.0')

    def setScale(self, scale):
        return self._set(SettingKey.SCALE, scale)

    def getDensity(self):
        return self._get(SettingKey.DENSITY, 'compact')

    def setDensity(self, density):
        return self._set(SettingKey.DENSITY, str(density))

    def getUiFont(self):
        return self._get(SettingKey.UI_FONT, 'pretendard')

    def setUiFont(self, font):
        return self._set(SettingKey.UI_FONT, str(font))

    def getLabelStyle(self) -> dict:
        """Plan 43 LY15. The labels font and size kept in the colour standard.

        ``{'font': ..., 'size': ...}`` with only valid names; anything missing
        or unreadable is left out so the app default shows through.
        """
        from foammesh.rendering.label_style import FONTS, SIZES

        standard = self._get(COLOUR_STANDARD_KEY, {})
        labels = standard.get('labels') if isinstance(standard, dict) else None
        if not isinstance(labels, dict):
            return {}
        style = {}
        if labels.get('font') in FONTS:
            style['font'] = labels['font']
        if labels.get('size') in SIZES:
            style['size'] = labels['size']
        return style

    @_from_the_file
    def updateLabelStyle(self, *, font: str, size: str) -> bool:
        """Write the labels font and size without touching the rest of the standard."""
        standard = self._get(COLOUR_STANDARD_KEY, {})
        standard = dict(standard) if isinstance(standard, dict) else {}
        standard['labels'] = {'font': str(font), 'size': str(size)}
        return self._set(COLOUR_STANDARD_KEY, standard)

    @_from_the_file
    def clearLabelStyle(self) -> bool:
        standard = self._get(COLOUR_STANDARD_KEY, {})
        if not isinstance(standard, dict) or 'labels' not in standard:
            return False
        standard = {k: v for k, v in standard.items() if k != 'labels'}
        return self._set(COLOUR_STANDARD_KEY, standard)

    def getHiDpiPolicy(self):
        return self._get(SettingKey.HIDPI_POLICY, 'pass_through')

    def setHiDpiPolicy(self, policy):
        return self._set(SettingKey.HIDPI_POLICY, str(policy))

    def getUseDedicatedGpu(self) -> bool:
        return bool(self._get(SettingKey.USE_DEDICATED_GPU, True))

    def setUseDedicatedGpu(self, enabled) -> bool:
        return self._set(SettingKey.USE_DEDICATED_GPU, bool(enabled))

    def getLocalApiEnabled(self) -> bool:
        return bool(self._get(SettingKey.LOCAL_API_ENABLED, False))

    def setLocalApiEnabled(self, enabled) -> bool:
        return self._set(SettingKey.LOCAL_API_ENABLED, bool(enabled))

    def getGpuPreferenceState(self) -> dict:
        state = self._get(SettingKey.GPU_PREFERENCE_STATE, {})
        return dict(state) if isinstance(state, dict) else {}

    def setGpuPreferenceState(self, state) -> bool:
        return self._set(SettingKey.GPU_PREFERENCE_STATE, dict(state or {}))

    def getViewMenu(self) -> dict:
        """Plan 43 LY8. The View menu's remembered choices (per user), kept
        in the ``view_menu`` member of the three-region record beside the
        console's."""
        value = self._get(SettingKey.THREE_REGION_LAYOUT, {})
        record = value.get('view_menu') if isinstance(value, dict) else None
        return dict(record) if isinstance(record, dict) else {}

    @_from_the_file
    def updateViewMenu(self, values) -> bool:
        value = self._get(SettingKey.THREE_REGION_LAYOUT, {})
        record = dict(value) if isinstance(value, dict) else {}
        record.setdefault('version', 2)
        record.setdefault('sizes', None)
        record.setdefault('active_output', 'mesh')
        record['view_menu'] = dict(values or {})
        return self._set(SettingKey.THREE_REGION_LAYOUT, record)

    def getStepRibbon(self) -> dict:
        """Plan 43 LY2. The ribbon's three choices, always a complete record."""
        value = self._get(SettingKey.STEP_RIBBON, {})
        value = value if isinstance(value, dict) else {}
        return {
            'numbers_only': bool(value.get('numbers_only', False)),
            'colour_by_state': bool(value.get('colour_by_state', True)),
            'show_locks': bool(value.get('show_locks', True)),
        }

    def setStepRibbon(self, record) -> bool:
        record = dict(record or {})
        return self._set(SettingKey.STEP_RIBBON, {
            'numbers_only': bool(record.get('numbers_only', False)),
            'colour_by_state': bool(record.get('colour_by_state', True)),
            'show_locks': bool(record.get('show_locks', True)),
        })

    def getTheme(self):
        """One of :data:`THEMES`; anything else stored reads as the default
        (a name cut short, or ``12345``, stopped the window being made)."""
        theme = self._get(SettingKey.THEME, 'system')
        return theme if theme in THEMES else 'system'

    def setTheme(self, theme):
        return self._set(SettingKey.THEME, theme)

    # Territory is not considered for now
    def getLocale(self) -> QLocale:
        return QLocale('en')

    def getLanguage(self):
        return 'en'

    def setLanguage(self, language):
        # FoamMesh currently supports one UI language: English.
        return False

    def _save(self):
        # Plan 45 V11. Every remembered choice writes the whole file, on the
        # GUI thread: a sheet pin wrote it twice, 8.5 ms each live with the
        # pure-Python emitter. libyaml's emitter writes the same text
        # (same representer, same layout) in a sixth of the time.
        # DP-7236. What another window wrote since is taken in first, and the
        # file is replaced by a whole one, so a crash leaves the old or the new.
        if self._settingsFile is None:                  # held in memory only
            return
        with self._locked():
            if not self._refresh():
                return
            text = yaml.dump(self._settings, Dumper=_DUMPER)
            temporary = Path(f'{self._settingsFile}.{os.getpid()}.tmp')
            try:
                with open(temporary, 'w') as file:
                    file.write(text)
                    file.flush()
                    os.fsync(file.fileno())
                _patiently(lambda: os.replace(temporary, self._settingsFile))
            finally:
                temporary.unlink(missing_ok=True)
            self._stamp = _file_stamp(self._settingsFile)
            self._base = copy.deepcopy(self._settings)

    def _get(self, key, default=None):
        self._ensureLoaded()
        return self._settings[key.value] if key.value in self._settings else default

    def _set(self, key, value):
        self._ensureLoaded()
        with self._busy:
            # DP-7236. Compared with the file as it is, not with a copy that
            # another window has made old.
            readable = self._refresh()
            if key.value in self._settings and self._settings[key.value] == value:
                return False

            self._settings[key.value] = value
            if getattr(self, '_batchDepth', 0):
                self._batchDue = True
            elif readable:
                self._save()

        return True

    @contextlib.contextmanager
    def batched(self):
        """Plan 45 PINQ. The choices set inside are written once, at the end:
        a sheet pin remembered the sheet and the View menu, two whole-file
        writes on the GUI thread. Nothing is held past the block."""
        self._batchDepth = getattr(self, '_batchDepth', 0) + 1
        try:
            yield
        finally:
            self._batchDepth -= 1
            if not self._batchDepth and getattr(self, '_batchDue', False):
                self._batchDue = False
                self._save()

    def storedValues(self) -> dict:
        """DP-7283. Everything stored, by name, as the file is now."""
        self._ensureLoaded()
        with self._busy:
            self._refresh()
            return copy.deepcopy(self._settings)

    @_from_the_file
    def storeValues(self, values: dict) -> None:
        """DP-7283. Store these (checked) values by name in one write;
        ``None`` forgets one, so its default counts again."""
        for name, value in values.items():
            if value is None:
                self._settings.pop(name, None)
            else:
                self._settings[name] = value
        self._save()

    def removeProject(self, num):
        project = self.getRecentProjects()
        if 0 <= num < len(project):
            self.removeRecent(project[num])


appSettings = AppSettings()
