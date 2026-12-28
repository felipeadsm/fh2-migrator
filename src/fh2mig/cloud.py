"""Leitura do FlightHub 2 Cloud (Public). Caminhos validados ao vivo em 2026-11-12.

Atenção: media e map vivem na RAIZ do host (/media/api/v1, /map/api/v1), fora de /openapi/v2.0.
"""
from __future__ import annotations

from typing import Any

from .http import FH2Http
from .listing import children

V2 = "/openapi/v2.0"


def _list(data: Any) -> list[dict]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        v = data.get("list")
        if isinstance(v, list):
            return [x for x in v if isinstance(x, dict)]
    return []


class CloudSource:
    def __init__(self, http: FH2Http):
        self.http = http

    # --- organização / projeto --------------------------------------------
    async def projects(self) -> list[dict]:
        return _list(await self.http.get(f"{V2}/project"))

    async def devices(self, project: str) -> list[dict]:
        return _list(await self.http.get(f"{V2}/project/device", project=project))

    async def auto_record(self, project: str) -> dict | None:
        return await self.http.get(f"{V2}/auto-record-configs", project=project)

    # --- mídia --------------------------------------------------------------
    def _media(self, project: str, tail: str = "files") -> str:
        return f"/media/api/v1/workspaces/{project}/{tail}"

    async def media_page(self, project: str, page: int, size: int = 100) -> tuple[list[dict], int]:
        d = await self.http.get(self._media(project), project=project, params={"page": page, "page_size": size})
        d = d or {}
        total = int((d.get("pagination") or {}).get("total") or 0)
        return _list(d), total

    async def _children(self, url: str, project: str, parent_id: str | int,
                        sizes: tuple[int, ...] = (100, 37, 71, 53, 29, 13),
                        size_key: str = "page_size") -> tuple[list[dict], int, bool]:
        return await children(self.http, url, project, parent_id, sizes, size_key)

    async def media_children(self, project: str, parent_id: str | int = 0) -> tuple[list[dict], int, bool]:
        return await self._children(self._media(project), project, parent_id)

    async def model_children(self, project: str, parent_id: str | int = 0) -> tuple[list[dict], int, bool]:
        """Biblioteca de modelos completa (rota da aplicação web). A lista pública /model corta em 10 itens."""
        return await self._children(f"/model/api/v1/workspaces/{project}/files", project, parent_id)

    async def trash_children(self, project: str, parent_id: str | int = 0) -> tuple[list[dict], int, bool]:
        """Lixeira de mídia (soft delete). Rota do contrato do OP; na Cloud responde igual (validado ao vivo)."""
        return await self._children(f"/media/api/v1/workspaces/{project}/trash-files", project, parent_id, size_key="size")

    async def trash_config(self, project: str) -> dict:
        return await self.http.get(f"/media/api/v1/workspaces/{project}/trash-config", project=project) or {}

    async def media_url(self, project: str, file_id: str | int) -> str:
        d = await self.http.get(self._media(project, f"files/{file_id}/url"), project=project)
        url = (d or {}).get("url")
        if not url:
            raise ValueError(f"sem url para o arquivo {file_id}")
        return url

    # --- rotas ----------------------------------------------------------------
    async def waylines(self, project: str) -> list[dict]:
        """TODAS as rotas (waypoint, mapping_2d/3d, strip, solid) — sem filtro por template."""
        return _list(await self.http.get(f"{V2}/wayline", project=project))

    async def wayline_tree(self, project: str) -> tuple[dict[str, dict], dict[str, str]]:
        """Pastas e vínculo rota -> pasta (rota da aplicação web; a lista pública é plana e não traz a hierarquia).
        Devolve ({id_pasta: {name, parent_id, default}}, {id_rota: id_pasta}). A rota pagina de 10 em 10."""
        url = f"/wayline/api/v1/workspaces/{project}/web-waylines"

        async def walk(extra: dict) -> list[dict]:
            seen: dict[str, dict] = {}
            page = 1
            while True:
                d = await self.http.get(url, project=project, params={**extra, "page": page}) or {}
                rows = _list(d)
                new = [r for r in rows if str(r.get("id")) not in seen]
                seen.update({str(r["id"]): r for r in new})
                if not new or len(seen) >= int((d.get("pagination") or {}).get("total") or 0):
                    return list(seen.values())
                page += 1

        folders = {str(r["id"]): {"name": r.get("name") or str(r["id"]), "parent_id": str(r.get("parent_id") or ""),
                                  "default": r.get("sub_file_type") == 4} for r in await walk({"file_type": 1})}
        files = {str(r["id"]): str(r.get("parent_id") or "") for r in await walk({}) if r.get("file_type") != 1}
        return folders, files

    async def wayline_detail(self, project: str, wayline_id: str) -> dict:
        return await self.http.get(f"{V2}/wayline/{wayline_id}", project=project) or {}

    # --- modelos / mapa offline ------------------------------------------------
    async def models(self, project: str) -> list[dict]:
        """A API devolve no máximo 10 itens e não pagina (medido) — por isso também lemos o mapa offline."""
        return _list(await self.http.get(f"{V2}/model", project=project))

    async def model_detail(self, project: str, model_id: str | int) -> dict:
        return await self.http.get(f"{V2}/model/{model_id}", project=project) or {}

    async def model_download_url(self, project: str, model_id: str | int) -> str | None:
        d = await self.http.get(f"{V2}/model/download-url/{model_id}", project=project)
        return (d or {}).get("url")

    async def offline_map(self, project: str) -> dict:
        return await self.http.get(f"{V2}/workspaces/{project}/offline-maps", project=project) or {}

    async def offline_map_file(self, project: str) -> dict:
        d = await self.http.get(f"{V2}/workspaces/{project}/offline-maps/url", project=project) or {}
        return d.get("file") or {}

    # --- mapa: anotações e áreas de voo ---------------------------------------
    async def element_groups(self, project: str) -> list[dict]:
        d = await self.http.get(f"/map/api/v1/workspaces/{project}/element-groups", project=project)
        return _list(d)

    async def flight_areas(self, project: str) -> list[dict]:
        return _list(await self.http.get(f"{V2}/flight-areas", project=project))

    async def flight_areas_file(self, project: str) -> dict:
        return await self.http.get(f"{V2}/flight-areas/url", project=project) or {}

    # --- histórico ---------------------------------------------------------------
    async def tasks(self, project: str, sn: str, begin: int, end: int) -> list[dict]:
        d = await self.http.get(f"{V2}/flight-task/list", project=project,
                                params={"sn": sn, "begin_at": begin, "end_at": end})
        return _list(d)

    async def track(self, project: str, task_uuid: str) -> dict | None:
        from .errors import ApiError

        try:
            d = await self.http.get(f"{V2}/flight-task/{task_uuid}/track", project=project)
        except ApiError as exc:
            codes = ("219017", "219039", "219035")
            # a Cloud real responde HTTP 404 com o código só no corpo ("task track not found"): tarefa sem trilha
            if str(exc.code) in codes or (exc.status == 404 and any(c in str(exc) for c in codes)):
                return None  # sem trilha (ainda não gerada/expirou)
            raise
        return (d or {}).get("track")
