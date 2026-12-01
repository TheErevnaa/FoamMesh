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


def plan_layers_group(configuration: Mapping,
                      manifest: Mapping | None) -> tuple | None:
    """The boundaries the default group selects.

    ``None``: nothing to write (the case had its default, or no boundary has
    a wall role). An empty tuple: a group already exists, so the case is only
    marked as defaulted.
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
    targets = default_layer_targets(boundaries_from_manifest(manifest))
    return tuple(targets) or None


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
    data.setValue(DEFAULTED, True)
    return None if key is None else str(key)
