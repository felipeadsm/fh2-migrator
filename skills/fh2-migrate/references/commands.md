# Ready-made commands (Windows, PowerShell + Docker)

Run them from the root of the `fh2-migrator` repository. Replace `<Project>` with the exact name in the Cloud and pick
the `--env-file` pair of the organization:

| Organization | Files | State |
|---|---|---|
| Organization A | `--env-file .env --env-file .env.onprem` | `data/org-a/state/state.db` |
| Organization B | `--env-file .env.org-b --env-file .env.onprem` | `data/org-b/state/state.db` |
| Another organization | create `.env.<org>` from `.env.example`, with its own `STATE_DB`, `DOWNLOAD_DIR` and `REPORT_DIR` in `./data/<org>/...` | `data/<org>/state/state.db` |

To keep commands short, define functions in the PowerShell session (this writes nothing):

```powershell
function fh2mig { docker run --rm -e PYTHONPATH=/work/src -v "${PWD}:/work" -w /work fh2mig-dev @args }
function fh2mig-it { docker run --rm -it -e PYTHONPATH=/work/src -v "${PWD}:/work" -w /work fh2mig-dev @args }
```

`fh2mig-it` is for the user to run, in their own terminal, the commands that ask for confirmation. An agent's shell has
no TTY: there, use `fh2mig` and, for writes, only with `--yes` authorized for the batch.

If the image does not exist or `pyproject.toml` changed: `docker build -t fh2mig-dev .`

## Read-only (the agent may run these)

```powershell
# OP connectivity (host from .env.onprem; do not print the token)
Test-NetConnection <op-host> -Port 30812
Test-NetConnection <op-host> -Port 81

# environment, token and Cloud -> OP mapping
fh2mig check --onprem --env-file .env --env-file .env.onprem

# inventory of one project (Cloud, read-only)
fh2mig analyze --env-file .env --env-file .env.onprem -p "<Project>" --no-probe
fh2mig analyze --env-file .env --env-file .env.onprem -p "<Project>" --groups waylines --no-probe   # brings the route hierarchy

# progress from the local state
fh2mig status --env-file .env --env-file .env.onprem

# destination check (read-only)
fh2mig verify --check-dest --no-check-source --env-file .env --env-file .env.onprem

# folders that 'folders' would create (does not write)
fh2mig folders --env-file .env --env-file .env.onprem -p "<Project>" --dry-run

# points that 'points' would create (does not access the OP)
fh2mig points --env-file .env --env-file .env.onprem -p "<Project>" --csv data/points.csv --dry-run

# open formats of the flight history already downloaded (offline)
fh2mig export-flights --env-file .env --env-file .env.onprem -p "<Project>"

# state backup and study
docker run --rm -v "${PWD}:/work" -w /work --entrypoint python fh2mig-dev skills/fh2-migrate/scripts/backup_state.py data/org-a/state/state.db
docker run --rm -v "${PWD}:/work" -w /work --entrypoint python fh2mig-dev skills/fh2-migrate/scripts/study_state.py --db data/org-a/state/backups/<file>.db -p "<Project>"
```

`verify` without `--no-check-source` also queries the Cloud (read) to measure drift since the analysis.

## Download (reads the Cloud, writes only to `data/`)

```powershell
fh2mig download --env-file .env --env-file .env.onprem -p "<Project>" --groups waylines,areas,tasks
fh2mig download --env-file .env --env-file .env.onprem -p "<Project>" --groups media --limit 200   # test
fh2mig download --env-file .env --env-file .env.onprem -p "<Project>" --groups models --limit 5    # test
```

Any `download` also exports the JSON files (project, annotations, areas) and marks them as downloaded.

## Writes to the OP (only after the rule 2 confirmation and the backup)

```powershell
# routes, with the Cloud folders
fh2mig-it upload --env-file .env --env-file .env.onprem -p "<Project>" --groups waylines

# map annotations
fh2mig-it upload --env-file .env --env-file .env.onprem -p "<Project>" --groups map --experimental

# points from a CSV as annotations (review the plan with --dry-run first)
fh2mig-it points --env-file .env --env-file .env.onprem -p "<Project>" --csv data/points.csv --layer "Assets/Towers"

# curated media folder structure (default --max-depth 3)
fh2mig-it folders --env-file .env --env-file .env.onprem -p "<Project>"

# media in two phases or streaming (scope decided by the user)
fh2mig-it upload --env-file .env --env-file .env.onprem -p "<Project>" --groups media
fh2mig-it stream --env-file .env --env-file .env.onprem -p "<Project>" --groups media

# models (experimental; check the disk cost first)
fh2mig-it upload --env-file .env --env-file .env.onprem -p "<Project>" --groups models --experimental

# obj/ply/normal_ply models: the OP only accepts 3D Tiles; use the fh2mig-3d image (docker compose build fh2mig-3d)
# the compose services use data/state, data/downloads and data/reports; for one folder per organization, set:
$env:HOST_DATA_DIR = "./data/<org>"
# classify without converting and without accessing the Cloud or the OP
docker compose run --rm fh2mig-3d convert-models -p "<Project>" --dry-run
# convert on disk only (<downloads>/_convertidos)
docker compose run --rm fh2mig-3d convert-models -p "<Project>"
# write to the OP (confirm host, project and group first): converts what is missing and sends it
docker compose run --rm fh2mig-3d upload -p "<Project>" --groups models --experimental --convert-models

# put failures back in the queue (only after understanding the error)
fh2mig-it upload --env-file .env --env-file .env.onprem -p "<Project>" --groups waylines --retry-failed
```

For the agent to run one of these itself, with explicit authorization for that batch: replace `fh2mig-it` with `fh2mig`
and add `--yes`. The screen before the write shows the OP, the masked token, the projects and the kinds.

## Configuration (no secrets)

- `PROJECT_MAP=Cloud name=OP name;Other=Other name` when names differ (accents and case are ignored).
- `CREATE_MISSING_PROJECTS=false` (recommended; when the variable is missing the code assumes `true`).
- `EXCLUDE=Folder/Sub;Other/*` in the organization's `.env` to leave media folders out of every phase.
- `ELEMENT_TYPE_MAP` empty (identity 0,1,2,7). Change it only with a new measurement on the OP.

To see the configuration without exposing secrets, read only the lines of known keys, for example:
`Select-String -Path .env,.env.onprem -Pattern '^(STATE_DB|DOWNLOAD_DIR|REPORT_DIR|CREATE_MISSING_PROJECTS|PROJECT_MAP|EXCLUDE)='`.
Never read the whole file or any `*_TOKEN` line.
