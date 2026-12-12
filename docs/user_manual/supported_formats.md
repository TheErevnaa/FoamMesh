# Supported Formats

FoamMesh keeps its format lists **truthful for your configured environment**:
every format stays visible in the UI, and anything unavailable is disabled
with the exact reason (a missing utility or Python extra). Nothing
unavailable is ever presented as runnable. `foammesh formats` prints the
same matrix as JSON.

## FoamMesh file (`.foammesh`)

A `.foammesh` is FoamMesh's own file: one saved version of the project,
`<model>-vN.foammesh`. **Export → FoamMesh file** updates that same file with
the mesh FoamFlow and SU2Flow read; no second file is written.

- **Double-click** a `.foammesh` and FoamMesh opens it; the installer makes
  FoamMesh the program for the file type. FoamFlow, once installed, is
  offered under **Open with**. When FoamMesh is already running, the open
  window takes the file; a second window is not opened.
- A **project** opens as **File → Open** opens it.
- A **mesh-only file**, which FoamMesh 1.1.13 and older exported, holds a
  mesh and no project. Opening one makes a new untitled case with its
  OpenFOAM mesh; the file itself is not changed. To bring the mesh into the
  open case instead, use **File → Import → Mesh…** and the row **FoamMesh
  hand-off (.foammesh)**, which asks before it replaces the case's mesh (the
  old mesh is kept as a recovery copy).

## Geometry import (File → Import → Geometry)

| Format | Provider | Availability |
|---|---|---|
| FoamCAD model `.foamcad` | FoamMesh | always |
| STL (ASCII and binary) | core importer | always |
| OBJ | core importer | always |
| STEP/STP | OpenCASCADE | `[cad]` extra |
| IGES/IGS | OpenCASCADE | `[cad]` extra |
| BREP | OpenCASCADE | `[cad]` extra |

### What is read, and what is not

- **FoamCAD model (`.foamcad`)** is the native CAD format, for both meshers.
  One file holds the geometry and what FoamCAD knows about it: the surface
  names and roles, the bodies and their regions, and the pairs between
  surfaces. Loading it applies all of that at once, with nothing to confirm,
  in a new case named after the file. It is loaded on its own, never together
  with other files. It comes in by **File → Import**, by a drop on the
  window, from the Gmsh import panel, from FoamCAD's **Publish to FoamMesh**,
  from Windows' **Open with → FoamMesh**, or from the command line:
  `FoamMesh.exe --import "<file>.foamcad"`. When FoamMesh is already running,
  the open window loads the file; a second window is not opened.
  What the model says about the solver set-up is kept with the case: the
  centre and axis of rotating parts, the domain, planes, points and sizes.
  Read, correct or add to it at **Geometry → Set-up data…**, on either
  meshing method and also after meshing. *Measure axis from selected
  surfaces* fills a part's centre and axis from its round surfaces. An edited
  value has a reset arrow that gives FoamCAD's back. The values turn, move
  and scale with the geometry and the mesh, and the `.foammesh` export holds
  them with the result of a check against the exported mesh. No speed or
  direction of rotation is kept: the solver application asks for it.
- **ASCII STL** carries its `solid` names, and each named block becomes a
  surface. **Binary STL carries no names at all**: its pieces are worked out
  from triangle connectivity and named `solid_<index>`, so two disconnected
  cubes in one binary file import as two shells rather than one boundary.
- **OBJ** groups are read the same way; like a binary STL's shells they exist
  in memory and are re-derived on load rather than stored.
- **CAD** is imported as the OCCT shape and tessellated under your control;
  see [CAD import](cad_import.md). Only a surface that can bound a volume can
  become a domain — one that does not close is refused with the reason instead
  of being meshed into a solid that does not exist.
- A tessellated import carries no CAD corners and no OCC solid, so the
  structured (transfinite) Gmsh surfaces and the boolean farfield box are
  refused on it with the reason, rather than attempted and half-applied.

## Mesh import (File → Import → Mesh)

| Format | Utility | Notes |
|---|---|---|
| FoamMesh hand-off `.foammesh` | — (FoamMesh core) | The OpenFOAM mesh of a hand-off replaces the case's mesh, kept as a recovery copy; an SU2 hand-off is refused with the reason |
| Native `polyMesh` case | — (validated staged copy) | Asks **Replace current mesh** (recovery-backed) or **Import into new case copy** (current case untouched) |
| Fluent `.msh` | `fluentMeshToFoam` | ASCII input only; conversion warnings are surfaced after import |
| Gmsh `.msh` | `gmshToFoam` | **MSH 2.2 only.** OpenFOAM 13's `gmshToFoam` cannot read 4.1, and this application's own MSH readers — the polyMesh publisher, the element census and the geometry-fidelity check — parse 2.2 as well. A 4.1 file is not partially read: the census takes its block-count header for an entity count and reports no volume elements at all |
| GAMBIT `.neu` | `gambitToFoam` | |
| I-DEAS Universal `.unv` | `ideasUnvToFoam` | distinct from ANSYS |
| ANSYS `.ans` | `ansysToFoam` | distinct from I-DEAS |
| CFX4 `.geo` | `cfx4ToFoam` | legacy |
| STAR-CD / PROSTAR | `star3ToFoam` | legacy |

Converter imports are staged and recoverable: the previous mesh is
snapshotted, the produced mesh is validated, and provenance (source file,
SHA-256 checksum, converter, log) is committed atomically. A failed or
cancelled import restores the prior mesh.

A case written by an older FoamMesh is not brought in through these
converters. It is adopted, which is a different operation with its own
refusals — see [legacy case migration](legacy_case_migration.md).

## Export (Case Tools → Export)

| Format | Maturity | Provider | Validation |
|---|---|---|---|
| FoamMesh file `.foammesh` | stable | FoamMesh core | updates the case's own project file with the mesh and what is recorded about it, for FoamFlow and SU2Flow |
| OpenFOAM case (native) | stable | staged case copy | case validation + atomic copy |
| VTK `.vtu` | stable | built-in VTK writer | written file re-read with an independent reader; point/cell counts must match |
| SU2 `.su2` | stable | the `mesh.su2` a Gmsh run wrote, or the built-in writer for a mesh from elsewhere | elements re-counted from the written file; first order only; four cell families only, so a mesh with polyhedral cells is refused |
| OpenFOAM ASCII/binary (in place) | stable | `foamFormatConvert` | recovery-backed; `controlDict` write settings are restored afterwards unless you choose **Keep these write settings** |
| Fluent `.msh` | stable | `foamMeshToFluent` | expected-output validation; documented Fluent zone/boundary limitations are shown |
| Gmsh `.msh` | **experimental** | `[export]` extra (gmsh) | four cell families only; a mesh with polyhedral cells is refused before writing, with the count |
| CGNS `.cgns` | **experimental** | VTK CGNS writer | requires a VTK build with `vtkCGNSWriter` |
| Case archive `.zip` | stable | built-in | manifest + checksums |

Which of these is the *result* of a run and which is derived from it is set
out in [export formats](export_formats.md), together with the element orders
each exporter can carry.

Experimental formats are labelled in the export dialog and warn before
writing. Every completed export shows the exact output path, size, and
warnings, offers **Open folder**, and is recorded in the case's transaction
history.

Headless equivalents: `foammesh export <case> <format> [dest]` (for
`foammesh` the destination is given only for a case folder that has no project
file yet) and the
matching semantic `case.export.*` operation through `/api/v1`.
