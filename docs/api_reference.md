# API & CLI Reference

## REST API (`foammesh[api]`)

Run `foammesh serve --token T --allow-root DIR`. The token `T` only pairs a
client (see Pairing below); the session token it earns is sent as
`Authorization: Bearer` on every other request. Cases are created and opened only
inside an allowed folder, and a file or folder a request names to be written must be a full
path inside one too; files that are only read may be anywhere. A Gmsh script does what it says
and is not limited. The OpenAPI document is at `GET /api/v1/openapi.json`; there
is no `/docs` page. The only public domain surface is versioned under `/api/v1`.

### Local API of the desktop app

Off unless switched on: Settings > Preferences > Connections, or
`FoamMesh.exe [case] --api-attach [--api-discovery FILE] [--api-allow-root DIR]`
for one run. The open window then serves the same routes on 127.0.0.1 with a
new token each start, over the case open in it (no case create or open; a trusted client may close it).
The discovery file (default `~/.foammesh/local-api.json`) holds
`{endpoint, token, pid}`. The status bar shows while it is on; a click there
turns it off.
Clients use semantic field and operation IDs, never database paths or arbitrary
executable names.

### Pairing (signed handshake)

The discovery token (or `serve --token`) is accepted only by
`GET /api/v1/handshake` and `POST /api/v1/handshake`; every other route and
the event WebSocket answer 403 `client_not_trusted` until the client pairs:

1. `GET /api/v1/handshake` returns a challenge, valid for 60 s and usable once.
2. The client signs `foammesh-local-api-handshake-v1
<challenge>` with its
   Ed25519 key.
3. `POST /api/v1/handshake` with `{challenge, key_id, signature}` (base64).
4. The answer carries a `session_token`, sent as `Authorization: Bearer` on
   every other call.

A stock build trusts only the public keys it ships with.

### Discovery and lifecycle

- `GET /api/v1/system/capabilities`
- `GET /api/v1/fields`, `GET /api/v1/operations`, `GET /api/v1/openapi.json`
- `POST /api/v1/cases:create`, `POST /api/v1/cases:open`
- `POST /api/v1/cases/{case_id}:save`, `POST /api/v1/cases/{case_id}:close` (on the window's API, a trusted client closes its case with `{"save": true|false}`)

**Opening after a stop.** A server that is stopped closes its cases: a run is
cancelled, a project file with nothing left to save leaves no working folder,
and changes that were not saved are kept. The next `cases:open` of such a
project file is refused with 400 `precondition_failed` and `details` of `code`
`leftover_working_folder`, `leftover` (the answers it takes) and
`file_is_newer`. Send the body again with `leftover`:

- `"recover"` opens the file with those changes and saves them in it. When the
  file was changed since, they are saved beside it under a new name.
- `"discard"` opens the file as it was last saved.

A case folder with unsaved changes opens as it was last saved and says so in
the answer; `leftover` works for it too. The answer has `left_work` with
`state` (`waiting`, `recovered`, `discarded`), `changes` and `project_file`.
On the command line the same choice is `--leftover recover|discard`.
In the window, `application.window.get_started` takes `leftover` with `action`
`open_case` and answers `left_work` the same way. Without it the window asks the
person, and `left_work` says `waiting`.

**Closing during a run.** `:close` is refused with 400 `precondition_failed`
and `details` of `error` `run_active`, `operation` and `job_ids`. With
`{"cancel_run": true}` it stops the run and then closes.

### Application operations

`POST /api/v1/application/operations/{operation_id}:execute` runs an operation
that belongs to FoamMesh and not to a case. The body is
`{"parameters": {...}}`.

**Solver environment** (the setting of Preferences > OpenFOAM runtime):

- `application.solver_environment.get`: `values`, `stored`, `fixed` (key: who
  fixed it for this session), `managed_by`, `in_use` (`kind`, `distribution`,
  `user`, `bashrc`, `gmsh_python`), `looked_after_by`, `core_limit` (`cores`,
  `set_by`), `problems`, and `settings_revision`.
- `application.solver_environment.set` with `values` and, optionally,
  `expected_revision` (the `settings_revision` of `get`). Keys not given keep
  their value; `null` or `""` clears one. It answers like `get`, with `changed`,
  `saved`, `session_only`, `searching` and `probing`. OpenFOAM and Gmsh are
  looked for again after the answer.
- `application.solver_environment.validate` with optional `values`, put over
  the current ones for this question only: `ok`, `openfoam`, `gmsh` and
  `problems` (`tool`, `text`). It stores nothing. It starts the WSL machine, so
  allow it two minutes.

The keys of `values`: `exec_mode` (`wsl`, `native`), `wsl_mode` (`auto`,
`existing`), `wsl_distro`, `wsl_user`, `bashrc`, `gmsh`, `max_cores`.

Refusals: 400 `validation_failed` with `details.refusals` (`key`, `code`,
`text`; the codes are `unknown_field`, `wrong_type`, `not_a_choice`,
`not_usable`, `conflict`); 409 `revision_conflict` with
`details.current_settings_revision`.

### State, operations, and artifacts

- `GET /api/v1/cases/{case_id}/snapshot`
- `GET /api/v1/cases/{case_id}/fields/{field_id}`
- `POST /api/v1/cases/{case_id}/operations/{operation_id}:execute`
- `GET /api/v1/cases/{case_id}/history`, `/artifacts`, and `/events`
- `GET /api/v1/cases/{case_id}/jobs/{job_id}`
- `POST /api/v1/cases/{case_id}/jobs/{job_id}:cancel`
- `GET /api/v1/cases/{case_id}/jobs/{job_id}/log?tail_lines&offset`
- `GET /api/v1/cases/{case_id}/console?after_line&limit&min_level`
- `GET /api/v1/cases/{case_id}/status?after` (the status line)

A run that goes on is listed by `GET /jobs/{job_id}` and `mesh.runs` with the
status `running` and its `job_id`. `:cancel` takes that id or the run id. An id
that is not of this case is refused with 400 `job_not_found`, and `details` has
`active_job_ids`; a run that has ended answers `cancelled: false` with its
`status`.

Rows of `gmsh.structure.rows`, `gmsh.entity_controls.rows` and
`gmsh.native_fields.rows` name entities by number, and a change of the geometry
can give the numbers to other entities. Each stored row therefore holds
`picked_on`, the geometry its numbers were read from. `configuration.patch` and
`configuration.dry_run` answer `entity_numbers` for the rows you send: the
`geometry_ids` there are, and for each row `taken_for`, `present` or `earlier`.

- A row with new numbers and no `picked_on` is taken for the present geometry.
- A row whose entities it had already keeps its geometry, whatever else you
  change and also when you leave `picked_on` out. If the geometry has changed
  since, it is `earlier`, and a run refuses it by name.
- After reading the entities again, send the row with the `picked_on` of the
  answer: that says the numbers are those of that geometry.

Geometry, meshing, QA, transforms, repairs, import, and export all use the
operation execution endpoint. Parameter and capability metadata comes from
`/api/v1/operations`.

### Presentation

- `GET /api/v1/cases/{case_id}/presentation/snapshot`
- `POST /api/v1/cases/{case_id}/presentation/operations/{operation_id}:execute`

## CLI

```text
foammesh version
foammesh generate <surface> -o <case_dir>
foammesh mesh <surface> -o <case_dir>
foammesh checkmesh <log>
foammesh info <case> [--json|--report F]
foammesh check <case> [--quiet]
foammesh transform scale|translate <case> "X Y Z"
foammesh transform rotate <case> <axis> <deg> [--pivot "X Y Z"]
foammesh restore <case>
foammesh import-mesh <case> <src> [--format fluent|gmsh|... | --from-case]
foammesh export <case> <format> [dest]
foammesh formats
foammesh history <case>
foammesh serve --token T --allow-root DIR [--host H --port P]
```

Workflow, mesh, import, export, and history commands execute the same
in-process facade operations as REST and the desktop.
