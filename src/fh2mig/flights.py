"""Exporta o histórico de voos (tarefas e trilhas já baixadas) em formatos abertos. Não usa rede.

Por projeto, em `<DOWNLOAD_DIR>/<projeto>/flights/`:
  tasks.csv        uma linha por tarefa de voo (com contagem de pontos, distância e duração da trilha)
  flights.geojson  uma feição por voo com trilha (LineString [lon, lat, altura]) e os dados da tarefa
  flights.kml      os mesmos voos, para Google Earth e similares
  gpx/*.gpx        um arquivo por voo, com hora de cada ponto
Os JSONs originais (`meta/tasks.jsonl` e `tracks/*.json`) continuam sendo a fonte; estes são derivados.
A altura é a informada pela Cloud (`height`); a referência (decolagem ou elipsoide) não é documentada.
"""
from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape

from .paths import resolve_path, safe_join, safe_name
from .phases.download import project_dirs
from .state import State

TASK_COLS = ("uuid", "name", "dock_sn", "flight_status", "status", "task_type", "flight_type", "begin_at", "run_at",
             "end_at", "completed_at", "wayline_uuid", "folder_id", "total_waypoints", "media_upload_status")


def _iso_ms(ts) -> str:
    try:
        return datetime.fromtimestamp(int(ts) / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _pts(track: dict) -> list[dict]:
    return [p for p in (track.get("points") or [])
            if isinstance(p, dict) and p.get("latitude") is not None and p.get("longitude") is not None]


def _label(task: dict, uuid: str) -> str:
    return f"{task.get('name') or 'voo'} {str(task.get('begin_at') or '')[:19]}".strip() or uuid


def _gpx(task: dict, uuid: str, track: dict, pts: list[dict]) -> str:
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<gpx version="1.1" creator="fh2-migrator" xmlns="http://www.topografix.com/GPX/1/1">',
           f"<trk><name>{escape(_label(task, uuid))}</name><desc>{escape(uuid)}</desc><trkseg>"]
    for p in pts:
        ele = f"<ele>{p['height']}</ele>" if p.get("height") is not None else ""
        t = _iso_ms(p.get("timestamp"))
        out.append(f'<trkpt lat="{p["latitude"]}" lon="{p["longitude"]}">{ele}{f"<time>{t}</time>" if t else ""}</trkpt>')
    out.append("</trkseg></trk></gpx>")
    return "\n".join(out)


def export_project(state: State, root: Path, project: str, pdir: str) -> dict[str, int]:
    base = safe_join(root, pdir, "flights")
    (base / "gpx").mkdir(parents=True, exist_ok=True)
    tasks = {r["source_id"]: json.loads(r["meta"] or "{}")
             for r in state.query("SELECT source_id, meta FROM items WHERE project=? AND kind='task'", (project,))}
    local = {r["source_id"]: r["local_path"] for r in
             state.query("SELECT source_id, local_path FROM items WHERE project=? AND kind='track' AND dl_status='done' "
                         "AND local_path IS NOT NULL", (project,))}
    n_tracks = n_points = 0
    gj = (base / "flights.geojson").open("w", encoding="utf-8")
    kml = (base / "flights.kml").open("w", encoding="utf-8")
    gj.write('{"type":"FeatureCollection","features":[')
    kml.write('<?xml version="1.0" encoding="UTF-8"?>\n<kml xmlns="http://www.opengis.net/kml/2.2"><Document>\n')
    first = True
    try:
        with (base / "tasks.csv").open("w", encoding="utf-8", newline="") as fcsv:
            w = csv.writer(fcsv)
            w.writerow([*TASK_COLS, "track_points", "track_distance_m", "track_duration_s"])
            for uuid, t in sorted(tasks.items(), key=lambda kv: str(kv[1].get("begin_at") or "")):
                track, pts = {}, []
                path = local.get(uuid)
                if path:
                    f = resolve_path(root, path)
                    if f.is_file():
                        try:
                            track = json.loads(f.read_text(encoding="utf-8"))
                            pts = _pts(track)
                        except (OSError, ValueError):
                            track, pts = {}, []
                t = {**t, "dock_sn": t.get("_dock_sn") or t.get("sn")}
                w.writerow([*(t.get(c, "") for c in TASK_COLS), len(pts) or "",
                            track.get("flight_distance", "") if pts else "", track.get("flight_duration", "") if pts else ""])
                if not pts:
                    continue
                n_tracks += 1
                n_points += len(pts)
                coords = [[p["longitude"], p["latitude"], p.get("height") or 0] for p in pts]
                geom = ({"type": "LineString", "coordinates": coords} if len(coords) > 1
                        else {"type": "Point", "coordinates": coords[0]})
                props = {"uuid": uuid, **{c: t.get(c) for c in TASK_COLS if c not in ("uuid",)},
                         "distance_m": track.get("flight_distance"), "duration_s": track.get("flight_duration"),
                         "start": _iso_ms(pts[0].get("timestamp")), "end": _iso_ms(pts[-1].get("timestamp"))}
                gj.write(("" if first else ",") + "\n" + json.dumps({"type": "Feature", "properties": props, "geometry": geom},
                                                                  ensure_ascii=False))
                first = False
                kc = " ".join(f"{c[0]},{c[1]},{c[2]}" for c in coords)
                kgeom = (f"<LineString><coordinates>{kc}</coordinates></LineString>" if len(coords) > 1
                         else f"<Point><coordinates>{kc}</coordinates></Point>")
                kml.write(f"<Placemark><name>{escape(_label(t, uuid))}</name><description>{escape(uuid)}</description>{kgeom}</Placemark>\n")
                stamp = str(t.get("begin_at") or "")[:10]
                gname = safe_name(f"{stamp}_{t.get('name') or 'voo'}_{uuid[:8]}", limit=120) + ".gpx"
                (base / "gpx" / gname).write_text(_gpx(t, uuid, track, pts), encoding="utf-8")
    finally:
        gj.write("\n]}\n")
        kml.write("</Document></kml>\n")
        gj.close()
        kml.close()
    return {"tasks": len(tasks), "tracks": n_tracks, "points": n_points}


def export_all(state: State, root: Path, only: set[str] | None = None) -> dict[str, dict[str, int]]:
    pdirs = project_dirs(state)
    out = {}
    for p in state.projects():
        if only and p["source_uuid"] not in only:
            continue
        if state.query("SELECT 1 FROM items WHERE project=? AND kind='task' LIMIT 1", (p["source_uuid"],)):
            out[p["name"]] = export_project(state, root, p["source_uuid"], pdirs[p["source_uuid"]])
    return out
