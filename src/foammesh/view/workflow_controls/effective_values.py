"""What an *Auto* field comes to, in the words the field shows.

Plan 40 UXB2 (#38). The size fields that are left unset are resolved by the one
place that proposes sizes (``core/sizing/derive.py``); this only reads the
proposal and spells it. A page with a better answer overrides
``EngineTaskPage.effective_values``; a field nobody resolves says whose default
applies (``field_widgets.auto_text``).
"""
from __future__ import annotations

import weakref

#: DP-8354. The page the base grid is edited on: what is typed there and not
#: saved yet is part of what ``cell`` stands for.
_base_grid_page = None

BASE_CELL = 'meshing.base_grid.target_cell_size'

#: Registry field -> the attribute of the size proposal it comes to.
SIZE_FIELDS = {
    'meshing.base_grid.target_cell_size': 'background_cell',
    'gmsh.global_sizing.target_size': 'gmsh_target_size',
    'gmsh.global_sizing.minimum_size': 'gmsh_minimum_size',
}

_TYPED = {
    'meshing.base_grid.target_cell_size': 'background_cell',
    'gmsh.global_sizing.target_size': 'gmsh_target_size',
    'gmsh.global_sizing.minimum_size': 'gmsh_minimum_size',
}


def model_bounds():
    """The model's extent as ``(xmin, xmax, ymin, ymax, zmin, zmax)``, or None."""
    try:
        from foammesh.app import app
        manager = getattr(getattr(app, 'window', None), 'geometryManager', None)
        surfaces = getattr(manager, 'getSurfaceBounds', None)
        extent = surfaces() if surfaces is not None else None
        extent = None if extent is None else tuple(extent.toTuple())
        path = getattr(getattr(app, 'project', None), 'path', None)
    except Exception:                                       # noqa: BLE001
        return None
    try:
        # DP-8595. With what Build solid made, for the mesher that meshes it.
        from foammesh.core.gmsh.execution import bounds_with_build
        from foammesh.view.geometry.geometry_page import GeometryPage

        if path and GeometryPage._hasBuiltModel():
            return tuple(bounds_with_build(path, extent) or ()) or extent
    except Exception:                                       # noqa: BLE001
        pass
    return extent


def section_body(client):
    """DP-8940. The diagonal of the holes a flat section is sized by."""
    from foammesh.core.gmsh.section_body import diagonal_of_project
    try:
        from foammesh.app import app

        return diagonal_of_project(client.view(), app.project.path)
    except Exception:                                       # noqa: BLE001
        return None


def length_words(metres: float) -> str:
    """A length with 3 significant figures in the unit of the project.

    DP-7718. It was in the unit that suited the number, so a box marked ``m``
    read ``Auto (5.44 mm)``.
    """
    from foammesh.core import display_unit

    return display_unit.short_length(metres)


def size_effective_texts(client, field_ids) -> dict:
    """``{field id: '15.4 mm'}`` for the size fields among *field_ids*."""
    wanted = [item for item in field_ids if item in SIZE_FIELDS]
    bounds = model_bounds()
    if not wanted or bounds is None:
        return {}
    try:
        from foammesh.core.sizing import derive_sizes
        values = client.field_values(tuple(_TYPED) + ('mesh.size_preset',))
        typed = {name: values.get(field) for field, name in _TYPED.items()
                 if values.get(field) not in (None, '')}
        body = section_body(client)
        sizes = {}
        for field in wanted:
            # DP-9196. What *Auto* stands for leaves the field's own stored
            # value out: the box set back to Auto showed the value removed.
            proposal = derive_sizes(
                values.get('mesh.size_preset'), bounds,
                typed={name: value for name, value in typed.items()
                       if name != SIZE_FIELDS[field]},
                section_body=body)
            if proposal is None:
                return {}
            sizes[field] = getattr(proposal, SIZE_FIELDS[field]).value
    except Exception:                                       # noqa: BLE001
        return {}
    if BASE_CELL in sizes and 'background_cell' not in typed:
        # DP-8382. The proposal knows the model alone; the grid is made round
        # it with a standoff or an Outer domain, and its Auto size with it.
        from foammesh.core.mesh.background_estimate import auto_target_cell
        try:
            sizes[BASE_CELL] = (auto_target_cell(client.view(), bounds)
                                or sizes[BASE_CELL])
        except Exception:                                   # noqa: BLE001
            pass
    return {field: length_words(size) for field, size in sizes.items()}


def base_grid_edited_on(page) -> None:
    global _base_grid_page
    _base_grid_page = weakref.ref(page)


def _with_edits(client):
    """The case as the base grid page and its estimate show it."""
    page = _base_grid_page() if _base_grid_page is not None else None
    try:
        edits = page._pending if page._client is client else None
        page.objectName()               # a page that was deleted has no edits
    except (AttributeError, RuntimeError):
        edits = None
    if not edits:
        return client.view()
    from foammesh.view.snappy_workflow.background_estimate_label import overlay

    db = client.checkout()
    overlay(db, edits)
    return db


def refresh_scene(client=None) -> None:
    """Tell the quantity evaluator what ``diag``, ``bbox_x/y/z`` and ``cell`` mean.

    Plan 40 UXD6. Best effort: with no geometry loaded the names stay unknown
    and an expression that uses one says so in place.
    """
    from foammesh.core import quantity_expr
    bounds = model_bounds()
    if bounds is None:
        return
    xmin, xmax, ymin, ymax, zmin, zmax = (float(v) for v in bounds)
    cell = None
    try:
        from foammesh.core.mesh.background_estimate import base_cell
        from foammesh.core.sizing import derive_sizes
        from foammesh.view.engine_context import (
            ENGINE_FIELD, WHEN_SNAPPY, engine_holds)
        if client is None:
            from foammesh.app import app
            client = app.facadeClient
        values = client.field_values(('mesh.size_preset', ENGINE_FIELD))
        engine = values.get(ENGINE_FIELD)
        written = (base_cell(_with_edits(client), bounds) if engine_holds(
            getattr(engine, 'value', engine), *WHEN_SNAPPY) else None)
        if written is not None:
            # DP-8382. The cell of the grid, as the field and the estimate
            # say it (DP-8354).
            cell = float(max(written))
        else:
            proposal = derive_sizes(
                values.get('mesh.size_preset'), bounds, typed={})
            cell = (None if proposal is None
                    else float(proposal.background_cell.value))
    except Exception:                                       # noqa: BLE001
        cell = None
    quantity_expr.set_scene(
        bbox=(xmax - xmin, ymax - ymin, zmax - zmin), cell=cell)
