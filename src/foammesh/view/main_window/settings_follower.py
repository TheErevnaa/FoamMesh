"""DP-7449. The open window follows the preferences a connected program patched.

``application.settings.patch`` wrote the settings file and told nobody: the
theme, the density or the render quality changed at the next start only. The
facade now names the stored settings to :func:`install`'s follower, which
applies each one through the code Preferences or the View menu uses for it.

What is read only when FoamMesh starts is named in the answer instead
(``core.facade.settings_values.READ_AT_START``).
"""
from __future__ import annotations

import logging
import weakref

from foammesh.support.tasks import spawn

logger = logging.getLogger(__name__)


# -------------------------------------- shared with Preferences > Apply
def show_density_and_font(themes, density, font) -> None:
    """Draw the application with this density and font, if it is not already."""
    from foammesh.view.theming import appearance
    before = appearance.current()
    after = appearance.set_live(density, font)
    if after != before and hasattr(themes, 'apply'):
        themes.apply()


def show_label_style(chosen) -> None:
    """Put the labels' font and size on the open viewport."""
    try:
        from foammesh.app import app
        app.window._ui.renderingView.setLabelStyle(chosen)
    except Exception:                                         # noqa: BLE001
        pass                                  # no window: stored for the next start


def switch_local_api(wanted: bool) -> None:
    from foammesh.support import local_api
    api = local_api.current()
    if api is not None and api.active != wanted:
        spawn(api.start() if wanted else api.stop(),
              what='Switching the local API')


# ------------------------------------------------------------- one per setting
def _theme(window, settings, themes):
    themes.set_mode(settings.getTheme())


def _density_and_font(window, settings, themes):
    show_density_and_font(themes, settings.getDensity(), settings.getUiFont())


def _render_quality(window, settings, themes):
    if not window._renderQualityMenu.isEnabled():
        return              # graphics safe mode: at the next normal start
    action = window._renderQualityActions[settings.getRenderQuality()]
    action.setChecked(True)
    window._renderQualityChosen(action)


def _step_ribbon(window, settings, themes):
    window._stepRibbon.setOptions(settings.getStepRibbon())
    window._syncRibbonActions()


def _show_steps(window, settings, themes):
    window._showStepsBox.setValue(settings.getShowSteps())


def _resource_meters(window, settings, themes):
    window._resourceAction.setChecked(settings.getResourceMeters())


def _viewport_rail(window, settings, themes):
    window._viewportRail.setPreferences(settings.getViewportRail(), emit=True)


def _background(window, settings, themes):
    window._renderingTool.showSavedBackground()


def _mesh_lines(window, settings, themes):
    from foammesh.rendering.actor_info import MeshLineStyle, setMeshLineStyle
    default, saved = MeshLineStyle(), settings.getMeshLineStyle()
    setMeshLineStyle(**{name: saved.get(name, getattr(default, name))
                        for name in ('opacity', 'color', 'width')})
    window._ui.renderingView.refresh()


def _grid_lines(window, settings, themes):
    from foammesh.view.snappy_workflow.grid_lines_box import GridLinesBox
    for box in window.findChildren(GridLinesBox):
        box.choose(**settings.getGridLines())


def _colour_standard(window, settings, themes):
    from foammesh.rendering import label_style
    from foammesh.support import colour_standard
    colour_standard.go_back_to_standard(settings)
    show_label_style(label_style.load())


def _shortcuts(window, settings, themes):
    from foammesh.view.main_window.shortcut_registry import REGISTRY
    REGISTRY.attach(settings)


def _mesh_resources(window, settings, themes):
    window.refreshMeshSettingsHeader()
    window._meshResourcesChanged()


def _local_api(window, settings, themes):
    switch_local_api(settings.getLocalApiEnabled())


FOLLOWED = {
    'theme': _theme,
    'ui_density': _density_and_font,
    'ui_font': _density_and_font,
    'render_quality': _render_quality,
    'step_ribbon': _step_ribbon,
    'show_steps': _show_steps,
    'resource_meters': _resource_meters,
    'viewport_rail': _viewport_rail,
    'viewport_background': _background,
    'mesh_line_style': _mesh_lines,
    'grid_lines': _grid_lines,
    'colour_standard': _colour_standard,
    'shortcuts': _shortcuts,
    'mesh_resources': _mesh_resources,
    # Last: switching it off ends the connection the patch came by.
    'local_api_enabled': _local_api,
}


class SettingsFollower:
    """Called by the facade with the names of the settings just stored."""

    def __init__(self, window, app):
        self._window, self._app = weakref.ref(window), app

    def __call__(self, changed) -> None:
        window = self._window()
        if window is None:
            return
        done = set()
        for name, follow in FOLLOWED.items():
            if name not in changed or follow in done:
                continue
            done.add(follow)
            try:
                follow(window, self._app.settings, self._app.themeManager)
            except Exception:                                 # noqa: BLE001
                logger.warning('the window did not follow the setting %s',
                               name, exc_info=True)


def install(window, app) -> None:
    """One window, one follower, as the Show steps presenter."""
    followers = getattr(getattr(app, 'facade', None), 'settings_followers', None)
    if followers is not None:
        followers[:] = [one for one in followers
                        if not isinstance(one, SettingsFollower)
                        ] + [SettingsFollower(window, app)]


__all__ = ['FOLLOWED', 'SettingsFollower', 'install', 'show_density_and_font',
           'show_label_style', 'switch_local_api']
