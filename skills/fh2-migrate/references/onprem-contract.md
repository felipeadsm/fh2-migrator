# Measured FH2 On-Premises contract (V2.0.0 -> V2.1.0)

Measured on real OP installations. Anything not measured is marked. Other versions may differ.
Matching code: `src/fh2mig/onprem.py`, `src/fh2mig/storage.py`, `src/fh2mig/phases/upload.py`.

## General

- Prefix `/openapi/v2.0` on the backend (port 30812 where measured). The web interface was on port 81.
- Authentication: `ONPREM_AUTH_MODE` = `x-user-token`, `bearer` or `both` (default `both`).
- Projects: `GET /openapi/v2.0/manage/api/v1/organizations/{org}/projects` (pages of 100).
  Creation (`POST` on the same route): **not validated on a real OP**.

## Upload flow

1. STS per project: `POST .../storage/api/v1/workspaces/{ws}/sts`.
2. `PUT` of the object to the S3-compatible storage. The credential is **write-only**: listing the bucket returns `AccessDenied`.
3. Registration callback on the matching service (media, route or model).

## Routes

- List: `GET .../wayline/api/v1/workspaces/{ws}/web-waylines` (pages of 10).
- Create a folder: `POST .../wayline/api/v1/workspaces/{ws}/waylines` with `{"name", "parent_id", "file_type": 1}`.
- Import a KMZ: `POST .../import-callback` with `parent_id`; processing is asynchronous and is followed at
  `GET .../wayline-import-state?request_id=...` (up to 180 s per route in the migrator).
- Delete: `DELETE .../waylines/{id}` (the migrator does not use it; for manual cleanup decided by the user).
- **214003:** name with `_`, or name already present anywhere in the **whole** route library (even in another folder).
  The migrator replaces `_` with `-` and tries ` (2)` ... ` (5)` for duplicates; each rename is stored in
  `kv wl_renamed:{ws}:{route_id}`.
- Created folders are stored in `kv wl_folder:{ws}:{cloud_folder_id}`; the OP default folder in `kv wl_default:{ws}`.

## Media

- The callback **ignores `parent_id`**. The file position comes from the `path` field (`"A/B/C"`, with the **original**
  Cloud names, case-sensitive). Folders are reused by name.
- Sibling folders with the same name would be merged by `path`, so the migrator gives them unique names
  (`name`, `name (2)`).
- The callback needs the Cloud `file_type` (video = 3); without it a video is classified as an image.
- **Videos:** the OP may accept the callback and not show the video in the listing (`display_status = 2`) when the OP's
  own video processing fails. See troubleshooting.
- The `Record` folder already exists on the OP (live recordings); `folders` does not recreate it.

## Map annotations

- Element types are the same in the Cloud and on the OP: `0` point, `1` line, `2` polygon, `7` circle. The default
  `ELEMENT_TYPE_MAP` is the identity. The OP accepts any `type` without validating the geometry (3 and 6 show up as a
  folder, 4 becomes a line), so types outside the map are counted but not sent.
- OP system layers are matched by the layer `type`: `1` default (`default`), `2` `share`, `7` `dji_app`. `4` is the
  visual cone (`visualcone`), a child layer. The migrator uses the system layer the OP already has instead of creating one.
- The element resource is sent as is (including `user_id`, `user_name`, `remark`, `clampToGround`, Z).
- Idempotent upload: each layer and element sent is stored in `kv map:{cloud_project}:g:{id}` and
  `kv map:{cloud_project}:e:{id}`. Repeating recreates nothing; elements created in the Cloud after the upload are
  **not** picked up on their own (a finished `map_groups` item does not go back to the queue).
- Move elements between layers: `POST .../element-groups/move` with `{"target_layer_id", "element_ids"}`.
- **Altitude:** ground-clamped points (`clampToGround=true`) come back from the OP with a different Z. In the measured
  cases, OP Z = Cloud Z + N (local geoid undulation), with a spread of centimeters: this is a change of vertical
  reference, not an upload error. The migrator does not change Z.
- **Loss:** in one migration, elements of the `default` system layer disappeared from the OP after being sent. Cause
  unknown; `verify --check-dest` reports this case as `sem_par_no_op`.

## 2D/3D models

- Folders: `POST .../model/api/v1/workspaces/{ws}/files` (`file_type: 1`). The OP ships with its own folders (such as
  `2DConstructRecord`) and rejects a duplicate folder with **217001**: the migrator reuses the existing one. The OP
  strips a `(1)` suffix from folder names.
- Accepted: `pnts`, `b3dm`/`b3dms`, 2D TIFF (needs the `.tif` extension; the migrator detects it by content), and the
  zips tested that had no format suffix in their name.
- Rejected with **221005**: `ply`, `obj`, `normal_ply`, `osgb`. Repackaging (original zip, only the model folder, loose
  files at the root) does **not** help: the OP unpacks the file (unzip 100%) and only recognizes 3D Tiles packages
  (`terra_b3dms/` or `terra_pnts/` with `tileset.json`).
- Accepted **after conversion** to 3D Tiles (`fh2mig convert-models` / `upload --convert-models`, module
  `src/fh2mig/convert3d.py`): `obj` and `ply` (textured mesh) become `b3dm` (`sub_file_type` 6); `normal_ply` becomes
  `pnts` (`sub_file_type` 8). The OP processed all three (job 100%, no error) and showed thumbnail, texture and color.
  Horizontal position and scale were checked on the map; **height not confirmed** (conversion does not correct Z).
- `osgb`: no converter (the texture embedded in the OSG format is not exported by the available OSG converter).
- **221018:** TIFF sent with a `.zip` name (fixed by content detection).
- The OP panel only adds up the size of accepted zips. Real disk usage was **not measured** (it needs a measurement on
  the virtual machine, before and after a small batch).

## Flight areas

`POST .../map/api/v1/workspaces/{ws}/flight-areas`: **contract not confirmed**. If the Cloud format is not recognized,
the migrator fails with a message asking for manual migration with the geofence file.

## Not measured

Project creation through the API, `.las`, disk cost of models, performance in volume, and the cause of the lost elements.
