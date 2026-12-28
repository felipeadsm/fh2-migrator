# DJI FlightHub 2 Migrator: Cloud to On-Premises

**English** | [Português](README.pt.md)

`fh2-migrator` is a command-line tool that migrates projects from **DJI FlightHub 2 Cloud** to **DJI FlightHub 2 On-Premises**
(大疆司空 2 公有云 → 私有化部署): media, flight routes, 2D/3D models, map annotations and flight history.

It is built for large libraries (hundreds of thousands of files, several TiB): every step can be interrupted, resumed,
repeated and verified. It has been used on real projects, not only against mocks.

> **Unofficial project.** Not affiliated with, endorsed by or supported by DJI. Part of the Cloud inventory relies on
> endpoints that DJI does not document and may change without notice. Use it only with organizations and data you are
> authorized to access, and try it on a test project first.
>
> The CLI messages and code comments are in Portuguese. This README and the agent skill are in English.

## What it migrates

| Data | Cloud → On-Premises | Status |
|---|---|---|
| Media folders and files | Hierarchy preserved | Upload checked on a real installation with small batches; large-volume throughput not measured yet |
| Flight routes (waypoint, 2D/3D mapping, strip, solid) | KMZ import, folders recreated | Checked on a real installation |
| Map annotations (points, lines, polygons, circles) | Layers and elements, idempotent | Checked on a real installation (`--experimental`) |
| 2D/3D models | Library folders recreated; `obj`/`ply` optionally converted to 3D Tiles | Checked with small models (`--experimental`) |
| Flight areas (geofence) | Best effort | Not confirmed (`--experimental`) |
| Flight history | Exported to CSV, GeoJSON, KML and GPX | No write equivalent on-premises |
| Recycle bin | Inventory only, with permanent deletion dates | Never downloaded or restored |
| Your own points (poles, towers, assets) | CSV → map annotations (`points`) | Tested against the fake server only; its predecessor sent over 2,000 points to a real installation |

Checked against On-Premises V2.0.0 and V2.1.0. It does **not** migrate users, organizations, devices, licenses or live streams.

## Safety

- **The Cloud is read-only.** No command writes to it or deletes from it.
- Nothing is deleted on-premises either. Commands that write there show the host and projects, then ask for confirmation.
- A mistyped project name is an error, not a new project, when `CREATE_MISSING_PROJECTS=false` (set in `.env.example`).
- Tokens live only in git-ignored `.env` files. They are masked in output and never stored in the state database.
- Redirects are never followed on API calls, so tokens are not forwarded to another host.

## How it works

```mermaid
flowchart LR
    cloud[("FlightHub 2 Cloud<br/>read-only")]
    analyze["1. analyze"]
    state[("Local state<br/>SQLite")]
    download["2. download"]
    disk[("Local disk")]
    upload["3. upload"]
    stream["stream<br/>file by file"]
    onprem[("FlightHub 2<br/>On-Premises")]
    verify["4. verify<br/>read-only reports"]

    cloud --> analyze --> state
    cloud --> download --> disk --> upload --> onprem
    cloud --> stream --> onprem
    state -. "pending items" .-> download & upload & stream
    state -.-> verify
    onprem -.-> verify
```

Each item has a row in a local SQLite database with its source id, destination id, size and status. Media uploads
follow the platform's own flow: temporary STS credentials, S3-compatible upload, then a registration callback.

**Keep the state database as safe as the data.** On-Premises does not deduplicate by content, so losing the state and
uploading again creates duplicates.

## Quick start

Requirements: Docker, a Cloud organization token and, for uploads, the host, token and organization UUID of the
On-Premises installation.

```bash
git clone https://github.com/felipeadsm/fh2-migrator.git
cd fh2-migrator
docker build -t fh2mig-dev .
cp .env.example .env && chmod 600 .env      # then fill it in

# shortcut used in the examples below
fh2mig() { docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD":/work -w /work fh2mig-dev "$@"; }

fh2mig check                 # validates .env, token and visible projects (read-only)
fh2mig analyze --no-probe    # full inventory, nothing is downloaded
```

<details><summary>PowerShell shortcut</summary>

```powershell
function fh2mig { docker run --rm -it -v "${PWD}:/work" -w /work fh2mig-dev @args }
```
</details>

`analyze` prints an inventory like this one (illustrative numbers) and writes CSV lists for you to review:

```text
Projeto     Tipo                     Itens      Volume
Project A   Fotos/vídeos/arquivos   26,661   894.0 GiB
Project A   Rotas (KMZ)                 37     4.1 MiB
```

## Recommended workflow

1. **Analyze** and review the CSV files in `REPORT_DIR` before spending hours on transfers.
2. **Measure** real throughput: `fh2mig measure` downloads up to 128 MB and discards it.
3. **Download a sample**: `fh2mig download -p "Project A" --groups media --limit 200`, then `fh2mig verify --deep`.
4. **Upload to a test project**: `fh2mig check --onprem`, then `fh2mig upload -p "Project A" --groups waylines`.
5. **Migrate**, small and volatile data first (routes, annotations), heavy media last.
6. **Verify**: `fh2mig verify --check-dest`.
7. Run `analyze` again close to your license expiry: the Cloud keeps receiving files while it is active.

### Two phases or streaming?

| | `download` + `upload` | `stream` |
|---|---|---|
| Disk space | Full copy of the data | Only files in transit |
| Time | Download plus upload | About the slower of the two |
| Local backup of the Cloud | Yes | No |

## Commands

| Command | What it does | Writes to On-Premises |
|---|---|---|
| `check [--onprem]` | Validates configuration, token, projects and disk | No |
| `analyze` | Full Cloud inventory and time estimate | No |
| `measure` | Measures real download throughput | No |
| `status` | Progress and remaining time from the local state | No |
| `download` | Downloads to disk, resumable, with SHA-256 | No |
| `upload` | Sends what was downloaded | **Yes** |
| `stream` | Downloads and uploads file by file | **Yes** |
| `folders` | Creates only the curated media folder tree, skipping folders the platform generates | **Yes** |
| `points` | Creates map points from a CSV file | **Yes** |
| `convert-models` | Converts downloaded models to 3D Tiles, on disk only | No |
| `export-flights` | Rebuilds CSV, GeoJSON, KML and GPX from downloaded flights, offline | No |
| `verify` | Checks files, Cloud drift and, with `--check-dest`, the destination | No |
| `run` | Analyze, confirm, migrate and verify | **Yes** |

<details><summary>Common options</summary>

| Option | Commands | Effect |
|---|---|---|
| `--env-file FILE` (repeatable) | all | Layered configuration; the last non-empty value wins |
| `-p, --project NAME` (repeatable) | most | Limits to projects, by name or UUID |
| `-x, --exclude PATH` (repeatable) | analyze, status, download, upload, stream, run | Leaves a media folder out; accepts `*` and `?` |
| `--groups LIST` | analyze, download, upload, stream | Limits data groups, such as `media,waylines,models,map,areas` |
| `--no-probe` | analyze | Skips the throughput sample |
| `--limit N` | download, points, convert-models | Processes at most N items |
| `--retry-failed` | download, upload | Puts failures back in the queue |
| `--experimental` | upload | Allows models, annotations and flight areas |
| `--convert-models` | upload | Converts models before sending |
| `--dry-run` | folders, points, convert-models | Shows the plan only |
| `--deep` | verify | Recomputes every SHA-256 |
| `--check-dest`, `--no-check-source` | verify | Checks the destination; skips the Cloud |
| `--yes` | commands that write | Skips the confirmation prompt |

Run `fh2mig COMMAND --help` for the full list.
</details>

## Configuration

[`.env.example`](.env.example) lists every variable. The main ones:

| Variable | Purpose |
|---|---|
| `CLOUD_HOST`, `CLOUD_USER_TOKEN` | Source. Root host of your region, without `/openapi/v2.0` |
| `ONPREM_HOST`, `ONPREM_USER_TOKEN`, `ONPREM_ORG_UUID` | Destination. Use the backend (OpenAPI) address; its port can differ from the web interface |
| `CREATE_MISSING_PROJECTS` | `false`: the project must already exist on-premises. Creation through the API was never checked on a real installation |
| `PROJECT_MAP` | `Cloud name=On-Premises name;...` when names differ |
| `EXCLUDE` | Media folders to leave out, separated by `;` |
| `DOWNLOAD_DIR`, `STATE_DB`, `REPORT_DIR` | Local paths |
| `CONCURRENCY` | Parallel transfers |

**Several Cloud organizations, one destination:** keep the destination in `.env.onprem` and use one file per
organization, each with its own `STATE_DB`, `DOWNLOAD_DIR` and `REPORT_DIR`:

```bash
fh2mig check --onprem --env-file .env.onprem --env-file .env.org-b
```

## Importing points from a CSV

```csv
name,lat,lon,alt,layer,color
Tower 1,-20.0000,-10.0000,,Assets/Towers,#FF0000
Tower 2,-20.0010,-10.0010,55.5,Assets/Towers,
```

```bash
fh2mig points -p "Project A" --csv data/points.csv --dry-run
fh2mig points -p "Project A" --csv data/points.csv
```

- Required: `name`, `lat`, `lon`. Optional: `alt`, `layer`, `color`, `icon`, `desc`.
- Other column names: `--columns name=ID,lat=LATITUDE,lon=LONGITUDE`.
- Without `alt`, the point is clamped to the ground.
- Points whose name already exists in the Cloud snapshot or on-premises are skipped.
- `--relocate` moves points this command created to the layer now in the CSV. It touches nothing else.

## 3D models

On-Premises processes only 3D Tiles. Other DJI Terra packages upload correctly, then fail to unpack (code 221005).

| Cloud format | What the tool does | Result on-premises |
|---|---|---|
| `b3dm`, `pnts`, 2D TIFF | Sends as is | Accepted |
| `obj`, `ply` (textured mesh) | Converts to `b3dm` | Accepted, with texture and position |
| `normal_ply` (point cloud) | Converts to `pnts` | Accepted, with color |
| `osgb` | No converter | Rejected |

Conversion needs a second image with extra libraries:

```bash
docker compose build fh2mig-3d
docker compose run --rm fh2mig-3d convert-models --dry-run
docker compose run --rm fh2mig-3d upload -p "Project A" --groups models --experimental --convert-models
```

The compose services store everything in `./data/downloads`, `./data/state` and `./data/reports`, whatever the paths in
your `.env`, so use them for the earlier steps too or keep the default paths.

Conversion drops the `AT/` reports, point normals and levels of detail. It does not correct height: compare the result
with the Cloud on the map. Only small models have been tested; packages over 4 GiB are refused by default.

## What we learned about the APIs

Useful if you are building your own integration. Measured behavior, not official documentation.

**Cloud**
- Media pagination is unstable: pages repeat and skip items. The inventory walks folder by folder until unique ids match the declared total.
- The public `/model` list returns at most 10 items. The full library comes from `/model/api/v1/workspaces/{project}/files`.
- Media and map endpoints live at the host root (`/media/api/v1`, `/map/api/v1`), outside `/openapi/v2.0`.
- The recycle bin is purged for good after `expire_days` (30 by default) and is not included in the media count.

**On-Premises**
- The media callback ignores `parent_id`. Files are placed by `path`, and folders are matched by name.
- The media callback needs `file_type`; without it a video is registered as an image.
- Route import rejects names that contain `_` or already exist anywhere in the library (code 214003). The tool renames them.
- For ground-clamped annotations, the Z read back was the Cloud Z plus the local geoid undulation. This is a change of vertical reference, not an upload error.
- Videos can be accepted but stay hidden when the installation's own video processing jobs fail.

More detail: [On-Premises contract](skills/fh2-migrate/references/onprem-contract.md) and
[troubleshooting](skills/fh2-migrate/references/troubleshooting.md).

## Known limitations and roadmap

- [ ] Measure throughput and recovery with a large real upload
- [ ] Send annotations created in the Cloud after the first upload
- [ ] Confirm the flight area format and project creation on a real installation
- [ ] Test large models and `.las` files
- [ ] Translate CLI messages to English

Reports and test results from other FlightHub 2 versions are welcome in the issues. Remove tokens, hosts, coordinates
and project names first.

## Development

Tests are end to end: they run the real CLI against a local HTTP server that imitates the Cloud, the CDN, On-Premises
and S3 storage. No test reaches the internet.

```bash
docker run --rm --entrypoint python -v "$PWD":/work -w /work fh2mig-dev -m pytest -q -p no:cacheprovider
```

The 3D conversion tests are skipped in this image; use `fh2mig-3d` to run them.

```text
src/fh2mig/          cli.py, cloud.py (reads), onprem.py (writes), state.py, convert3d.py
src/fh2mig/phases/   analyze, download, upload, points, verify
tests/               end-to-end tests and the fake FlightHub 2 server
skills/fh2-migrate/  skill for AI coding agents
```

## AI agent skill

The repository ships with [`fh2-migrate`](skills/fh2-migrate/SKILL.md), a skill that teaches coding agents such as Claude
Code, Codex and Cursor to run a migration safely, from the first inventory to the final check.

- **Asks before every write.** The agent confirms host, project and data groups for each batch.
- **Keeps secrets out of the conversation.** It never reads or prints tokens.
- **Backs up the state** before any command that changes it.
- **Separates fact from guess.** What was never checked on a real installation is marked as not validated.

| File | Content |
|---|---|
| [`SKILL.md`](skills/fh2-migrate/SKILL.md) | Safety rules and the step-by-step procedure |
| [`commands.md`](skills/fh2-migrate/references/commands.md) | Ready-made PowerShell and Docker commands |
| [`onprem-contract.md`](skills/fh2-migrate/references/onprem-contract.md) | Measured On-Premises API behavior |
| [`verification.md`](skills/fh2-migrate/references/verification.md) | How to read the `verify` report |
| [`state-study.md`](skills/fh2-migrate/references/state-study.md) | State schema and SQL queries |
| [`troubleshooting.md`](skills/fh2-migrate/references/troubleshooting.md) | Error codes and what to do |
| [`scripts/`](skills/fh2-migrate/scripts) | State backup and read-only project study |

**How to use it.** Open your agent at the repository root and ask, for example, *"Study Project A before we migrate it to
On-Premises"*. Agents that read [`AGENTS.md`](AGENTS.md) find the skill on their own. To register it as a native Claude Code
skill, copy the folder:

```bash
mkdir -p .claude/skills && cp -r skills/fh2-migrate .claude/skills/
```

## Credits

Inspired by [caioboamorte/fh2-project-migrator](https://github.com/caioboamorte/fh2-project-migrator) (MIT), which
covers projects and media through an interactive script. This is a separate implementation with a broader scope.

## License

[MIT](LICENSE). DJI and FlightHub are trademarks of their respective owner.
