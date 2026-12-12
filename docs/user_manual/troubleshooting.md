# Troubleshooting

## "checkMesh / transformPoints / converter was not found"

Open **Settings → Preferences → OpenFOAM runtime** and press **Validate**: it
names what is missing in the machine shown and why. Choose another machine
there, or press **Find automatically**; the menus follow without a restart. On
Linux, give the path of OpenFOAM's `etc/bashrc` there, or start FoamMesh from a
shell with OpenFOAM 13 active. `foammesh formats` shows exactly what was found.

If the message says another program looks after the environment, repair it in
that program; FoamMesh does not change that machine.

## A mesh action is disabled

Hover the menu item — the tooltip/status tip always states the reason:
no case, no complete `constant/polyMesh`, a running operation, or a missing
utility. FoamMesh never shows a dead action without an explanation.

## Mesh check says "stale"

The mesh changed after the report was produced (transform, repair, import,
format conversion, restore). Run Mesh check again; the report is keyed to the
mesh fingerprint, so staleness is detected even across sessions.

## An operation failed — where is my mesh?

Mesh-changing operations snapshot `constant/polyMesh` first and restore it
automatically on failure or cancel. Check **Edit → Transaction history** for
the event and its recovery status, and `foammesh/logs/` for the raw log.
A successful-but-unwanted result can be reverted with
**Mesh → Restore previous mesh...**.

## The case will not open in the authored workflow

Sidecar provenance and the on-disk mesh no longer agree (for example the mesh
was replaced outside FoamMesh). The case opens safely in external-mesh mode
and states why; **Start meshing workflow** re-enters authored navigation.

## Export destination errors

Exports refuse to overwrite existing files/directories and refuse a
destination inside the source case. Choose a fresh path; the completion
dialog's **Open folder** shows exactly what was written.

## GUI does not start

- Regenerate UI/resources: `python convertUi.py`
- Verify environment: `python scripts/smoke_journey.py --phase gui` prints a
  precise import error when a dependency is missing (evidence under
  `build/smoke/`).
- Both `src/` and `vendor/` must be on `PYTHONPATH` (the launch scripts do
  this); `vendor/` carries PyFoam.

## "this project uses FoamMesh configuration version 13"

Version 13 projects cannot be opened. That version carried the SALOME hybrid
meshing pipeline, which has been removed and replaced by Gmsh, so a project
saved on it names an engine this build has no implementation for.

There is no migration, and deliberately so: the SALOME settings have no Gmsh
equivalent worth guessing at. NETGEN's fineness presets, its segments-per-radius
and element-size-weight knobs, and its surface-recipe choices have no Gmsh
counterpart at all.

Re-import the geometry into a new project. Everything outside the engine
section — the geometry, the preparation decision, regions and interface pairs
— is authored the same way, and the sizing intent transfers by eye: a SALOME
global target size is a Gmsh target size.
