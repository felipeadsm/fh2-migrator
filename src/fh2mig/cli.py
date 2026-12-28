from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from . import __version__
from . import convert3d
from .cloud import CloudSource
from .config import Settings
from .errors import ConfigError, FH2Error
from .estimate import Rates, estimate, probe
from .http import FH2Http
from .human import human_bytes, human_duration
from .meter import Meter
from .names import norm
from .onprem import OnPrem
from .paths import resolve_path
from .phases import analyze as an
from .phases.download import Downloader, export_json
from .phases.upload import DEFAULT_UP_KINDS, EXPERIMENTAL_UP_KINDS, Uploader
from .phases import points as pts
from .phases import verify as vf
from .redact import mask, scrub
from . import exclude as excl
from . import flights
from . import report
from .state import FILE_KINDS, State
from .structure import is_structure

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Migração FlightHub 2 Cloud -> On-Premises.")
console = Console()
GROUP_KINDS = {"media": ("media_folder", "media_file"), "waylines": ("wayline",), "models": ("model",),
               "offline": ("offline_map",), "areas": ("flight_areas_file",), "tasks": ("track",)}


class _Scrub(logging.Filter):
    def __init__(self, secrets: tuple[str, ...]):
        super().__init__()
        self.secrets = secrets

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = scrub(record.getMessage(), self.secrets)
        record.args = ()
        return True


def _boot(env_file: Optional[list[str]], need_cloud: bool = False, need_onprem: bool = False) -> Settings:
    try:
        s = Settings.load(env_file)
    except ConfigError as exc:
        console.print(f"[red]ERRO:[/red] {exc}")
        raise typer.Exit(1)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    for h in logging.getLogger().handlers:
        h.addFilter(_Scrub(s.secrets))
    try:
        if need_cloud:
            s.require_cloud()
        if need_onprem:
            s.require_onprem()
    except ConfigError as exc:
        console.print(f"[red]ERRO:[/red] {exc}")
        raise typer.Exit(1)
    return s


def _cloud(s: Settings) -> tuple[FH2Http, CloudSource]:
    http = FH2Http(s.cloud_host, s.cloud_token, verify=s.cloud_verify_tls, name="Cloud",
                   retries=s.http_retries, backoff=s.http_backoff_s)
    return http, CloudSource(http)


def _onprem(s: Settings) -> tuple[FH2Http, OnPrem]:
    http = FH2Http(s.onprem_host, s.onprem_token, auth=s.onprem_auth_mode, verify=s.onprem_verify_tls, name="OP",
                   retries=s.http_retries, backoff=s.http_backoff_s)
    return http, OnPrem(http)


def _select(rows: list[dict], names: list[str]) -> list[dict]:
    if not names:
        return rows
    want = {norm(n) for n in names}
    out = [r for r in rows if norm(r["name"]) in want or r["uuid"] in names]
    if not out:
        raise typer.BadParameter(f"nenhum projeto casa com {names}; disponíveis: {[r['name'] for r in rows]}")
    return out


def _kinds(groups: Optional[str]) -> tuple[str, ...]:
    if not groups:
        return FILE_KINDS
    out: list[str] = []
    for g in (x.strip() for x in groups.split(",") if x.strip()):
        if g not in GROUP_KINDS:
            raise typer.BadParameter(f"grupo inválido {g!r}; use {sorted(GROUP_KINDS)}")
        out += GROUP_KINDS[g]
    return tuple(out)


async def _with_ticker(meter: Meter, coro, label: str):
    async def tick() -> None:
        while True:
            await asyncio.sleep(10)
            console.print(f"[dim]{label}[/dim] {meter.line()}")

    t = asyncio.create_task(tick())
    try:
        return await coro
    finally:
        t.cancel()


def _print_inventory(state: State) -> None:
    t = Table(title="Inventário")
    for c, j in (("Projeto", "left"), ("Tipo", "left"), ("Itens", "right"), ("Volume", "right"), ("Baixados", "right"),
                 ("Enviados", "right"), ("Excluídos", "right")):
        t.add_column(c, justify=j)
    for r in report.inventory_rows(state):
        t.add_row(r["project"], r["label"], f"{r['items']:,}", human_bytes(r["bytes"]), f"{r['dl_done']:,}", f"{r['up_done']:,}",
                  f"{r['excluded']:,}" if r["excluded"] else "")
    console.print(t)


def _exclusions(s: Settings, state: State, exclude: Optional[list[str]]) -> None:
    """Aplica as regras de exclusão (EXCLUDE + --exclude) ao estado e avisa o que ficou de fora."""
    rules = excl.parse([*s.exclude, *(exclude or [])])
    r = excl.apply(state, rules)
    if rules:
        console.print(f"[yellow]Exclusões ativas[/yellow] ({len(rules)} regra(s)): {r['files']:,} arquivos, {human_bytes(r['bytes'])} "
                      f"ficam fora da migração")
    elif r["released"]:
        console.print(f"[yellow]Sem regras de exclusão:[/yellow] {r['released']:,} itens antes excluídos voltaram para a fila")


def _print_estimate(e: dict) -> None:
    r = e["rates"]
    console.print(f"\n[bold]Estimativa de tempo[/bold]  (vazão download {human_bytes(r['download_bps'])}/s "
                  f"[{'medida' if r['download_measured'] else 'ASSUMIDA'}], upload {human_bytes(r['upload_bps'])}/s [{r['upload_source']}], "
                  f"latência de API {r['api_s']:.2f}s)")
    console.print(f"  Download: {e['download']['files']:,} arquivos, {human_bytes(e['download']['bytes'])} → [bold]{human_duration(e['download']['seconds'])}[/bold]")
    console.print(f"  Upload:   {e['upload']['files']:,} arquivos, {human_bytes(e['upload']['bytes'])} → [bold]{human_duration(e['upload']['seconds'])}[/bold]")
    console.print(f"  Duas fases (baixar tudo → enviar): [bold]{human_duration(e['two_phase_seconds'])}[/bold]")
    console.print(f"  Streaming (paralelo):               [bold]{human_duration(e['stream_seconds'])}[/bold]")
    if "disk" in e:
        d = e["disk"]
        ok = "[green]OK[/green]" if d["enough_two_phase"] else "[red]INSUFICIENTE[/red]"
        console.print(f"  Disco: {human_bytes(d['free_bytes'])} livres; duas fases precisam de ~{human_bytes(d['needed_two_phase_bytes'])} → {ok}")


EnvOpt = typer.Option(None, "--env-file", help="Arquivo .env; repetível (camadas: o último vence). Padrão: ./.env")
ProjOpt = typer.Option(None, "--project", "-p", help="Nome (ou uuid) do projeto; repetível. Padrão: todos.")
ExclOpt = typer.Option(None, "--exclude", "-x", help="Pasta da mídia a deixar fora (caminho do CSV, aceita * e ?); repetível. "
                       "Soma-se a EXCLUDE do .env.")


def _do(coro):
    try:
        return asyncio.run(coro)
    except FH2Error as exc:
        console.print(f"[red]ERRO:[/red] {scrub(exc)}")
        raise typer.Exit(1)


@app.command(name="version")
def version() -> None:
    console.print(__version__)


@app.command()
def analyze(env_file: Optional[list[str]] = EnvOpt, project: Optional[list[str]] = ProjOpt, exclude: Optional[list[str]] = ExclOpt,
            groups: str = typer.Option(",".join(an.ALL_GROUPS), help="Grupos: " + ",".join(an.ALL_GROUPS)),
            no_probe: bool = typer.Option(False, help="Não medir vazão (usa valor assumido)"),
            show_config: bool = typer.Option(False, help="Mostra a configuração mascarada")) -> None:
    """Fase 1: inventário completo da Cloud + vazão medida + estimativa de tempo. Somente leitura."""
    s = _boot(env_file, need_cloud=True)
    if show_config:
        console.print(f"cloud_host={s.cloud_host}  cloud_token={mask(s.cloud_token)}")

    async def go() -> None:
        http, cloud = _cloud(s)
        state = State(s.state_db)
        try:
            projs = _select([{"uuid": p["uuid"], "name": p.get("name") or p["uuid"], **p} for p in await cloud.projects()],
                            list(project or s.projects))
            console.print(f"[bold]{len(projs)} projeto(s) na Cloud[/bold]: {', '.join(p['name'] for p in projs)}")
            gs = tuple(g.strip() for g in groups.split(",") if g.strip())
            for p in projs:
                await an.analyze_project(cloud, state, p, groups=gs, conc=s.concurrency, since=s.tasks_since, log=console.print)
            _exclusions(s, state, exclude)
            if no_probe:
                rates = Rates()
                if s.upload_mbps:
                    rates.upload_bps, rates.upload_source = s.upload_mbps * 125_000, "configurado"
            else:
                rates = await probe(cloud, state, concurrency=s.concurrency, upload_mbps=s.upload_mbps,
                                    verify_tls=s.cloud_verify_tls)
            state.kv_set("rates", rates.as_dict())
            est = estimate(state, rates, s.concurrency, disk_dir=s.download_dir)
            _print_inventory(state)
            _print_estimate(est)
            j, m = report.write(report.build(state, est), s.report_dir, "analysis")
            lists = report.write_lists(state, s.report_dir)
            for p in state.projects():
                top = [x for x in report.folder_stats(state, p["source_uuid"]) if x["profundidade"] == 1][:8]
                if top:
                    t = Table(title=f"{p['name']} — maiores pastas de 1º nível")
                    for c, jj in (("Pasta", "left"), ("Arquivos", "right"), ("Volume", "right")):
                        t.add_column(c, justify=jj)
                    for x in top:
                        t.add_row(x["pasta"], f"{x['arquivos_total']:,}", human_bytes(x["bytes_total"]))
                    console.print(t)
            console.print(f"\nRelatório: {m}")
            console.print("Listas para avaliar (CSV): " + ", ".join(str(x) for x in lists))
        finally:
            await http.aclose()
            state.close()

    _do(go())


async def _check_hidden_routes(cloud: CloudSource, project: str) -> None:
    """A migração depende de rotas que a Cloud pública NÃO documenta. Se alguma parar de responder (por mudança da
    DJI ou por expiração da licença), o aviso aparece aqui antes de a migração falhar no meio."""
    probes = {
        "Biblioteca de mídia (/media/api/v1)": lambda: cloud.media_children(project, 0),
        "Biblioteca de modelos (/model/api/v1)": lambda: cloud.model_children(project, 0),
        "Lixeira de mídia (/media/api/v1/trash-files)": lambda: cloud.trash_children(project, 0),
        "Anotações de mapa (/map/api/v1)": lambda: cloud.element_groups(project),
    }
    t = Table(title="Rotas não documentadas na Cloud pública (usadas pelo inventário)")
    t.add_column("Rota")
    t.add_column("Situação")
    bad = 0
    for name, fn in probes.items():
        try:
            await fn()
            t.add_row(name, "[green]responde[/green]")
        except FH2Error as exc:
            bad += 1
            t.add_row(name, f"[red]FALHOU[/red] {str(exc)[:70]}")
    console.print(t)
    if bad:
        console.print("[yellow]Atenção: parte do inventário pode ficar incompleta. Veja a seção de particularidades do README.[/yellow]")


@app.command()
def check(env_file: Optional[list[str]] = EnvOpt,
          onprem: bool = typer.Option(False, "--onprem", help="Também testa autenticação no On-Premises")) -> None:
    """Checagem rápida, SOMENTE LEITURA: valida .env, token, projetos visíveis, volumes e disco. Não grava estado."""
    s = _boot(env_file, need_cloud=True, need_onprem=onprem)
    console.print(f"Cloud: {s.cloud_host}  token={mask(s.cloud_token)}  TLS={'ok' if s.cloud_verify_tls else 'DESLIGADO'}")
    console.print(f"Destino OP: {(s.onprem_host + '  token=' + mask(s.onprem_token)) if s.onprem_host else '(não configurado)'}")
    console.print(f"Disco: {s.download_dir}  estado: {s.state_db}  concorrência: {s.concurrency}")

    async def go() -> None:
        import shutil

        http, cloud = _cloud(s)
        try:
            projs = _select([{"uuid": p["uuid"], "name": p.get("name") or p["uuid"], **p} for p in await cloud.projects()],
                            list(s.projects))
            t = Table(title="Cloud — projetos visíveis com este token")
            for c, j in (("Projeto", "left"), ("Itens de mídia", "right"), ("Rotas", "right"), ("Docks", "right")):
                t.add_column(c, justify=j)
            for p in projs:
                _, total = await cloud.media_page(p["uuid"], 1, 1)
                wl = await cloud.waylines(p["uuid"])
                docks = [d for d in await cloud.devices(p["uuid"]) if (d.get("gateway") or {}).get("sn")]
                t.add_row(p["name"], f"{total:,}", str(len(wl)), str(len(docks)))
            console.print(t)
            await _check_hidden_routes(cloud, projs[0]["uuid"])
            d = s.download_dir
            while not d.exists() and d != d.parent:
                d = d.parent
            console.print(f"Espaço livre no disco de destino: {human_bytes(shutil.disk_usage(d).free)}")
        finally:
            await http.aclose()
        if onprem:
            ohttp, op = _onprem(s)
            try:
                org = s.org_uuid
                if not org:
                    raise FH2Error("organização do OP desconhecida: defina ONPREM_ORG_UUID")
                opp = await op.list_projects(org)
                console.print(f"OP: autenticado — {len(opp)} projeto(s) na organização")
                m = Table(title="Mapeamento Cloud → OP")
                for c in ("Projeto na Cloud", "Projeto no OP", "Situação"):
                    m.add_column(c)
                missing = 0
                for p in projs:
                    want = s.dest_name_for(p["name"])
                    hit = next((x for x in opp if norm(str(x.get("name", ""))) == norm(want) or str(x.get("uuid")) == want), None)
                    if hit is None:
                        missing += 1
                    m.add_row(p["name"], want, "[green]encontrado[/green]" if hit else
                              ("[yellow]será criado[/yellow]" if s.create_missing_projects else "[red]NÃO EXISTE[/red]"))
                console.print(m)
                if missing and not s.create_missing_projects:
                    raise FH2Error(f"{missing} projeto(s) sem destino no OP; ajuste PROJECT_MAP ou crie-os no OP")
            finally:
                await ohttp.aclose()
        console.print("[green]Checagem OK — nada foi escrito em lugar nenhum.[/green]")

    _do(go())


@app.command()
def measure(env_file: Optional[list[str]] = EnvOpt) -> None:
    """Mede a vazão real baixando uma AMOSTRA (<=128 MB, descartada: nada vai a disco) e atualiza as estimativas."""
    s = _boot(env_file, need_cloud=True)

    async def go() -> None:
        http, cloud = _cloud(s)
        state = State(s.state_db)
        try:
            rates = await probe(cloud, state, concurrency=s.concurrency, upload_mbps=s.upload_mbps, verify_tls=s.cloud_verify_tls)
            state.kv_set("rates", rates.as_dict())
            est = estimate(state, rates, s.concurrency, disk_dir=s.download_dir)
            _print_estimate(est)
            j, m = report.write(report.build(state, est), s.report_dir, "analysis")
            console.print(f"\nRelatório: {m}")
        finally:
            await http.aclose()
            state.close()

    _do(go())


@app.command()
def status(env_file: Optional[list[str]] = EnvOpt, exclude: Optional[list[str]] = ExclOpt) -> None:
    """Mostra inventário, progresso e estimativa restante a partir do estado local."""
    s = _boot(env_file)
    state = State(s.state_db)
    _exclusions(s, state, exclude)
    saved = state.kv_get("rates")
    rates = Rates(**saved) if saved else Rates()
    if s.upload_mbps:
        rates.upload_bps, rates.upload_source = s.upload_mbps * 125_000, "configurado"
    _print_inventory(state)
    _print_estimate(estimate(state, rates, s.concurrency, disk_dir=s.download_dir))


@app.command()
def download(env_file: Optional[list[str]] = EnvOpt, project: Optional[list[str]] = ProjOpt, exclude: Optional[list[str]] = ExclOpt,
             groups: Optional[str] = typer.Option(None, help="Subconjunto: " + ",".join(GROUP_KINDS)),
             retry_failed: bool = typer.Option(False, help="Recoloca as falhas na fila"),
             limit: Optional[int] = typer.Option(None, help="Baixa no máximo N itens (teste)")) -> None:
    """Fase 2: baixa tudo para o disco (retomável, sha256 por arquivo) e exporta os JSONs."""
    s = _boot(env_file, need_cloud=True)
    kinds = _kinds(groups)

    async def go() -> None:
        http, cloud = _cloud(s)
        state = State(s.state_db)
        dl = Downloader(cloud, state, s.download_dir, concurrency=s.concurrency, verify_tls=s.cloud_verify_tls, secrets=s.secrets,
                        backoff=s.http_backoff_s)
        try:
            if retry_failed:
                console.print(f"{state.reset_failed('download')} falhas recolocadas na fila")
            _exclusions(s, state, exclude)
            pid = _project_ids(state, project or list(s.projects))
            n = export_json(state, s.download_dir)
            console.print(f"{n} arquivos JSON exportados")
            for p in pid or [None]:
                meter = await _with_ticker(Meter(), dl.run(kinds, project=p, limit=limit), "download")
                console.print(f"[green]download concluído[/green] {meter.line()}")
            if "track" in kinds:
                _print_flights(flights.export_all(state, s.download_dir, set(pid) or None))
        finally:
            await dl.aclose()
            await http.aclose()
            state.close()

    _do(go())


def _print_flights(res: dict) -> None:
    for name, r in res.items():
        console.print(f"Voos exportados ({name}): {r['tasks']:,} tarefas, {r['tracks']:,} com trilha ({r['points']:,} pontos) "
                      "-> tasks.csv, flights.geojson, flights.kml, gpx/")


@app.command(name="export-flights")
def export_flights(env_file: Optional[list[str]] = EnvOpt, project: Optional[list[str]] = ProjOpt) -> None:
    """Gera CSV, GeoJSON, KML e GPX do histórico de voos já baixado. Offline: não acessa Cloud nem OP."""
    s = _boot(env_file)
    state = State(s.state_db)
    try:
        _print_flights(flights.export_all(state, s.download_dir, set(_project_ids(state, project or list(s.projects))) or None))
    finally:
        state.close()


def _project_ids(state: State, names: list[str]) -> list[str]:
    if not names:
        return []
    want = {norm(n) for n in names}
    return [p["source_uuid"] for p in state.projects() if norm(p["name"]) in want or p["source_uuid"] in names]


def _up_kinds(groups: Optional[str], experimental: bool) -> tuple[str, ...]:
    base = DEFAULT_UP_KINDS + (EXPERIMENTAL_UP_KINDS if experimental else ())
    if not groups:
        return base
    m = {"media": ("media_folder", "media_file"), "waylines": ("wayline",), "models": ("model",),
         "map": ("map_groups",), "areas": ("flight_areas",)}
    out: list[str] = []
    for g in (x.strip() for x in groups.split(",") if x.strip()):
        if g not in m:
            raise typer.BadParameter(f"grupo inválido {g!r}; use {sorted(m)}")
        out += m[g]
    return tuple(out)


def _confirm_write(s: Settings, state: State, projects: list[str], kinds: tuple[str, ...], yes: bool) -> None:
    console.print(f"\n[bold yellow]ESCRITA NO DESTINO[/bold yellow]  OP={s.onprem_host}  token={mask(s.onprem_token)}")
    console.print(f"Projetos: {', '.join(projects) or 'todos'}   Tipos: {', '.join(kinds)}")
    if not yes and not typer.confirm("Confirmar escrita no On-Premises?", default=False):
        raise typer.Exit(0)


@app.command()
def upload(env_file: Optional[list[str]] = EnvOpt, project: Optional[list[str]] = ProjOpt, exclude: Optional[list[str]] = ExclOpt,
           groups: Optional[str] = typer.Option(None, help="media,waylines,models,map,areas"),
           experimental: bool = typer.Option(False, help="Inclui modelos, anotações e áreas de voo (contrato não validado)"),
           convert_models: bool = typer.Option(False, "--convert-models", help="Converte modelos obj/ply/normal_ply para 3D Tiles antes de enviar "
                                               "(o OP recusa esses formatos com 221005). Precisa do serviço fh2mig-3d"),
           convert_max_mib: int = typer.Option(convert3d.DEFAULT_MAX_MIB, "--convert-max-mib", help="Maior pacote (MiB) que aceita converter"),
           retry_failed: bool = typer.Option(False), yes: bool = typer.Option(False, "--yes", help="Não pedir confirmação")) -> None:
    """Fase 3 (duas fases): envia ao OP o que já foi baixado para o disco."""
    s = _boot(env_file, need_onprem=True)
    kinds = _up_kinds(groups, experimental)

    async def go() -> None:
        http, op = _onprem(s)
        state = State(s.state_db)
        try:
            _exclusions(s, state, exclude)
            _confirm_write(s, state, list(project or s.projects), kinds, yes)
            if retry_failed:
                console.print(f"{state.reset_failed('upload')} falhas recolocadas na fila")
            up = Uploader(op, state, s, s.download_dir, convert_models=convert_models, convert_max_mib=convert_max_mib)
            for p in _project_ids(state, list(project or s.projects)) or [None]:
                meter = await _with_ticker(Meter(), up.run(kinds, project=p, concurrency=s.concurrency), "upload")
                console.print(f"[green]upload concluído[/green] {meter.line()}")
        finally:
            await http.aclose()
            state.close()

    _do(go())


@app.command(name="convert-models")
def convert_models_cmd(env_file: Optional[list[str]] = EnvOpt, project: Optional[list[str]] = ProjOpt,
                       dry_run: bool = typer.Option(False, "--dry-run", help="Só classifica os modelos baixados, sem converter"),
                       max_mib: int = typer.Option(convert3d.DEFAULT_MAX_MIB, "--max-mib", help="Maior pacote (MiB) que aceita converter"),
                       limit: Optional[int] = typer.Option(None, help="Converte no máximo N modelos (teste)")) -> None:
    """Converte, só no disco, os modelos 3D baixados que o OP não aceita (obj, ply, normal_ply) para 3D Tiles.

    Não acessa a Cloud nem o OP. Os pacotes convertidos ficam em <downloads>/_convertidos e o `upload --convert-models`
    os reaproveita. Com --dry-run mostra só quantos modelos de cada formato existem e o que cada um exige."""
    s = _boot(env_file)

    state = State(s.state_db)
    try:
        names = {p["source_uuid"]: p["name"] for p in state.projects()}
        pids = _project_ids(state, list(project or s.projects)) or list(names)
        counts: dict[tuple[str, str], list[int]] = {}
        todo: list[tuple[str, Path]] = []
        for pid in pids:
            for r in state.query("SELECT * FROM items WHERE kind='model' AND project=? AND dl_status='done' AND local_path IS NOT NULL", (pid,)):
                local = resolve_path(s.download_dir, r["local_path"])
                kind = convert3d.classify(local) if local.is_file() else "ausente"
                c = counts.setdefault((names[pid], kind), [0, 0])
                c[0] += 1
                c[1] += int(r["size"] or 0)
                if kind in convert3d.KINDS_CONVERTIBLE:
                    todo.append((names[pid], local))
        t = Table("Projeto", "Formato", "Modelos", "Tamanho", "Situação")
        why = {"3dtiles": "serve ao OP como está", "tif": "serve ao OP como está", "osgb": "SEM conversor (textura embutida)",
               "ausente": "arquivo não baixado", "desconhecido": "formato não reconhecido"}
        for (pn, kind), (n, b) in sorted(counts.items()):
            t.add_row(pn, kind, str(n), human_bytes(b), why.get(kind, "converte para 3D Tiles"))
        console.print(t)
        if dry_run or not todo:
            return
        work = s.download_dir / "_convertidos"
        ok = bad = 0
        for pn, local in todo[: limit or None]:
            try:
                _, info = convert3d.prepare(local, work, max_mib=max_mib)
                ok += 1
                if info:
                    console.print(f"  [green]ok[/green] {pn}: {local.name} -> {info['kind_out'] if 'kind_out' in info else 'reaproveitado'} "
                                  f"({human_bytes(info['bytes_in'])} -> {human_bytes(info['bytes_out'])})")
            except FH2Error as exc:
                bad += 1
                console.print(f"  [red]falhou[/red] {pn}: {local.name}: {exc}")
        console.print(f"[green]convertidos: {ok}[/green]" + (f"  [red]falhas: {bad}[/red]" if bad else ""))
    finally:
        state.close()


@app.command()
def folders(env_file: Optional[list[str]] = EnvOpt, project: Optional[list[str]] = ProjOpt,
            max_depth: int = typer.Option(3, help="Profundidade máxima (1 = só a raiz da mídia)"),
            skip: Optional[list[str]] = typer.Option(None, "--skip", help="Regex extra de nome de pasta a deixar fora; repetível"),
            dry_run: bool = typer.Option(False, "--dry-run", help="Só lista o que criaria, sem escrever no OP"),
            yes: bool = typer.Option(False, "--yes", help="Não pedir confirmação")) -> None:
    """Cria no OP só a estrutura organizada de pastas da mídia, sem enviar arquivos nem marcar nada como excluído.

    Deixa de fora o que a Cloud gera sozinha (pasta de missão com data e hora, de voo, AutoRecord, M3TD...)."""
    s = _boot(env_file, need_onprem=True)
    extra = tuple(re.compile(x, re.I) for x in (skip or ()))

    async def go() -> None:
        http, op = _onprem(s)
        state = State(s.state_db)
        try:
            names = {p["source_uuid"]: p["name"] for p in state.projects()}
            todo = []
            for pid in _project_ids(state, list(project or s.projects)) or list(names):
                rows = state.query("SELECT * FROM items WHERE kind='media_folder' AND project=? AND up_status='pending'", (pid,))
                sel = [r for r in rows if is_structure(r["rel_path"], max_depth, extra)]
                total = state.query("SELECT COUNT(*) n FROM items WHERE kind='media_folder' AND project=?", (pid,))[0]["n"]
                console.print(f"{names[pid]}: {len(sel)} pastas a criar de {total} na Cloud "
                              f"(já criadas: {total - len(rows)}; fora da estrutura: {len(rows) - len(sel)})")
                todo += sel
            if dry_run:
                for r in sorted(todo, key=lambda r: r["rel_path"] or ""):
                    console.print(f"  {r['rel_path']}")
                return
            _confirm_write(s, state, list(project or s.projects), ("media_folder",), yes)
            ok, bad = await Uploader(op, state, s, s.download_dir).create_folders(todo)
            console.print(f"[green]pastas criadas: {ok}[/green]" + (f"  [red]falhas: {bad}[/red]" if bad else ""))
        finally:
            await http.aclose()
            state.close()

    _do(go())


@app.command()
def points(env_file: Optional[list[str]] = EnvOpt, project: Optional[list[str]] = ProjOpt,
           csv_path: Path = typer.Option(..., "--csv", exists=True, dir_okay=False,
                                         help="CSV (',' ou ';') com name, lat, lon e, opcionais, alt, layer, color, icon, desc"),
           columns: Optional[str] = typer.Option(None, "--columns", help="Nomes das colunas no seu CSV (ex.: name=ID,lat=LATITUDE,lon=LONGITUDE)"),
           layer: str = typer.Option("Pontos", "--layer", help="Camada dos pontos sem 'layer' no CSV; '/' separa níveis (ex.: 'Ativos/Torres')"),
           batch: str = typer.Option("points", "--batch", help="Nome do lote no estado: identifica o que este comando já enviou"),
           relocate: bool = typer.Option(False, "--relocate", help="Em vez de enviar, move para a camada do CSV os pontos que este lote já criou"),
           limit: Optional[int] = typer.Option(None, "--limit", min=1, help="Processa no máximo N pontos (teste)"),
           dry_run: bool = typer.Option(False, "--dry-run", help="Só mostra o plano, sem acessar o OP"),
           yes: bool = typer.Option(False, "--yes", help="Não pedir confirmação")) -> None:
    """Cria no OP, como anotações de mapa, os pontos de um CSV que ainda não existem na Cloud nem no OP (pelo nome).

    Sem altitude no CSV, o ponto vai com Z=0 preso ao terreno. Exige o projeto já analisado (`analyze`)."""
    s = _boot(env_file, need_onprem=not dry_run)

    async def go() -> None:
        state = State(s.state_db)
        try:
            names = list(project or s.projects)
            ids = _project_ids(state, names)
            if len(ids) != 1:
                raise ConfigError("informe exatamente um projeto já analisado (-p)")
            pid = ids[0]
            row = state.query("SELECT meta FROM items WHERE project=? AND kind='map_groups'", (pid,))
            groups = (json.loads(row[0]["meta"] or "{}").get("groups") or []) if row else []
            plan = pts.plan_points(csv_path, pts.element_names(groups), columns=pts.parse_columns(columns), default_layer=layer)
            console.print(f"pontos no plano: {len(plan['rows'])}   pulados: {plan['skipped'] or 'nenhum'}\npor camada: {plan['por_camada']}")
            if dry_run or not plan["rows"]:
                return
            _confirm_write(s, state, names, ("points (mover)" if relocate else "points",), yes)
            http, op = _onprem(s)
            try:
                ws = await Uploader(op, state, s, s.download_dir).ensure_project(pid)
                if relocate:
                    res = await pts.relocate_points(op, state, ws, pid, plan["rows"], batch=batch, limit=limit)
                else:
                    res = await pts.send_points(op, state, ws, pid, plan["rows"][:limit], batch=batch)
            finally:
                await http.aclose()
            errors = res.pop("erros", [])
            console.print("   ".join(f"{k}: {v}" for k, v in res.items()))
            for e in errors:
                console.print(f"  [red]falhou[/red] {scrub(e, s.secrets)}")
            if res.get("falhas"):
                raise typer.Exit(1)
        finally:
            state.close()

    _do(go())


@app.command()
def stream(env_file: Optional[list[str]] = EnvOpt, project: Optional[list[str]] = ProjOpt, exclude: Optional[list[str]] = ExclOpt,
           groups: Optional[str] = typer.Option(None, help="media,waylines"),
           yes: bool = typer.Option(False, "--yes")) -> None:
    """Migração em streaming: baixa e já envia cada arquivo ao OP, apagando o temporário. Sem cópia local completa."""
    s = _boot(env_file, need_cloud=True, need_onprem=True)
    kinds = tuple(k for k in _up_kinds(groups, False) if k != "media_folder")

    async def go() -> None:
        chttp, cloud = _cloud(s)
        ohttp, op = _onprem(s)
        state = State(s.state_db)
        dl = Downloader(cloud, state, s.download_dir, concurrency=s.concurrency, verify_tls=s.cloud_verify_tls, secrets=s.secrets,
                        backoff=s.http_backoff_s)
        up = Uploader(op, state, s, s.download_dir)
        try:
            _exclusions(s, state, exclude)
            _confirm_write(s, state, list(project or s.projects), kinds, yes)
            pids = _project_ids(state, list(project or s.projects)) or [None]
            for p in pids:  # pastas primeiro
                await up.run(("media_folder",), project=p, require_downloaded=False)

            async def after(item: dict, path: Path | None) -> None:
                row = state.get(item["key"])
                await up.upload_item(row)
                if path is not None:
                    path.unlink(missing_ok=True)
                    state.mark(item["key"], local_path=None)

            for p in pids:
                meter = await _with_ticker(Meter(), dl.run(kinds, project=p, on_done=after), "stream")
                console.print(f"[green]stream concluído[/green] {meter.line()}")
        finally:
            await dl.aclose()
            await chttp.aclose()
            await ohttp.aclose()
            state.close()

    _do(go())


@app.command()
def verify(env_file: Optional[list[str]] = EnvOpt, deep: bool = typer.Option(False, help="Recalcula sha256 de TODOS os arquivos"),
           check_source: bool = typer.Option(True, help="Compara com a Cloud de agora (deriva desde a análise)"),
           check_dest: bool = typer.Option(False, help="Compara contagens com o OP (precisa de ONPREM_*)")) -> None:
    """Somente verificação e relatório. Não escreve na Cloud nem no OP."""
    s = _boot(env_file, need_cloud=check_source, need_onprem=check_dest)

    async def go() -> None:
        state = State(s.state_db)
        rep: dict = {"local": vf.verify_local(state, s.download_dir, deep=deep), "falhas": vf.failures(state, s.secrets)}
        https = []
        try:
            if check_source:
                h, cloud = _cloud(s)
                https.append(h)
                rep["origem"] = await vf.verify_source(cloud, state)
            if check_dest:
                h, op = _onprem(s)
                https.append(h)
                rep["destino"] = await vf.verify_dest(op, state, s.report_dir)
            saved = state.kv_get("rates")
            est = estimate(state, Rates(**saved) if saved else Rates(), s.concurrency, disk_dir=s.download_dir)
            j, m = report.write(report.build(state, est, {"verify": rep}), s.report_dir, "verify")
            console.print_json(data=rep)
            console.print(f"\nRelatório: {m}")
        finally:
            for h in https:
                await h.aclose()
            state.close()

    _do(go())


@app.command()
def run(env_file: Optional[list[str]] = EnvOpt, project: Optional[list[str]] = ProjOpt, exclude: Optional[list[str]] = ExclOpt,
        mode: str = typer.Option("two-phase", help="two-phase | stream"),
        yes: bool = typer.Option(False, "--yes")) -> None:
    """Fluxo completo: analisa → mostra estimativas → confirma → migra → verifica."""
    s = _boot(env_file, need_cloud=True, need_onprem=True)
    if mode not in {"two-phase", "stream"}:
        raise typer.BadParameter("mode deve ser two-phase ou stream")
    analyze(env_file=env_file, project=project, exclude=exclude, groups=",".join(an.ALL_GROUPS), no_probe=False, show_config=False)
    if not yes and not typer.confirm(f"Prosseguir com a migração ({mode})?", default=False):
        raise typer.Exit(0)
    if mode == "two-phase":
        download(env_file=env_file, project=project, exclude=exclude, groups=None, retry_failed=False, limit=None)
        upload(env_file=env_file, project=project, exclude=exclude, groups=None, experimental=False, retry_failed=False, yes=True)
    else:
        stream(env_file=env_file, project=project, exclude=exclude, groups=None, yes=True)
    verify(env_file=env_file, deep=False, check_source=True, check_dest=True)
