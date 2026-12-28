"""Escrita no FlightHub 2 On-Premises. Contrato da OpenAPI V2.0, ajustado ao que foi medido em instalações reais
(V2.0.0 e V2.1.0). Outras versões podem diferir: rode primeiro contra um projeto de teste."""
from __future__ import annotations

from typing import Any

from .http import FH2Http
from .listing import children

O = "/openapi/v2.0"


def _list(d: Any) -> list[dict]:
    if isinstance(d, list):
        return [x for x in d if isinstance(x, dict)]
    if isinstance(d, dict) and isinstance(d.get("list"), list):
        return [x for x in d["list"] if isinstance(x, dict)]
    return []


class OnPrem:
    def __init__(self, http: FH2Http):
        self.http = http

    # --- projeto -----------------------------------------------------------
    async def list_projects(self, org: str) -> list[dict]:
        out, page = [], 1
        while True:
            d = await self.http.get(f"{O}/manage/api/v1/organizations/{org}/projects",
                                    params={"page": page, "page_size": 100})
            rows = _list(d)
            out += rows
            if len(rows) < 100:
                return out
            page += 1

    async def create_project(self, org: str, payload: dict) -> dict:
        return await self.http.post(f"{O}/manage/api/v1/organizations/{org}/projects", json=payload) or {}

    # --- storage -----------------------------------------------------------
    async def sts(self, ws: str) -> dict:
        return await self.http.post(f"{O}/storage/api/v1/workspaces/{ws}/sts", project=ws, json={}) or {}

    # --- mídia ---------------------------------------------------------------
    async def media_folder(self, ws: str, name: str, parent_id: int = 0) -> int:
        d = await self.http.post(f"{O}/media/api/v1/workspaces/{ws}/files", project=ws,
                                 json={"name": name, "parent_id": parent_id, "file_type": 1, "automatic_rename": True})
        return int((d or {}).get("id"))

    async def media_callback(self, ws: str, body: dict) -> dict:
        return await self.http.post(f"{O}/media/api/v1/workspaces/{ws}/upload-callback", project=ws, json=body) or {}

    async def media_total(self, ws: str) -> int:
        d = await self.http.get(f"{O}/media/api/v1/workspaces/{ws}/files", project=ws, params={"page": 1, "page_size": 1})
        return int(((d or {}).get("pagination") or {}).get("total") or 0)

    async def media_children(self, ws: str, parent_id: str | int = 0) -> tuple[list[dict], int, bool]:
        return await children(self.http, f"{O}/media/api/v1/workspaces/{ws}/files", ws, parent_id)

    # --- rotas -----------------------------------------------------------------
    async def wayline_folder(self, ws: str, name: str, parent_id: str) -> str:
        d = await self.http.post(f"{O}/wayline/api/v1/workspaces/{ws}/waylines", project=ws,
                                 json={"name": name, "parent_id": parent_id, "file_type": 1})
        return str((d or {}).get("id") or "")

    async def wayline_default_folder(self, ws: str) -> str:
        d = await self.http.get(f"{O}/wayline/api/v1/workspaces/{ws}/web-waylines", project=ws, params={"file_type": 1})
        rows = _list(d)
        pick = next((r for r in rows if r.get("sub_file_type") == 4), None) or next((r for r in rows if not r.get("parent_id")), None)
        return str((pick or {}).get("id") or "")

    async def wayline_import(self, ws: str, body: dict) -> dict:
        return await self.http.post(f"{O}/wayline/api/v1/workspaces/{ws}/import-callback", project=ws, json=body) or {}

    async def wayline_state(self, ws: str, request_id: str) -> dict:
        return await self.http.get(f"{O}/wayline/api/v1/workspaces/{ws}/wayline-import-state", project=ws,
                                   params={"request_id": request_id}) or {}

    async def wayline_total(self, ws: str) -> int:
        d = await self.http.get(f"{O}/wayline/api/v1/workspaces/{ws}/web-waylines", project=ws,
                                params={"page": 1, "page_size": 1})
        return int(((d or {}).get("pagination") or {}).get("total") or len(_list(d)))

    # --- modelos -----------------------------------------------------------------
    async def model_folder(self, ws: str, name: str, parent_id: int = 0) -> int:
        d = await self.http.post(f"{O}/model/api/v1/workspaces/{ws}/files", project=ws,
                                 json={"name": name, "parent_id": parent_id, "file_type": 1})
        return int((d or {}).get("id"))

    async def model_children(self, ws: str, parent_id: str | int = 0) -> tuple[list[dict], int, bool]:
        return await children(self.http, f"{O}/model/api/v1/workspaces/{ws}/files", ws, parent_id)

    async def model_callback(self, ws: str, body: dict) -> dict:
        return await self.http.post(f"{O}/model/api/v1/workspaces/{ws}/upload-callback", project=ws, json=body) or {}

    # --- mapa ------------------------------------------------------------------
    async def map_groups(self, ws: str) -> list[dict]:
        return _list(await self.http.get(f"{O}/map/api/v1/workspaces/{ws}/element-groups", project=ws))

    async def map_group(self, ws: str, name: str, pid: str | None = None) -> str:
        body: dict = {"name": name}
        if pid:
            body["pid"] = pid
        d = await self.http.post(f"{O}/map/api/v1/workspaces/{ws}/element-groups", project=ws, json=body)
        return str((d or {}).get("id"))

    async def map_element(self, ws: str, group_id: str, body: dict) -> str:
        d = await self.http.post(f"{O}/map/api/v1/workspaces/{ws}/element-groups/{group_id}/elements",
                                 project=ws, json=body)
        return str((d or {}).get("id"))

    async def map_move(self, ws: str, target_layer: str, element_ids: list[str]) -> None:
        """Move elementos para outra camada."""
        await self.http.post(f"{O}/map/api/v1/workspaces/{ws}/element-groups/move", project=ws,
                             json={"target_layer_id": target_layer, "element_ids": element_ids})

    async def flight_area(self, ws: str, body: dict) -> str:
        d = await self.http.post(f"{O}/map/api/v1/workspaces/{ws}/flight-areas", project=ws, json=body)
        return str((d or {}).get("id"))
