"""What a step is for, written for the Help menu (DP-6631).

Dialog review 2026-12-04, live capture the same day. Help > What this step is
for splits a page's own help text into a purpose and a "How to" list
(`step_help_dialog.split_help`). For most steps that is enough. For the ones
below it was not:

* Regions, Quality (snappy), Sizing and Publish (Gmsh) carry a
  long help text that mixes what the step is for with caveats, file
  locations and shortcuts; split by rule, the purpose stayed long and
  the first How-to bullet ("Declare the surfaces closed to override that.")
  lost what "that" referred to.
* Geometry and Preparation are not engine task pages, so they had no help
  at all and the Help entry was grey. (Plan 54 W1: Mesh setup is no longer
  a step; its questions are in Mesh settings, which has its own entry.)
* Qualification summary and Export said what they do in internal words
  ("disposition", "the common target registry").

Each entry here is a short purpose paragraph and a How-to list, written to
stand alone. The page's own words are unchanged and still what the dialog
reports as `detail()` (and what the page's tooltip shows); this table only
decides what the Help window paints for these steps.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class StepHelp:
    """One step's help: a title, the purpose, the How-to list, the needs."""

    title: str
    purpose: str
    how_to: tuple = ()
    prerequisites: str = ''


#: The two steps before the mesher's own steps (ids as the completion lock
#: knows them, `core.workflow.task_state_store.SETUP_STEPS`), and Mesh
#: settings, which is no step (Plan 54 W1).
SETUP_STEP_HELP = {
    'setup.geometry': StepHelp(
        'Geometry',
        'Bring in the shapes to mesh: import CAD or surface files, or add a '
        'simple shape. Every later step meshes the geometry listed here.',
        ('Use Import file… to read CAD or surface files into the case.',
         'Use Build solid… to make solids from primitives and booleans, '
         'and Outer domain… for the air volume around the model.',
         'Use Rotating or porous zone… to make a zone a propeller or a '
         'filter needs.',
         'Right-click a row to view, edit or remove that piece of '
         'geometry.',
         'Press Proceed when the list is complete; Preparation comes next.'),
        'No prerequisites.'),
    'setup.preparation': StepHelp(
        'Preparation',
        'Check the imported geometry and make it fit to mesh. FoamMesh lists '
        'what it finds and offers three ways on: repair it, wrap it in a new '
        'watertight surface, or use it as it is.',
        ('Repair: tick the repairs to make, then Preview them or apply them '
         'and proceed.',
         'Wrap: choose external or internal flow and a base resolution to '
         'cover the geometry with one closed surface.',
         'Use as-is: take the geometry unchanged when it needs no repair.',
         'Restore revision goes back to an earlier prepared geometry.'),
        'Requires: Geometry'),
    # Plan 54 W1. Mesh setup is no longer a step; its questions are in
    # Mesh settings…, opened from the header at the right of the step bar.
    'mesh_settings': StepHelp(
        'Mesh settings',
        'What the mesh is for, the mesher, the mesh size and physics preset, '
        'and how much of this machine a run may use. They are chosen when '
        'the case is made; open Mesh settings… from the header at the right '
        'of the step bar to change them.',
        ('The header reads target · mesher · size; press it to open Mesh '
         'settings… (Change mesher… is there).',
         'The "N cores" control beside it changes mode and cores with no '
         'sheet; a change applies to the next run.',
         'Mesh size and physics preset are on the sizing step too (Base '
         'grid on snappyHexMesh, Sizing on Gmsh).',
         'Diagnostics in the Help menu re-probes the runtimes and shows the '
         'runtime diagnostics and the effective mesher plan.'),
        ''),
}

#: Engine task pages whose own help text needed rewriting for this window,
#: by task id. The page's prerequisites line is kept as the page writes it.
TASK_HELP = {
    'snappy.domain_regions': StepHelp(
        'Regions',
        'Place region seeds. A seed is a point inside a space you want '
        'meshed: snappyHexMesh keeps only the cells it can reach from a '
        'seed, so a seed on the wrong side of a surface meshes the space '
        'you did not want.',
        ('Press Detect (Alt+T) to find the spaces the surfaces close off '
         'and place a seed in each one you keep; one Undo takes them all '
         'back.',
         'Drag a seed in the view, nudge it with Alt and an arrow key, or '
         'cut to it on a Section plane (Alt+O); Ctrl+Z undoes a placement '
         'while the editor is open.',
         'Only the spaces that hold a region seed are meshed. An exclude '
         'point names a space that must stay out: the run fails if that '
         'space is in the mesh after all.',
         'If a surface meant to be watertight has a pinhole or comes in '
         'several parts, OpenFOAM treats it as open and drops the '
         'refinement regions and cell zones built on it, with a note in '
         'the log. Set Surface closure to "Assume closed" to treat it as '
         'closed.',
         'Set narrow gaps and the surface search on Refinement.')),
    'snappy.qa': StepHelp(
        'Quality',
        'Check the finished mesh with checkMesh against the quality limits '
        'set here. The limits change the verdict, never the mesh: lower one '
        'and check again to judge the mesh you already have.',
        ('To judge against the mesher\'s own limits, FoamMesh writes '
         'system/meshQualityDict from the limits on Refinement and Layers '
         'each time the mesh is checked.',
         'Failed cells, faces and points are written to '
         'constant/polyMesh/sets.',
         'The check highlights draw the point sets and the problem-face '
         'surface that checkMesh writes under postProcessing/checkMesh.')),
    'gmsh.global_sizing': StepHelp(
        'Sizing',
        'Set the target and minimum element size, how the size follows '
        'curvature, and the meshing algorithms. Size fields, surface sizing '
        'and edge controls make the mesh finer in chosen places; where two '
        'cover the same place, the finest size wins.',
        ('Size patterns (Around a body, Body and wake, Band along an axis, '
         'Near a plane, Around a point, Around a line, Steady change along an '
         'axis): set the sizes, press Fit or pull the handles in the '
         'viewport, and choose the growth from element to element.',
         'Distance field: choose the surfaces it measures from.',
         'Box, ball, cylinder and frustum fields use their own coordinates: '
         'a box is two opposite corners, a frustum a start point, an axis '
         'and a radius at each end.',
         'Own formula: write the size in x, y and z; the size numbers '
         'are not used. The expression is checked against the geometry '
         'before a run is accepted.',
         'Restrict holds one size inside the chosen entities and nowhere '
         'else; Curvature refines where the chosen surfaces bend.',
         'Surface sizing: pick a boundary and a target size; the mesh grows '
         'back to the global size over the blend distance (0 grows over '
         'one global cell).',
         'Edge control: transfinite mode fixes the node count along every '
         'boundary curve of the group\'s faces; size mode sets a local '
         'element size on those curves instead.',
         'Priority only sorts the rows, highest first; it does not decide '
         'which size wins.')),
    'gmsh.publish': StepHelp(
        'Publish polyMesh',
        'Write constant/polyMesh from the mesh Gmsh made, typing each patch '
        'from the prepared boundary categories, with a manifest of the '
        'prepared surface each patch came from. It reads the mesh again; '
        'it does not mesh again.',
        ('Run to end already publishes. Press Publish again only to '
         'republish after changing patch categories, without running Gmsh '
         'again.',)),
    'common.summary': StepHelp(
        'Qualification summary',
        'Combine the geometry fidelity, resolution and mesh quality results '
        'into one verdict on the mesh.'),
    'common.export': StepHelp(
        'Export',
        'Write the finished mesh out in the format your solver reads.',
        ('Choose the Format and the Destination, then press Export.',
         'Read the warnings under the result: they name boundaries a solver '
         'may take otherwise than you meant.',
         'Export again after the mesh is made again.')),
    # DP-9360. The snappyHexMesh steps that had no How to.
    'snappy.base_grid': StepHelp(
        'Base grid',
        'Make the grid of blocks that snappyHexMesh cuts the geometry out of. '
        'Its cell is the size the refinement levels are counted from.',
        ('Choose the Sizing mode: a target cell size, or cell counts along '
         'X, Y and Z.',
         'Raise Standoff to put room between the geometry and the box.',
         'Name the Background faces that are inlets, outlets or walls of the '
         'flow.',
         'Choose My own blocks to type vertices and blocks yourself.',
         'Run the step to see the grid.')),
    'snappy.surface_features': StepHelp(
        'Refinement',
        'Extract feature edges at the included angle, refine the background '
        'grid at the surfaces and regions (castellation), then snap it onto '
        'the surfaces.',
        ('Add a surface refinement group and select its surfaces to give '
         'them finer levels; each level halves the cell size.',
         'Add a volume refinement group to refine inside, outside or near a '
         'shape.',
         'Feature edges keep sharp edges sharp; set their included angle and '
         'level.',
         'Run the step, then look at the mesh in the view before going on to '
         'Layers.')),
    'snappy.castellation': StepHelp(
        'Refinement',
        'Refine the background cells near the surfaces and features, then '
        'keep only the cells in the fluid region.',
        ('Add a surface refinement group and select its surfaces to give '
         'them finer levels; each level halves the cell size.',
         'Add a volume refinement group to refine inside, outside or near a '
         'shape.',
         'Feature edges keep sharp edges sharp; set their included angle and '
         'level.',
         'Run the step, then look at the mesh in the view before going on to '
         'Layers.')),
    'snappy.layers': StepHelp(
        'Layers',
        'Grow thin cells along walls to resolve the flow next to them.',
        ('Add a layer group and select the surfaces receiving layers.',
         'Set the number of layers, the expansion ratio and the thickness.',
         'Run the step and read how many layers each surface got; where too '
         'few grew, use thinner layers or a finer surface level.')),
}


def task_help(task_id) -> StepHelp | None:
    """The rewritten help for an engine task, or ``None`` to use the page's."""
    return TASK_HELP.get(str(task_id or ''))


def setup_help(step_id) -> StepHelp | None:
    """The help for a setup step (Geometry, Preparation) or Mesh settings."""
    return SETUP_STEP_HELP.get(str(step_id or ''))
