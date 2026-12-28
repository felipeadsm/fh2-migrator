---
name: fh2-migrate
description: Migrate, verify or study the data of a DJI FlightHub 2 Cloud project moving to FlightHub 2 On-Premises with the fh2-migrator repository (flight routes with folders, map annotations, media folders and files, 2D/3D models, flight areas, flight history). Use when the user asks, in any language, to migrate, transfer, check, verify or study FH2 Cloud data for On-Premises (OP), or mentions fh2-migrator, fh2mig, state.db, or FH2 routes, annotations, media or 3D models in a migration context. Do not use for general FlightHub 2 API integration (middleware, CAD, VMS, Event API); that is a different skill.
---

# fh2-migrate: move a project from FH2 Cloud to FH2 On-Premises

A step-by-step, safe procedure for an agent (Claude Code, Codex, Cursor or another) to migrate a project with
`fh2-migrator`. It applies to any organization and project. The sources of truth are the code (`src/fh2mig`), the
`README.md`, the tests (`tests/`) and the measurements on real installations, summarized in
[references/onprem-contract.md](references/onprem-contract.md). Anything not measured is marked **not validated**: do
not treat it as fact, and do not invent endpoints or On-Premises behavior.

"OP" means FlightHub 2 On-Premises. The CLI prints in Portuguese; literal messages and report fields are quoted here as
they appear, with their meaning.

## Safety rules (always apply, before any other instruction)

1. **The Cloud is read-only.** No command or script writes to the Cloud. All writes go to the OP.
2. **Before any write to the OP** (`upload`, `stream`, `folders` and `points` without `--dry-run`, `run`), get the
   user's written confirmation for that batch: **OP host**, **destination project** (exact name on the OP) and
   **groups**. Never use `--yes` without explicit authorization for that batch. Authorization for one batch does not
   carry over to the next.
3. **Never read, print, repeat or copy tokens** (`.env`, `.env.onprem` and any `.env.*`). To learn the configuration,
   read only variable names or non-secret keys (`STATE_DB`, `DOWNLOAD_DIR`, `REPORT_DIR`, `CREATE_MISSING_PROJECTS`,
   `PROJECT_MAP`, `EXCLUDE`). Do not commit `.env*` or `data/`.
4. **Git:** commit only when the user asks; never `git push` without an explicit request.
5. **Back up the state before touching it** (before any `upload`, `folders`, `points`, `--retry-failed`, an `analyze`
   that rewrites the inventory, or any manual fix): `data/<org>/state/state.db` (see [State backup](#state-backup)).
   The state is the only protection against duplicating data on the OP.
6. **When in doubt, ask instead of deciding:** whether a folder is meaningful or junk, what to exclude, the project name
   on the OP, whether to send rejected formats, whether to resend something. In Claude Code use the `AskUserQuestion`
   tool; in other agents, ask in chat with short options.
7. **Do not fix OP data on your own:** do not change altitude (Z), do not resend automatically, do not delete anything
   on the OP, do not edit the OP virtual machine.
8. **Communication:** reply in the user's language and end each reply with a status checklist:

   ```
   Where we are
   - [x] done: ...
   - [ ] needs the user: ...
   - [ ] remaining: ...
   - [ ] open issues / risks: ...
   ```

## How the tool works (summary)

- **One Cloud organization per set of `.env` files.** `.env` (organization A), `.env.org-b` (organization B) and
  `.env.onprem` (shared destination: `ONPREM_HOST`, `ONPREM_USER_TOKEN`, `ONPREM_ORG_UUID`,
  `CREATE_MISSING_PROJECTS`, `PROJECT_MAP`). `--env-file` is repeatable: the last non-empty value wins.
- **One SQLite state per organization:** `data/org-a/state/state.db`, `data/org-b/state/state.db` (the path comes from
  `STATE_DB`). Reports go to `data/<org>/reports/`, downloads to `data/<org>/downloads/`.
- **Repeatable phases:** `analyze` (inventory, read-only) -> `download` -> `upload` (or `stream`: download, send and
  delete) -> `verify`. Repeating a command only redoes what is pending; `--retry-failed` puts failures back in the queue.
- **Groups:**
  - `analyze --groups`: `meta,media,trash,waylines,models,map,areas,offline,tasks`
  - `download --groups`: `areas,media,models,offline,tasks,waylines`. Annotations (`map`) are not a download group:
    their JSON is exported (and marked as downloaded) by **any** `download`; use `--groups tasks` or `waylines`.
  - `upload --groups`: `media,waylines,models,map,areas`; `map`, `models` and `areas` require `--experimental`.
- **Extras:** `check [--onprem]` (read-only), `status`, `folders` (only the curated media folder structure:
  `--max-depth`, `--skip`, `--dry-run`, `--yes`), `points` (points from a CSV as annotations; writes to the OP),
  `export-flights` (offline), `verify --check-dest --no-check-source`.
- **Project on the OP:** the recommended path is for the user to create it in the OP interface with the same name. With
  `CREATE_MISSING_PROJECTS=false` (set in `.env.example`; when the variable is missing the code assumes `true`) a wrong
  name becomes a clear error, not a duplicate project. Use `PROJECT_MAP="Cloud name=OP name"` when names differ.
  Creation through the API has **never been tested on a real OP**.

Ready-made commands for PowerShell and Docker: [references/commands.md](references/commands.md). Basic form:

```powershell
docker run --rm -e PYTHONPATH=/work/src -v "${PWD}:/work" -w /work fh2mig-dev <command> `
  --env-file .env --env-file .env.onprem -p "<Project>" ...
```

`PYTHONPATH=/work/src` makes the image use the code in the folder (the image may contain older code). The alternative is
`docker build -t fh2mig-dev .`.

**Interactive confirmation:** commands that write to the OP ask for confirmation in the terminal. An agent's shell
usually has no TTY, so the confirmation fails and the command aborts without writing. Either the **user runs** the
command in their own terminal (with `-it`) or, with explicit authorization for that batch, the agent runs it with `--yes`.

## Procedure for a new project

Follow the order. Each step ends with what was found and the status checklist. Do not move on to a write step without
the confirmation in rule 2.

### 1. Pre-check (read-only)

- OP reachable: in the installations measured, the backend (OpenAPI) was on port **30812** and the interface on **81**
  (`Test-NetConnection <host> -Port 30812`). The host comes from `.env.onprem`; do not print the token.
- Token and project mapping: `check --onprem` (lists the OP projects and says whether the destination exists).
- Disk space: `Get-PSDrive C` and `docker system df`. Compare with the volume shown in step 3.
- Back up the organization's `state.db` (see [State backup](#state-backup)).
- Check for another `fh2mig` running on the same organization (`docker ps`): never two processes on one state.

### 2. Inventory (read-only)

`analyze -p "<Project>" --no-probe`. If the project has an old inventory without the route hierarchy (the study shows
"NO HIERARCHY IN STATE"), run `analyze -p "<Project>" --groups waylines --no-probe`. `analyze` rewrites only the
inventory; progress (`dl_status`, `up_status`) is preserved.

### 3. Study before migrating (no writes to the OP)

Run the study on the **backup copy** of the state:

```powershell
docker run --rm -v "${PWD}:/work" -w /work --entrypoint python fh2mig-dev `
  skills/fh2-migrate/scripts/study_state.py --db data/org-a/state/backups/<file>.db -p "<Project>"
```

For each project it shows: inventory by kind with download and upload status; routes (total, folders, types, names with
`_`, repeated names, renames already done); annotations (layers, elements by type, types outside the default map, points
without Z, `clampToGround`, system layers with elements, how much is already recorded as sent); media (files, volume,
`file_type`, videos, curated folders); models (volume, format guessed from the name, accepted or rejected); grouped
upload failures. For ad hoc SQL queries: [references/state-study.md](references/state-study.md).

Give the user a summary and the decisions that are theirs: repeated names or names with `_` (they will be renamed),
system layers with elements (they go to the OP system layer), which media is worth migrating and what to exclude,
rejected models.

### 4. Project on the OP

`check --onprem` says "encontrado" (found), "NÃO EXISTE" (does not exist) or "será criado" (will be created). If it does
not exist, ask the user to create it in the OP interface with the exact name (recommended) or to fix `PROJECT_MAP`. Do
not turn on `CREATE_MISSING_PROJECTS` without the user's decision (not validated).

### 5. Routes and annotations (light, first priority)

1. `download -p "<Project>" --groups waylines,areas,tasks` (only reads the Cloud; writes to `data/`).
2. Confirm the batch (rule 2), back up, then `upload -p "<Project>" --groups waylines`.
3. Confirm the batch, then `upload -p "<Project>" --groups map --experimental`.
4. Flight areas (`--groups areas --experimental`) only if the user decides so: the format may not be recognized, and
   the message then says to migrate manually with the geofence file.

### 6. Verification

Run `verify --check-dest --no-check-source` and analyze the report. See [Verification](#verification) below.

### 7. Media

1. Curated structure: `folders -p "<Project>" --dry-run`, show the list to the user, confirm, then
   `folders -p "<Project>"` (without `--dry-run`). It only creates folders; it sends no files and excludes nothing.
2. Media files **only after an explicit user decision** on the scope (`EXCLUDE` in the organization's `.env` is better
   than a one-off `--exclude`). If the disk cannot hold the volume, use `stream` instead of `download` + `upload`. Test
   with a small batch first.
3. Videos: send one first and check that it appears in the OP listing (see troubleshooting).

### 8. 3D models

Only after measuring, on the OP virtual machine, the real disk usage of a small batch (the OP panel does not show the
real cost). The migrator **does not filter by format**: rejected formats (ply, obj, normal_ply, osgb) download and then
fail on upload with 221005. Decide with the user: download and send only what is accepted, convert, or accept the
failures. Never mark items as excluded in the state without a backup and authorization.

Conversion to 3D Tiles (obj, ply -> b3dm; normal_ply -> pnts; osgb has no converter): use the `fh2mig-3d` compose
service (image with numpy/trimesh/pyproj).

1. `docker compose run --rm fh2mig-3d convert-models --dry-run` shows how many models of each format exist (accesses
   neither the Cloud nor the OP).
2. `convert-models -p "<Project>"` converts on disk (`<downloads>/_convertidos`), still without writing to the OP.
3. Write to the OP: confirm host, project and group with the user, then run `upload -p "<Project>" --groups models
   --experimental --convert-models`. Before that, send a small batch to a test folder and ask the user to check
   position, **height**, texture and color on the OP map (conversion does not correct Z).
4. Dropped in the conversion: the `AT/` folder, point cloud normals and levels of detail. Tell the user.

The compose services always use `data/state`, `data/downloads` and `data/reports`, ignoring the paths in `.env`. With
one folder per organization, set `HOST_DATA_DIR=./data/<org>` in the environment before running them.

## Verification

`verify --check-dest --no-check-source` is read-only and checks (code in `src/fh2mig/phases/verify.py`):

- **Media and routes by count:** `midia_no_op` (media on the OP) against `midia_enviada_(arquivos+pastas)` (media sent),
  and `rotas_no_op` against `rotas_enviadas` (routes). More on the OP than was sent may be content that already existed
  there, such as the `Record` folder.
- **Media tree** (`arvore`): folders missing, misplaced or renamed by the OP, with missing files or different byte
  counts, incomplete listings, and listings where the OP ignored `parent_id`. `ok: true` only with none of these.
- **Failures** (`falhas`) of download and upload, grouped by error.
- **Annotations** (`anotacoes`): matches each element by the id recorded in the state, reports those that disappeared
  from the OP (`sem_par_no_op`) and those not sent (`sem_registro_no_estado`), and compares altitude. Writes
  `anotacoes-<project>.csv` to the reports folder.

How to read every field: [references/verification.md](references/verification.md). When interpreting: do not correct
altitude, do not resend automatically, report to the user with numbers and examples, and record what is still open in
the checklist.

## State backup

```powershell
docker run --rm -v "${PWD}:/work" -w /work --entrypoint python fh2mig-dev `
  skills/fh2-migrate/scripts/backup_state.py data/org-a/state/state.db
```

It uses the SQLite backup API (safe with WAL), writes to `data/<org>/state/backups/state-YYYYMMDD-HHMMSS.db`, checks
integrity and does not change the original. Run it with no `fh2mig` active on the same organization.

## Stale state and reconciliation

If someone deletes folders or items directly on the OP, the state still says "sent". Symptoms: errors 217023 or 217028
when sending to a folder that no longer exists, `verify` with missing folders. Reconciling means writing to the state:
only with a backup, only with the user's authorization, through a script reviewed with them, setting only the affected
items back to pending. Details and errors: [references/troubleshooting.md](references/troubleshooting.md).

## What is NOT validated

Do not state any of this as certain. If the user depends on one of these points, propose a small test in an OP test
project:

- Project creation through the API (`CREATE_MISSING_PROJECTS=true`): never tested on a real OP.
- `points`: tested only against the fake server in the tests. Start with `--limit`.
- Videos: the OP may accept the callback and not list the video (see [troubleshooting](references/troubleshooting.md)).
  Test with one video before sending in volume.
- ply, obj, normal_ply and osgb models: rejected (221005) as they are. obj, ply and normal_ply can be converted to 3D
  Tiles (`--convert-models`, validated only with small models; height not confirmed); osgb has no converter.
- Real disk cost of models on the OP: not measured (the panel only adds up the size of accepted zips).
- `.las` files: behavior on the OP not measured.
- Loss of elements from the `default` system layer on the OP after upload: seen once, cause unknown.
- Flight areas on the OP: contract not confirmed.
- Performance of large uploads (media and models): not measured.
- Map elements created in the Cloud after the upload: there is no command to send them later.

## References

- [references/commands.md](references/commands.md): ready-made commands (PowerShell + Docker) for each phase.
- [references/onprem-contract.md](references/onprem-contract.md): measured OP contract (V2.0.0 -> V2.1.0).
- [references/verification.md](references/verification.md): how to check and interpret media, routes and annotations.
- [references/state-study.md](references/state-study.md): state queries (SQL) and `kv` keys.
- [references/troubleshooting.md](references/troubleshooting.md): errors (214003, 217001, 217023/217028, 221005,
  221018), media callback that ignores `parent_id`, stale state.
- `scripts/study_state.py` (read-only) and `scripts/backup_state.py`.
