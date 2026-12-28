# Troubleshooting

Before acting on any error: back up the state, understand the cause, ask the user. Use `--retry-failed` only after the
cause is fixed.

## OP error codes

| Code | Where | Measured cause | What to do |
|---|---|---|---|
| **214003** | Route import | Name with `_`, or name repeated anywhere in the route library (even in another folder). | The migrator already replaces `_` with `-` and tries ` (2)` to ` (5)`. If it still fails, there are more than 5 routes with that name or it has another rejected character: list the routes and ask the user for a name. |
| **217001** | Model folder | The folder already exists (the OP ships with its own, such as `2DConstructRecord`). | The migrator reuses the existing one. If it shows up as a failure, the folder was created some other way: check the state (`model_folder:`). |
| **217023 / 217028** | Sending to a route, media or model folder | On the OP: the folder recorded in the state was deleted directly on the OP. In the Cloud, the same codes appear when asking for details of models referenced in the offline map that no longer exist. | Stale state: see the section below. In the Cloud: the model may not be downloadable. |
| **221005** | Model callback | Rejected format: `ply`, `obj`, `normal_ply`, `osgb` (the OP only processes 3D Tiles). | `obj`, `ply` and `normal_ply`: run the `fh2mig-3d` service with `upload --convert-models`. `osgb`: no converter, it stays as a failure; tell the user. Do not insist with `--retry-failed` without converting. |
| **221018** | Model callback | TIFF sent with a `.zip` name (old downloads). | The migrator detects TIFF by content and sends it as `.tif`. If it still happens, check the first bytes of the local file. |
| `AccessDenied` | S3 storage | The STS credential is write-only; listing is not allowed. | Expected. Not an upload error. |

## OP behavior that looks like an error

- **The media callback ignores `parent_id`.** The file goes where `path` points (original Cloud names, case-sensitive);
  folders are reused by name. If a file is in the wrong place on the OP, compare the expected `path` (Cloud names) with
  the current folder name on the OP (someone may have renamed it).
- **Sibling folders with the same name** in the Cloud would be merged; the migrator uses `name (2)`. That can explain a
  name difference in the OP tree.
- **An uploaded video does not appear in the listing** (`display_status = 2`). Cause seen on one installation: the OP's
  own video conversion jobs were failing because of licensing. After the fix on the OP, new videos appear; the old ones
  must be sent again.
- **Annotation altitude differs from the Cloud, or elements are gone.** See [verification.md](verification.md). Do not
  fix it on your own.
- **Model folder without the `(1)` suffix.** The OP strips that suffix from the name.

## Stale state (someone deleted things directly on the OP)

Symptoms: 217023/217028 on upload, `verify` with `pastas_ausentes` (missing folders), annotations as `sem_par_no_op`.

The state says the item is on the OP. The migrator does not resend what is `done`, and folders recorded in `kv` are
reused by an id that no longer exists. Reconciling means **writing to the state**:

1. Stop: no `fh2mig` running on the organization.
2. Back up (`scripts/backup_state.py`).
3. Find out, read-only, what exists on the OP (verify or listing) and what the state says.
4. Propose to the user the exact list of affected items and keys and the script that will change them, for example:
   - items: `UPDATE items SET up_status='pending', up_error=NULL, dest_id=NULL WHERE key IN (...)`;
   - route and model folders: `DELETE FROM kv WHERE k IN ('wl_folder:...', 'model_folder:...')`;
   - annotations: delete only the `map:{project}:e:{id}` keys of the missing elements and set the `map_groups` item back
     to `pending` (the upload skips whatever still has a record).
5. Only with explicit authorization, apply it in a transaction and compare the counts before and after.
6. Resend only the reconciled batch, with the rule 2 confirmation.

No reconciliation script is provided: this procedure has **not been validated** end to end. Review each step with the user.

## Environment problems

| Symptom | Likely cause | What to do |
|---|---|---|
| `the input device is not a TTY` | `-it` in the agent's shell | Remove `-it`; write only with authorized `--yes`, or let the user run it. |
| `Aborted!` right after "Confirmar escrita no On-Premises?" (confirm the write) | No TTY and no `--yes` | Nothing was written. Same case as above. |
| Unknown command or option (`folders`, `points`, `--check-dest`) | Image with old code | Use `-e PYTHONPATH=/work/src` or `docker build -t fh2mig-dev .`. |
| `projeto ... não existe no OP e CREATE_MISSING_PROJECTS=false` (project does not exist) | Different name on the OP | Create it in the interface or adjust `PROJECT_MAP`. |
| `organização do OP desconhecida` (unknown OP organization) | `ONPREM_ORG_UUID` empty | The user fills it in `.env.onprem`. |
| `database is locked` | Two processes on the same `state.db` | Wait for or stop the other one; one process per organization. |
| Disk full during download | Volume larger than the disk | `stream`, one project at a time or an external disk; `docker system df` shows what Docker uses. |
| `NO HIERARCHY IN STATE` in the study | Old route inventory | `analyze -p "<Project>" --groups waylines`. |
| `KMZ local ausente` / `modelo local ausente` (local file missing) | Item sent without a download | `download` the group before `upload`. |
