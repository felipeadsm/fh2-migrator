"""FlightHub 2 falso, em HTTP real (127.0.0.1): Cloud + CDN + On-Premises + S3 (PutObject).

Não é mock de função: a CLI fala com ele por sockets de verdade, exatamente como falaria com a DJI/OP.
Registra toda requisição para os testes provarem o que foi (ou NÃO foi) escrito em cada lado.
"""
from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse, unquote

CLOUD_TOKEN = "cloud-token-AAAA1111BBBB2222"
OP_TOKEN = "onprem-token-CCCC3333DDDD4444"
PROJECT = "proj-0001"
OP_ORG = "org-op-0001"
BUCKET = "test-bucket"
PREFIX = "org-op-0001/proj-dest/upl-1"


def geo(kind: str, coords, clamp: bool) -> dict:
    return {"type": kind, "geometry": {"type": kind, "coordinates": coords}, "properties": {"clampToGround": clamp}}


def blob(i: int) -> bytes:
    """Conteúdo determinístico por arquivo (tamanhos variados, um acima de 1 MiB)."""
    n = 1_300_000 if i == 20 else 1500 + (i * 37) % 4000
    return (f"fh2-file-{i}-".encode() * (n // 8 + 1))[:n]


def wl_blob(ident: str) -> bytes:
    return b"PK\x03\x04kmz-" + ident.encode() * 50


def model_blob(ident) -> bytes:
    head = b"II*\x00" if str(ident) == "902" else b""        # o modelo 2D da Cloud é TIFF (o nome local sai '.zip')
    return head + f"model-{ident}-".encode() * 800


class FakeFH2:
    def __init__(self) -> None:
        self.log: list[tuple[str, str, str]] = []          # (lado, método, path)
        self.lock = threading.Lock()
        self.s3: dict[str, bytes] = {}
        self.stale_urls = True                              # URLs da listagem já nascem vencidas (403) até renovar
        self.cdn_blocked: set[str] = set()                  # ids que o CDN recusa (falha persistente)
        self.op_fail_callbacks = False
        self.op_groups: list[dict] = []                     # camadas de mapa criadas no OP
        self.op_system_layers: list[dict] = []              # camadas que o OP já traz (padrão, share, dji_app)
        self.map_system_layer = False                       # a Cloud devolve também camadas de sistema
        self.op_moves: list[dict] = []
        self.op_readback: list[dict] | None = None          # o que o GET de camadas do OP devolve (None = só as de sistema)
        self.op_elements: list[dict] = []                # elementos de mapa criados no OP
        self.op_fail_elements_after: int | None = None      # a partir do N-ésimo elemento, o OP devolve 500
        self.wayline_polls: dict[str, int] = {}
        self.op_folders: list[dict] = []
        self.cripple_folder: int | None = None
        self.op_model_folders: list[dict] = []
        self.op_models: list[dict] = []
        self.op_files: list[dict] = []
        self.op_waylines: list[dict] = []
        self.op_projects: list[dict] = []
        self._next_folder = 500
        # --- dataset da Cloud ---
        self.folders = {1: ("RAIZ", 0), 2: ("Sub", 1), 3: ("Sub", 1)}   # irmãos homônimos de propósito
        self.files: dict[int, dict] = {}
        for i in range(10, 40):
            self.files[i] = {"id": i, "name": f"foto{i % 7}", "parent": [1, 2, 3][i % 3]}   # nomes repetidos
        self.waylines = {"w-a": ("Rota A", "waypoint"), "w-b": ("Mapeamento B", "mapping_2d"), "w-c": ("Mapeamento_C", "mapping_3d")}
        # hierarquia de rotas na Cloud: pasta padrão > SETOR > Torres; w-c fica fora de qualquer pasta
        self.wl_folders = {"fd": ("Default Folder", ""), "fc": ("SETOR", "fd"), "fp": ("Torres", "fc")}
        self.wl_parent = {"w-a": "fp", "w-b": "fc", "w-c": ""}
        self.op_wl_folders: list[dict] = [{"id": "odef", "name": "Default Folder", "parent_id": ""}]
        self.wayline_bad: dict[str, bool] = {}
        self.models = {901: ("Modelo 1", "model_3d", len(model_blob(901))), 902: ("Modelo 2", "model_2d", len(model_blob(902)))}
        self.offline_only_model = (903, "Modelo so no offline", "model_3d", len(model_blob(903)))

    # ---- util ----
    def mutations(self, side: str) -> list[tuple[str, str, str]]:
        return [e for e in self.log if e[0] == side and e[1] in ("POST", "PUT", "DELETE", "PATCH")]

    def add_cloud_file(self, i: int) -> None:
        self.files[i] = {"id": i, "name": f"novo{i}", "parent": 1}


def _env(data, code=0, message="ok") -> tuple[int, bytes, dict]:
    return 200, json.dumps({"code": code, "message": message, "data": data}).encode(), {"Content-Type": "application/json"}


class Server:
    def __init__(self, fake: FakeFH2):
        self.fake = fake
        handler = self._make_handler()
        class Quiet(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):  # clientes que fecham a conexão cedo não são erro do teste
                pass

        self.httpd = Quiet(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> "Server":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    # ---------------------------------------------------------------------------
    def _make_handler(self):
        srv = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):  # silencia
                pass

            def _body(self) -> bytes:
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n else b""

            def _send(self, status: int, body: bytes, headers: dict | None = None):
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _handle(self):
                u = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                body = self._body()
                try:
                    status, out, hdr = srv.route(self.command, u.path, q, body, self.headers)
                except Exception as exc:  # erro do fake = falha visível no teste
                    status, out, hdr = 500, f"fake error: {exc!r}".encode(), {}
                self._send(status, out, hdr)

            do_GET = do_POST = do_PUT = do_DELETE = _handle

        return H

    # ---------------------------------------------------------------------------
    def route(self, method, path, q, body, headers):
        f = self.fake
        # S3 (PutObject, path-style): /<bucket>/<key>
        if path.startswith(f"/{BUCKET}/"):
            with f.lock:
                f.log.append(("s3", method, path))
                if method == "PUT":
                    f.s3[unquote(path[len(BUCKET) + 2:])] = body
            return 200, b"", {"ETag": '"x"'}
        # CDN: /cdn/<id>?sig=ok  |  /cdn/wl/<id>  |  /cdn/model/<id>  | /cdn/misc/<name>
        if path.startswith("/cdn/"):
            return self._cdn(method, path, q, headers)
        if path.startswith("/openapi/v2.0/manage/") or "/storage/" in path or (
                path.startswith("/openapi/v2.0/") and any(s in path for s in ("/media/api/", "/wayline/api/", "/model/api/", "/map/api/"))):
            return self._op(method, path, q, body, headers)
        return self._cloud(method, path, q, body, headers)

    # ---- CDN ----
    def _cdn(self, method, path, q, headers):
        f = self.fake
        with f.lock:
            f.log.append(("cdn", method, path))
        if "x-user-token" in headers or "authorization" in {k.lower() for k in headers.keys()}:
            return 400, b"credencial FH2 enviada ao CDN!", {}  # nunca deve acontecer
        m = re.match(r"/cdn/(?:(wl|model|misc)/)?([^/]+)$", path)
        kind, ident = m.group(1), m.group(2)
        if kind is None:
            if ident in f.cdn_blocked or q.get("sig") != "fresh":
                return 403, b"AccessDenied", {}
            data = blob(int(ident))
        elif kind == "wl":
            data = wl_blob(ident)
        elif kind == "model":
            data = model_blob(ident)
        else:
            data = f"misc-{ident}".encode() * 10
        rng = headers.get("Range")
        if rng:
            start = int(rng.split("=")[1].split("-")[0])
            return 206, data[start:], {}
        return 200, data, {}

    # ---- Cloud ----
    def _auth_cloud(self, headers):
        return headers.get("x-user-token") == CLOUD_TOKEN

    def _cloud(self, method, path, q, body, headers):
        f = self.fake
        with f.lock:
            f.log.append(("cloud", method, path))
        if not self._auth_cloud(headers):
            return 401, b'{"code":210001,"message":"Session Invalid"}', {"Content-Type": "application/json"}
        if path == "/openapi/v2.0/project":
            return _env({"list": [{"uuid": PROJECT, "name": "Area Teste", "introduction": "projeto e2e"}]})
        if path == "/openapi/v2.0/project/device":
            return _env({"list": [{"gateway": {"sn": "DOCK1", "callsign": "D1"}, "drone": {"sn": "DR1"}}]})
        if path == "/openapi/v2.0/auto-record-configs":
            return _env({"auto_cleaning_time": 45})
        m = re.match(r"/media/api/v1/workspaces/[^/]+/files(?:/(\d+)(/url)?)?$", path)
        if m:
            if m.group(1):
                i = int(m.group(1))
                if not m.group(2):
                    return _env({"id": i})
                return _env({"url": f"{self.base}/cdn/{i}?sig=fresh"})
            return self._media_list(q)
        if re.match(r"/media/api/v1/workspaces/[^/]+/trash-config$", path):
            return _env({"project_uuid": "p", "expire_days": 30})
        if re.match(r"/media/api/v1/workspaces/[^/]+/trash-files$", path):
            return self._trash_list(q)
        if re.match(r"/model/api/v1/workspaces/[^/]+/files$", path):
            return self._model_library(q)
        if re.match(r"/wayline/api/v1/workspaces/[^/]+/web-waylines$", path):
            page = int(q.get("page", 1))
            if q.get("file_type") == "1":
                rows = [{"id": i, "name": n, "parent_id": p, "file_type": 1, "sub_file_type": 4 if i == "fd" else 0}
                        for i, (n, p) in f.wl_folders.items()]
            else:
                rows = [{"id": k, "name": n, "parent_id": f.wl_parent[k], "file_type": 5} for k, (n, _) in f.waylines.items()]
            return _env({"list": rows[(page - 1) * 10: page * 10], "pagination": {"page": page, "page_size": 0, "total": len(rows)}})
        if path == "/openapi/v2.0/wayline":
            return _env({"list": [{"id": k, "name": n, "template_types": [t], "size": len(wl_blob(k)), "update_time": 1} for k, (n, t) in f.waylines.items()]})
        m = re.match(r"/openapi/v2\.0/wayline/([^/]+)$", path)
        if m:
            return _env({"download_url": f"{self.base}/cdn/wl/{m.group(1)}?sig=1"})
        if path == "/openapi/v2.0/model":
            return _env({"list": [{"id": i, "name": n, "file_type": t, "size": s} for i, (n, t, s) in f.models.items()]})
        m = re.match(r"/openapi/v2\.0/model/download-url/(\d+)$", path)
        if m:
            return _env({"url": f"{self.base}/cdn/model/{m.group(1)}?sig=1"})
        m = re.match(r"/openapi/v2\.0/model/(\d+)$", path)
        if m:
            i, n, t, s = f.offline_only_model
            return _env({"id": i, "name": n, "file_type": t, "size": s})
        if path.endswith("/offline-maps"):
            return _env({"disable": False, "offline_map": {"models": [{"id": 901, "name": "m1"}, {"id": f.offline_only_model[0], "name": "off"}]}})
        if path.endswith("/offline-maps/url"):
            return _env({"file": {"name": "offline.zip", "url": f"{self.base}/cdn/misc/offline.zip?sig=1"}})
        if path == "/openapi/v2.0/flight-areas":
            return _env({"list": [{"name": "A1", "type": "dfence", "content": {"type": "Polygon"}}]})
        if path == "/openapi/v2.0/flight-areas/url":
            return _env({"name": "geofence.json", "url": f"{self.base}/cdn/misc/geofence.json?sig=1", "size": 0})
        if path.endswith("/element-groups"):
            groups = [{"id": "g1", "name": "Torres", "pid": None, "elements": [{"id": "e1", "name": "P1", "resource": {"type": 0, "content": geo("Point", [-10.1, -20.0, 64.0], True)}}, {"id": "e2", "name": "L1", "resource": {"type": 1, "content": geo("LineString", [[-10.1, -20.0], [-10.2, -20.1]], True)}}, {"id": "e3", "name": "P2", "resource": {"type": 0, "content": geo("Point", [-10.3, -20.2, 112.5], False)}}, {"id": "e4", "name": "Poly", "resource": {"type": 2, "content": geo("Polygon", [[[-10.1, -20.0, 10.0], [-10.2, -20.0, 10.0], [-10.2, -20.1, 10.0], [-10.1, -20.0, 10.0]]], True)}}, {"id": "e5", "name": "Estranho", "resource": {"type": 5}}]}]
            if f.map_system_layer:
                groups += [{"id": "gs", "name": "dji_app", "type": 7, "pid": None, "elements": [{"id": "e9", "name": "S1", "resource": {"type": 0}}]},
                           {"id": "gt", "name": "terceiros", "type": 3, "pid": None, "elements": []}]
            return _env(groups)
        if path == "/openapi/v2.0/flight-task/list":
            if q.get("sn") != "DOCK1":
                return _env({"list": []})
            return _env({"list": [{"uuid": f"task-{k}", "name": f"T{k}", "begin_at": int(q["begin_at"]) + k, "status": "success"} for k in range(3)]})
        m = re.match(r"/openapi/v2\.0/flight-task/([^/]+)/track$", path)
        if m:
            if m.group(1).endswith("2"):
                return 404, json.dumps({"code": 219017, "message": "task track not found"}).encode(), {"Content-Type": "application/json"}  # como a Cloud real
            return _env({"track": {"track_id": m.group(1), "drone_sn": "D1", "flight_distance": 25, "flight_duration": 4,
                                "points": [{"timestamp": 1788445316000 + i * 1000, "latitude": -20.1 + i / 1000, "longitude": -10.2, "height": 10.5 + i}
                                           for i in range(3)]}})
        return 404, b"not found", {}

    def _trash_list(self, q):
        """Lixeira: pasta 7001 (apagada em 23/10, com 2 arquivos) e o arquivo solto 7002."""
        ts = "2026-10-23T10:00:00Z"
        everything = [
            {"id": 7001, "file_type": 1, "name": "Pasta apagada", "size": 0, "deleted_at": ts, "p_infos": {"pid": 0}},
            {"id": 7002, "file_type": 2, "name": "solto.jpg", "size": 5, "suffix": ".jpg", "deleted_at": ts, "p_infos": {"pid": 0}},
            {"id": 7003, "file_type": 2, "name": "a.jpg", "size": 7, "suffix": ".jpg", "deleted_at": ts, "p_infos": {"pid": 7001}},
            {"id": 7004, "file_type": 2, "name": "b.jpg", "size": 11, "suffix": ".jpg", "deleted_at": ts, "p_infos": {"pid": 7001}},
        ]
        want = int(q.get("parent_id", 0))
        rows = [r for r in everything if r["p_infos"]["pid"] == want]
        page, size = int(q.get("page", 1)), min(int(q.get("size", 100)), 1)
        return _env({"list": rows[(page - 1) * size: page * size], "pagination": {"page": page, "page_size": size, "total": len(rows)}})

    def _model_library(self, q):
        """Biblioteca de modelos: 901 na raiz, pasta 5001 com o modelo 904 (que a lista pública não conhece)."""
        lib = [
            {"id": 5001, "file_type": 1, "name": "Pasta Modelos", "size": 0, "p_infos": {"pid": 0}},
            {"id": 901, "file_type": 9, "name": "Modelo 1", "size": len(model_blob(901)), "p_infos": {"pid": 0}},
            {"id": 904, "file_type": 8, "name": "Modelo so na biblioteca", "size": len(model_blob(904)), "p_infos": {"pid": 5001}},
        ]
        want = int(q.get("parent_id", 0))
        rows = [r for r in lib if r["p_infos"]["pid"] == want]
        page, size = int(q.get("page", 1)), min(int(q.get("page_size", 100)), 2)
        return _env({"list": rows[(page - 1) * size: page * size], "pagination": {"page": page, "page_size": size, "total": len(rows)}})

    def _media_list(self, q):
        f = self.fake
        rows = [{"id": i, "uuid": f"fu{i}", "file_type": 1, "name": n, "suffix": "", "size": 0, "p_infos": {"pid": p}} for i, (n, p) in f.folders.items()]
        sig = "stale" if f.stale_urls else "fresh"
        for i, d in sorted(f.files.items()):
            rows.append({"id": i, "uuid": f"fu{i}", "file_type": 2, "name": d["name"], "suffix": ".jpg", "size": len(blob(i)) if i in range(10, 40) else 100,
                         "p_infos": {"pid": d["parent"]}, "original_url": f"{self.base}/cdn/{i}?sig={sig}", "shoot_position": {"lat": 1.0}})
        declared = None
        if "parent_id" in q:  # listagem de uma pasta: só os filhos diretos (0 = raiz)
            want = int(q["parent_id"])
            rows = [r for r in rows if int(r["p_infos"]["pid"] or 0) == want]
            if want == f.cripple_folder and len(rows) > 2:  # imita pastas que o servidor real devolve por inteiro nunca
                declared = len(rows)
                rows = rows[:-2]
        page, size = int(q.get("page", 1)), int(q.get("page_size", 100))
        asked = size
        size = min(size, 7)  # páginas pequenas forçam paginação real (o cliente pede 100)
        start = (page - 1) * size
        if asked == 100 and page >= 2:
            start -= 1  # imita o servidor real: com page_size=100 a página repete um item e deixa outro de fora
        return _env({"list": rows[max(start, 0): max(start, 0) + size], "pagination": {"page": page, "page_size": size, "total": declared or len(rows)}})

    # ---- On-Premises ----
    def _auth_op(self, headers):
        return headers.get("x-user-token") == OP_TOKEN or headers.get("Authorization") == f"Bearer {OP_TOKEN}"

    def _op(self, method, path, q, body, headers):
        f = self.fake
        with f.lock:
            f.log.append(("op", method, path))
        if not self._auth_op(headers):
            return 401, b'{"code":210001,"message":"Session Invalid"}', {"Content-Type": "application/json"}
        data = json.loads(body) if body else {}
        if path == f"/openapi/v2.0/manage/api/v1/organizations/{OP_ORG}/projects":
            if method == "GET":
                return _env({"list": f.op_projects})
            f.op_projects.append({"uuid": "proj-dest", "name": data["name"]})
            return _env({"uuid": "proj-dest", "name": data["name"]})
        if path.endswith("/sts"):
            return _env({"provider": "minio", "region": "us-east-1", "bucket": BUCKET, "endpoint": self.base,
                         "object_key_prefix": PREFIX, "credentials": {"access_key_id": "AK", "access_key_secret": "SK",
                                                                      "security_token": "TK", "expire": 900}})
        mws = re.search(r"/workspaces/([^/]+)/", path)
        ws = mws.group(1) if mws else ""
        if method == "GET" and path.endswith("/element-groups"):
            return _env(f.op_readback if f.op_readback is not None else f.op_system_layers)
        if method == "POST" and path.endswith("/element-groups"):
            f.op_groups.append(data)
            return _env({"id": f"og{len(f.op_groups)}"})
        if method == "POST" and path.endswith("/element-groups/move"):
            f.op_moves.append(data)
            return _env({})
        if method == "POST" and path.endswith("/elements"):
            if f.op_fail_elements_after is not None and len(f.op_elements) >= f.op_fail_elements_after:
                return 500, b"boom", {}
            f.op_elements.append(data)
            return _env({"id": f"oe{len(f.op_elements)}"})
        if re.search(r"/media/api/v1/workspaces/[^/]+/files$", path):
            if method == "GET":
                if "parent_id" not in q:
                    return _env({"list": [], "pagination": {"total": len(f.op_folders) + len(f.op_files)}})
                want = int(q["parent_id"])
                rows = [{"id": x["id"], "file_type": 1, "name": x["name"], "size": 0, "p_infos": {"pid": x["parent_id"]}}
                        for x in f.op_folders if x["parent_id"] == want]
                rows += [{"id": x["id"], "file_type": 2, "name": x["name"], "size": len(f.s3.get(x["object_key"], b"")),
                          "p_infos": {"pid": x["parent_id"]}} for x in f.op_files if x["parent_id"] == want]
                page, size = int(q.get("page", 1)), min(int(q.get("page_size", 100)), 7)
                return _env({"list": rows[(page - 1) * size: page * size],
                             "pagination": {"page": page, "page_size": size, "total": len(rows)}})
            f._next_folder += 1
            f.op_folders.append({"id": f._next_folder, "ws": ws, "name": data["name"], "parent_id": data.get("parent_id", 0)})
            return _env({"id": f._next_folder})
        if re.search(r"/model/api/v1/workspaces/[^/]+/files$", path) and method == "GET":
            want = int(q.get("parent_id", 0))
            rows = [{"id": x["id"], "file_type": 1, "name": x["name"]} for x in f.op_model_folders if x["parent_id"] == want]
            return _env({"list": rows, "pagination": {"total": len(rows)}})
        if re.search(r"/model/api/v1/workspaces/[^/]+/files$", path) and method == "POST":
            f._next_folder += 1
            f.op_model_folders.append({"id": f._next_folder, "name": data["name"], "parent_id": data.get("parent_id", 0)})
            return _env({"id": f._next_folder})
        if path.endswith("/upload-callback") and "/model/" in path:
            if data["object_key"] not in f.s3:
                return _env(None, code=217009, message="invalid object_key")
            f.op_models.append(data)
            return _env({"id": 9000 + len(f.op_models)})
        if path.endswith("/upload-callback") and "/media/" in path:
            if f.op_fail_callbacks:
                return 500, b"boom", {}
            if data["object_key"] not in f.s3 or not data["object_key"].startswith(PREFIX + "/"):
                return _env(None, code=217009, message="invalid object_key")
            # como o OP real: parent_id é ignorado; `path` posiciona o arquivo e reaproveita pastas pelo NOME
            pid = 0
            for part in [x for x in (data.get("path") or "").split("/") if x]:
                hit = next((x for x in f.op_folders if x["parent_id"] == pid and x["name"] == part), None)
                if hit is None:
                    f._next_folder += 1
                    hit = {"id": f._next_folder, "ws": ws, "name": part, "parent_id": pid}
                    f.op_folders.append(hit)
                pid = hit["id"]
            f._next_folder += 1
            f.op_files.append({"id": f._next_folder, "ws": ws, **{k: v for k, v in data.items() if k != "parent_id"}, "parent_id": pid})
            return _env({"id": f._next_folder, "uuid": f"u{f._next_folder}", "parent_id": pid})
        if path.endswith("/import-callback"):
            if data["object_key"] not in f.s3:
                return _env(None, code=217009, message="invalid object_key")
            wid = f"wl-{len(f.op_waylines) + 1}"
            # como o OP real: nome com '_' ou já existente na biblioteca (mesmo em outra pasta) falha com 214003
            bad = "_" in data["name"] or any(w["name"] == data["name"] for w in f.op_waylines)
            f.wayline_bad[data["request_id"]] = bad
            if not bad:
                f.op_waylines.append({"uuid": wid, **data})
            return _env({"uuid": wid, "request_id": data["request_id"], "key": data["object_key"], "name": data["name"]})
        if path.endswith("/wayline-import-state"):
            n = f.wayline_polls[q["request_id"]] = f.wayline_polls.get(q["request_id"], 0) + 1
            if n < 2:
                return _env({"request_id": q["request_id"], "state": 1, "code": 0})  # 1º poll "em andamento"
            if f.wayline_bad.get(q["request_id"]):
                return _env({"request_id": q["request_id"], "state": 3, "code": 214003})
            return _env({"request_id": q["request_id"], "state": 2, "code": 0})
        if path.endswith("/web-waylines"):
            if q.get("file_type") == "1":
                return _env({"list": [{"id": x["id"], "name": x["name"], "parent_id": x["parent_id"], "file_type": 1,
                                       "sub_file_type": 4 if x["id"] == "odef" else 0} for x in f.op_wl_folders],
                             "pagination": {"total": len(f.op_wl_folders)}})
            return _env({"list": [], "pagination": {"total": len(f.op_waylines)}})
        if re.search(r"/wayline/api/v1/workspaces/[^/]+/waylines$", path) and method == "POST":
            f._next_folder += 1
            fid = f"owf-{f._next_folder}"
            f.op_wl_folders.append({"id": fid, "name": data["name"], "parent_id": data["parent_id"]})
            return _env({"id": fid})
        return _env({})
