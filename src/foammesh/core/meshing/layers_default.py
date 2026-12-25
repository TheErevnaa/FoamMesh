"""The default *Walls* layer group of a snappy case.

DP-6532. The snappy Layers page makes one layer group, "Walls", on the wall
boundaries when the case holds none (DP-112: an empty ``layers {}`` runs,
succeeds and adds nothing). Only the page made it, so a case run over the
local API or the command line that never opened the page wrote an empty
``addLayersControls/layers`` and grew no layers at all -- the same gap DP-6063
closed for the castellation *walls* group. The rule lives here now, with no
Qt and no facade client, so the run paths and the page make the same group.

It is made once per case (``addLayers/defaulted``, DP-1028): a group the
person removes stays removed, and a case that already holds a group is only
marked as having had its say.
"""
from __future__ import annotations

from typing import Mapping

from foammesh.core.geometry.boundary_roles import (
    boundaries_from_manifest, default_layer_pattern, default_layer_targets)

GROUP_NAME = 'Walls'
#: The schema default for ``nSurfaceLayers`` is 0, which snappy reads as
#: *freeze*, so the count is written explicitly (the page's value).
SURFACE_LAYERS = 3
LAYERS = 'addLayers/layers'
DEFAULTED = 'addLayers/defaulted'
#: DP-7411. The names this group was last written with, by FoamMesh. While
#: the group holds exactly these it follows the walls
#: (``core/facade/default_layers``); any other text is a person's.
WRITTEN = 'defaultLayerPattern'
#: What the group selects while the case has no wall.
NO_WALL = 'no_walls'


def plan_layers_group(configuration: Mapping,
                      manifest: Mapping | None,
                      drawn: tuple = ()) -> tuple | None:
    """The boundaries the default group selects.

    ``None``: nothing to write (the case had its default, or no boundary has
    a wall role). An empty tuple: a group already exists, so the case is only
    marked as defaulted. *drawn*: ``(name, category)`` of the boundaries that
    are drawn shapes, which the manifest of the files does not hold (DP-8393).
    """
    add_layers = configuration.get('addLayers') if configuration else None
    if not isinstance(add_layers, Mapping):
        add_layers = {}
    if add_layers.get('defaulted'):
        return None
    layers = add_layers.get('layers')
    if isinstance(layers, Mapping) and layers:
        return ()
    if not isinstance(manifest, Mapping) or not manifest:
        return None
    targets = default_layer_targets(
        boundaries_from_manifest(manifest) + tuple(drawn))
    return tuple(targets) or None


def is_no_wall(pattern) -> bool:
    """Whether *pattern* is what the group selects with no wall to be on."""
    return str(pattern or '').rstrip('_') == NO_WALL


def is_as_made(row: Mapping) -> bool:
    """Whether *row* is a group just as this default (or the page) makes it."""
    return (str(row.get('groupName')) == GROUP_NAME
            and str(row.get('layerPolicy')) == 'grow'
            and str(row.get('nSurfaceLayers')) == str(SURFACE_LAYERS)
            and str(row.get('patchSelector')) == 'pattern')


def apply_layers_group(data, targets: tuple) -> str | None:
    """Write the plan into a project checkout; the new group's key, if any."""
    key = None
    if targets:
        key, element = data.addNewElement(LAYERS)
        element.setValue('groupName', GROUP_NAME)
        element.setValue('layerPolicy', 'grow')
        element.setValue('nSurfaceLayers', str(SURFACE_LAYERS))
        element.setValue('patchSelector', 'pattern')
        element.setValue('patchPattern', default_layer_pattern(targets))
        data.setValue(WRITTEN, default_layer_pattern(targets))
    data.setValue(DEFAULTED, True)
    return None if key is None else str(key)
