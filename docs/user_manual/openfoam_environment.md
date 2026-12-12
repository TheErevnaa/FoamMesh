# OpenFOAM Environment

FoamMesh targets **OpenFOAM Foundation v13**. On Windows it runs OpenFOAM and
Gmsh in a WSL machine; on Linux it runs them directly. Where it looks is one
setting, described below. It never assumes a utility exists:

- Every menu action that needs a utility (`checkMesh`, `transformPoints`,
  converters, `foamMeshToFluent`, `foamFormatConvert`, repair utilities) is
  **capability-gated**. Missing utilities leave the action visible but
  disabled, with the reason in the tooltip/status tip.
- Before running, FoamMesh probes the utility's own `-help` output and builds
  argv against the *actual* contract (for example the Foundation-v13
  single-expression `transformPoints "Rz=45"` form, or whether `checkMesh`
  advertises `-writeSets`). If the configured utility does not advertise the
  required contract, the action explains that instead of running blind.

## Setting up

On **Windows** there is usually nothing to set: at its first start FoamMesh
looks through the installed WSL machines for OpenFOAM 13 and Gmsh and
remembers the one it found. To use another machine, set it as below.

On **Linux**, either start FoamMesh from a shell where OpenFOAM is active
(after `source <openfoam>/etc/bashrc`), or give the path of that `bashrc`
below; FoamMesh then reads it before every OpenFOAM call and OpenFOAM need not
be on `PATH`.

**External Tools → Terminal here** opens a terminal in the case directory with
the same environment.

## The solver environment

**Settings → Preferences → OpenFOAM runtime**. It belongs to FoamMesh, not to
a case: no case stores it.

| Field | Meaning | Left empty |
|---|---|---|
| **WSL machine** (Windows) | *Found by FoamMesh*: FoamMesh looks for the machine and remembers it. *The one named here*: the machine in the next field, always | Found by FoamMesh |
| **WSL distribution** (Windows) | The machine's name, as `wsl --list` shows it | `OpenFOAM13Runtime` |
| **WSL user** (Windows) | The Linux user OpenFOAM and Gmsh run as | `foamuser` |
| **OpenFOAM 13 bashrc** | The full Linux path of OpenFOAM's `etc/bashrc` | `/opt/openfoam13/etc/bashrc` in WSL; on Linux, the OpenFOAM on `PATH` |
| **Gmsh Python** | The Python that can import Gmsh: a command name or a full Linux path | `python3` |
| **Most cores for Auto** | The most cores Auto may take, for snappyHexMesh ranks and Gmsh threads. A count you type in Meshing resources is not limited by it | No limit: Auto takes the physical cores less one |

- **Validate** looks in the machine shown for the OpenFOAM utilities and for
  Gmsh, and says what is missing and why. It stores nothing, so you can try a
  machine before you choose it. It can take a minute when that machine was
  stopped.
- **Find automatically** looks through WSL now, fills the fields with what it
  finds and sets **WSL machine** to *The one named here*.
- **OK** or **Apply** stores the fields. OpenFOAM and Gmsh are looked for
  again and the menus follow; FoamMesh need not be restarted.

**Help → Runtime diagnostics** names the machine in use and every utility
found in it.

### Set for one start

These variables are read when FoamMesh starts. They win over the stored
setting until FoamMesh closes and are never stored, so the next start without
them uses your own setting again. Preferences shows those fields greyed, with
who set them.

| Variable | Sets |
|---|---|
| `FOAMMESH_EXEC_MODE` | `wsl` (Windows) or `native` (Linux) |
| `FOAMMESH_WSL_DISTRO` | The WSL machine; FoamMesh does not look for another |
| `FOAMMESH_WSL_USER` | The Linux user |
| `FOAMMESH_OPENFOAM_BASHRC` | The path of OpenFOAM's `etc/bashrc` |
| `FOAMMESH_MAX_CORES` | The most cores Auto may take |
| `FOAMMESH_ENVIRONMENT_MANAGED_BY` | The name of the program that looks after the environment |

A value FoamMesh cannot use (such as `container`, which it does not support)
is left out and reported in the log.

### When another program looks after the environment

A program that starts FoamMesh can look after the OpenFOAM environment for
you. It says so with `FOAMMESH_ENVIRONMENT_MANAGED_BY`, or with a file
`/etc/erevnaa-runtime.json` in the WSL machine:

```json
{"owner": "Erevnaa.AI", "version": 1, "name": "ErevnaaRuntime",
 "user": "foamuser", "bashrc": "/opt/openfoam13/etc/bashrc"}
```

FoamMesh uses such a machine but never changes it: it does not offer to
install Gmsh there or to copy its own Gmsh build or the sizing tool into it.
When something is missing, FoamMesh says where that program repairs it. While
the variable is set, **Find automatically** is not shown and FoamMesh looks for
no other machine.

When FoamMesh finds the machine itself, a machine with this file that has both
OpenFOAM 13 and Gmsh comes first.

### Memory inside WSL

WSL has a memory limit of its own: half the PC's memory, or `memory=` under
`[wsl2]` in `%USERPROFILE%\.wslconfig`. FoamMesh counts it. A Gmsh mesh that
needs more than WSL can give is refused before it starts, snappyHexMesh is
warned, and the message names the limit and where to raise it.

## What each target needs

A "target" here is the solver a mesh is being made for. Choosing one decides
which utilities must be installed and what the run may produce.

| Target | Needs installed | Produces |
|---|---|---|
| **OpenFOAM 13** (snappyHexMesh) | the OpenFOAM 13 environment, including `snappyHexMesh`, `blockMesh`, `surfaceFeatures` and `checkMesh` | `constant/polyMesh`, first order |
| **OpenFOAM 13** (Gmsh route) | the same environment, plus Gmsh in the runtime: `wsl -d OpenFOAM13Runtime -u root -- pip3 install gmsh` | the run's `mesh.msh` (MSH 2.2) and a published `constant/polyMesh`, first order |
| **SU2** (Gmsh route) | Gmsh in the runtime; nothing SU2-specific, and no extra Python package | the run's `mesh.msh` and `mesh.su2`, first order; no polyMesh is published |
| **No target** (Gmsh route) | Gmsh in the runtime | the run's `mesh.msh`, first or second order, with a polyMesh published so the viewport and `checkMesh` can open it |

Gmsh must be at least **4.11** (override with `FOAMMESH_GMSH_MINIMUM_VERSION`);
the measurements in this manual were taken on **4.15.2**. The Mesh setup
step probes the runtime and distinguishes a missing distribution, a missing
package and a version below the minimum, because the fix differs. See
[meshing with Gmsh](gmsh_workflow.md) for the full workflow, and
[export formats](export_formats.md) for what each target may export.

Optional Python extras: `[cad]` for STEP/IGES/BREP import, `[export]` for the
Gmsh `.msh` export, and a VTK build carrying `vtkCGNSWriter` for CGNS.

## Verifying

- **Validate** in **Settings → Preferences → OpenFOAM runtime** — the OpenFOAM
  utilities and Gmsh in the machine shown.
- `foammesh formats` — prints which converters/exporters were found and the
  reason for anything unavailable.
- The live validation matrix (release checklist) records tool versions and
  fixture results on the validation machine.
