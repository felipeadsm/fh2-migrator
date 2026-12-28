"""Testes de ponta a ponta: CLI real  <->  FlightHub 2 falso em HTTP real (Cloud + CDN + OP + S3).

Cobrem a estratégia combinada: (1) análise geral com estimativa de tempo, (2) migração em duas fases OU em
streaming, (3) verificação/relatório somente leitura — e a higiene de credenciais em todas elas.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from e2e.fake_fh2 import CLOUD_TOKEN, OP_TOKEN, PREFIX, blob, geo
from fh2mig.state import State


def kinds(env) -> dict[str, int]:
    s = State(env.state_db)
    try:
        return {r["kind"]: r["n"] for r in s.query("SELECT kind, COUNT(*) n FROM items GROUP BY kind")}
    finally:
        s.close()


def rows(env, sql, args=()):
    s = State(env.state_db)
    try:
        return [dict(r) for r in s.query(sql, args)]
    finally:
        s.close()


def last_report(env, prefix: str) -> dict:
    return json.loads(sorted(env.report_dir.glob(f"{prefix}-*.json"))[-1].read_text())


def assert_no_secret_anywhere(env, *extra: str) -> None:
    """Nenhum token (nem URL assinada) pode existir em saída, estado, relatórios ou arquivos exportados."""
    secrets = [CLOUD_TOKEN, OP_TOKEN, *extra]
    blobs = [o for o in env.outputs]
    for p in env.root.rglob("*"):
        if p.is_file() and p.name != "e2e.env":
            if "media" in p.parts and p.suffix == ".jpg":
                continue  # payload binário de teste, sem relação com credenciais
            blobs.append(p.read_bytes().decode("utf-8", "ignore"))
    for s in secrets:
        assert not any(s in b for b in blobs), f"segredo {s[:12]}… vazou"
    state_bytes = b"".join(p.read_bytes() for p in env.root.rglob("state.db*")).decode("utf-8", "ignore")
    assert "sig=" not in state_bytes, "URL assinada ficou no arquivo de estado"
    assert "Bearer " not in state_bytes
    import sqlite3

    for db in env.root.rglob("state.db"):
        con = sqlite3.connect(db)
        assert con.execute("SELECT COUNT(*) FROM items WHERE url IS NOT NULL").fetchone()[0] == 0, "URL assinada persistida"
        con.close()


# ---------------------------------------------------------------------------------------------- 1) ANÁLISE
def test_analise_inventaria_tudo_estima_tempo_e_nao_escreve_em_lugar_nenhum(cli, fh2, env):
    fake, _ = fh2
    r = cli("analyze")

    # inventário completo do que a API expõe
    k = kinds(env)
    assert k["media_file"] == 30 and k["media_folder"] == 3
    assert k["wayline"] == 3                    # waypoint + mapping_2d + mapping_3d (nada filtrado)
    trash = json.loads(rows(env, "SELECT v FROM kv WHERE k LIKE 'trash:%'")[0]["v"])
    assert (trash["arquivos"], trash["bytes"], trash["expire_days"]) == (3, 23, 30)   # solto.jpg + a.jpg + b.jpg
    assert {a["eliminacao_definitiva"] for a in trash["raiz"]} == {"2026-11-22"}      # 23/10 + 30 dias
    assert k["model"] == 4                      # biblioteca (901 + 904 em pasta) + 902 da lista pública + 903 só do mapa offline
    assert rows(env, "SELECT rel_path FROM items WHERE kind='model' AND source_id='904'")[0]["rel_path"].startswith("Pasta Modelos/")
    assert k["task"] == 3 and k["track"] == 3
    assert {"map_groups", "flight_areas", "flight_areas_file", "offline_map", "devices", "project_meta"} <= set(k)
    paths = [x["rel_path"] for x in rows(env, "SELECT rel_path FROM items WHERE kind='media_file'")]
    assert len(set(paths)) == 30                # homônimos e pastas irmãs de mesmo nome não colidem no disco
    assert all(".." not in p and not p.startswith("/") for p in paths)

    # estimativa de tempo ao vivo (vazão medida na amostra) e as duas estratégias de migração
    assert "Estimativa de tempo" in r.output and "Duas fases" in r.output and "Streaming" in r.output
    rep = last_report(env, "analysis")
    est = rep["estimate"]
    assert est["rates"]["download_measured"] is True and est["download"]["files"] > 0
    assert est["two_phase_seconds"] >= est["stream_seconds"] > 0
    assert est["rates"]["upload_source"] == "configurado"          # UPLOAD_MBPS=800
    assert any(env.report_dir.glob("analysis-*.md"))

    # listas para avaliação humana: itens e pastas (sem credenciais)
    import csv

    itens = list(csv.DictReader((env.report_dir / "itens-Area_Teste.csv").open(encoding="utf-8")))
    assert sum(1 for r in itens if r["tipo"] == "Fotos/vídeos/arquivos") == 30 and sum(1 for r in itens if r["tipo"] == "Rotas (KMZ)") == 3
    pastas = list(csv.DictReader((env.report_dir / "pastas-Area_Teste.csv").open(encoding="utf-8")))
    assert pastas and int(pastas[0]["bytes_total"]) >= int(pastas[-1]["bytes_total"])      # ordenado por volume
    assert next(p for p in pastas if p["pasta"] == "RAIZ")["arquivos_total"] == "30"        # soma subpastas na raiz

    # somente leitura: nada foi escrito na Cloud nem no OP
    assert fake.mutations("cloud") == [] and [e for e in fake.log if e[0] in ("op", "s3")] == []
    assert_no_secret_anywhere(env)


# ---------------------------------------------------------------------------------------------- 2) DUAS FASES
def test_duas_fases_baixa_tudo_envia_ao_op_e_verifica(cli, fh2, env):
    fake, _ = fh2
    cli("analyze")
    cli("download")

    # --- fase de download: bytes exatos no disco, URLs vencidas renovadas, trilhas e JSONs exportados
    files = rows(env, "SELECT source_id, local_path, sha256, dl_status FROM items WHERE kind='media_file'")
    assert len(files) == 30 and all(f["dl_status"] == "done" for f in files)
    for f in files:
        data = (env.download_dir / f["local_path"]).read_bytes()
        assert data == blob(int(f["source_id"])) and hashlib.sha256(data).hexdigest() == f["sha256"]
    assert not list(env.download_dir.rglob("*.part"))
    assert any(e[2].endswith("/url") for e in fake.log if e[0] == "cloud")          # renovou as URLs vencidas
    assert all((env.download_dir / w["local_path"]).read_bytes().startswith(b"PK") for w in
               rows(env, "SELECT local_path FROM items WHERE kind='wayline'"))
    proj_dir = next(env.download_dir.iterdir())
    assert (proj_dir / "meta" / "map_annotations.json").exists() and (proj_dir / "meta" / "tasks.jsonl").exists()
    assert len(list((proj_dir / "tracks").glob("*.json"))) == 2                     # a 3ª task não tem trilha na DJI
    assert fake.mutations("cloud") == []                                            # a Cloud só foi lida

    st = cli("status")
    assert "Baixados" in st.output and "Estimativa de tempo" in st.output

    # --- fase de upload: projeto criado, pastas pai→filho, arquivos no storage e registrados
    cli("upload", "--yes")
    assert [p["name"] for p in fake.op_projects] == ["Area Teste"]
    by_name = {f["name"]: f for f in fake.op_folders}
    assert fake.op_folders[0]["parent_id"] == 0                                      # raiz primeiro
    assert all(f["parent_id"] == fake.op_folders[0]["id"] for f in fake.op_folders[1:])  # filhos apontam para o pai criado
    assert len(fake.op_files) == 30
    for f in fake.op_files:
        assert f["object_key"].startswith(PREFIX + "/") and fake.s3[f["object_key"]] == blob(int(f["metadata"]["source_file_id"]))
        src_parent = fake.files[int(f["metadata"]["source_file_id"])]["parent"]
        want = rows(env, "SELECT dest_id FROM items WHERE key=?", (f"media_folder:proj-0001:{src_parent}",))[0]["dest_id"]
        assert str(f["parent_id"]) == want                                           # hierarquia preservada
    assert len(fake.op_waylines) == 3 and all(fake.s3[w["object_key"]].startswith(b"PK") for w in fake.op_waylines)
    assert max(fake.wayline_polls.values()) >= 2                                     # esperou o parse assíncrono do KMZ

    # --- idempotência: repetir o upload não duplica nada
    before = (len(fake.op_files), len(fake.op_folders), len(fake.op_waylines), len(fake.mutations("op")))
    cli("upload", "--yes")
    assert (len(fake.op_files), len(fake.op_folders), len(fake.op_waylines), len(fake.mutations("op"))) == before

    # --- verificação somente leitura contra origem e destino
    cli("verify", "--check-dest")
    v = last_report(env, "verify")["verify"]
    assert v["local"]["ausentes"] == 0 and v["local"]["sha256_divergentes"] == 0 and v["local"]["tamanho_divergente"] == 0
    dest = next(iter(v["destino"].values()))
    assert dest["midia_no_op"] == 33 and dest["rotas_no_op"] == 3
    assert v["falhas"] == {"download": [], "upload": []}
    assert_no_secret_anywhere(env)


# ---------------------------------------------------------------------------------------------- 3) STREAMING
def test_streaming_envia_cada_arquivo_e_nao_mantem_copia_local(cli, fh2, env):
    fake, _ = fh2
    cli("analyze")
    cli("stream", "--yes")

    assert len(fake.op_files) == 30 and len(fake.op_waylines) == 3 and len(fake.op_folders) == 3
    for f in fake.op_files:
        assert fake.s3[f["object_key"]] == blob(int(f["metadata"]["source_file_id"]))
    leftover = [p for p in env.download_dir.rglob("*") if p.is_file() and p.suffix in (".jpg", ".kmz", ".part")]
    assert leftover == []                                                            # nada de 1–2 TB parado em disco
    done = rows(env, "SELECT COUNT(*) n FROM items WHERE kind='media_file' AND up_status='done'")[0]["n"]
    assert done == 30
    assert fake.mutations("cloud") == []
    assert_no_secret_anywhere(env)


# ---------------------------------------------------------------------------------------------- 4) RECUPERAÇÃO
def test_falhas_de_download_sao_registradas_e_retomadas_depois(cli, fh2, env):
    fake, _ = fh2
    cli("analyze")
    fake.cdn_blocked = {"11", "12"}                                                  # CDN recusa 2 arquivos
    r = cli("download")
    failed = rows(env, "SELECT source_id, dl_error FROM items WHERE kind='media_file' AND dl_status='failed'")
    assert sorted(f["source_id"] for f in failed) == ["11", "12"]
    assert all("sig=" not in (f["dl_error"] or "") for f in failed)                  # erro nunca carrega assinatura
    assert "falhas 2" in r.output

    fake.cdn_blocked = set()
    cli("download", "--retry-failed")
    assert rows(env, "SELECT COUNT(*) n FROM items WHERE kind='media_file' AND dl_status='done'")[0]["n"] == 30
    cli("verify", "--no-check-source")
    assert last_report(env, "verify")["verify"]["falhas"]["download"] == []


def test_op_fora_do_ar_marca_falha_e_retoma_sem_duplicar(cli, fh2, env):
    fake, _ = fh2
    cli("analyze")
    cli("download")
    fake.op_fail_callbacks = True
    cli("upload", "--yes", "--groups", "media")
    assert rows(env, "SELECT COUNT(*) n FROM items WHERE kind='media_file' AND up_status='failed'")[0]["n"] == 30
    assert len(fake.op_files) == 0 and len(fake.op_folders) == 3

    fake.op_fail_callbacks = False
    cli("upload", "--yes", "--groups", "media", "--retry-failed")
    assert len(fake.op_files) == 30 and len(fake.op_folders) == 3                    # pastas não foram recriadas


# ---------------------------------------------------------------------------------------------- 5) VERIFICAÇÃO
def test_verificacao_detecta_corrupcao_ausencia_e_deriva_sem_escrever(cli, fh2, env):
    fake, _ = fh2
    cli("analyze")
    cli("download")
    victims = rows(env, "SELECT local_path FROM items WHERE kind='media_file' ORDER BY source_id LIMIT 2")
    p1, p2 = env.download_dir / victims[0]["local_path"], env.download_dir / victims[1]["local_path"]
    raw = p1.read_bytes()
    p1.write_bytes(bytes([raw[0] ^ 0xFF]) + raw[1:])                                 # corrompe 1 byte (mesmo tamanho)
    p2.unlink()                                                                      # some outro arquivo
    fake.add_cloud_file(99)                                                          # algo novo surgiu na Cloud
    n_before = len(fake.log)

    cli("verify", "--deep")
    v = last_report(env, "verify")["verify"]
    assert v["local"]["sha256_divergentes"] == 1 and v["local"]["ausentes"] == 1
    drift = next(iter(v["origem"].values()))["midia"]
    assert drift["diferenca"] == 1
    new = fake.log[n_before:]
    assert all(e[1] == "GET" for e in new if e[0] in ("cloud", "op")) and not [e for e in new if e[0] in ("op", "s3")]


# ---------------------------------------------------------------------------------------------- 6) SEGURANÇA / ERROS
def test_escrita_no_destino_exige_confirmacao(cli, fh2, env):
    fake, _ = fh2
    cli("analyze")
    cli("download")
    r = cli("upload", input="n\n")
    assert "Confirmar escrita" in r.output
    assert fake.op_projects == [] and fake.mutations("op") == [] and fake.s3 == {}


def test_token_invalido_falha_com_mensagem_limpa_e_sem_vazar(cli, fh2, env, monkeypatch):
    monkeypatch.setenv("CLOUD_USER_TOKEN", "token-errado-ZZZZ9999")
    r = cli("analyze", ok=False)
    assert r.exit_code == 1 and "ERRO" in r.output and "token-errado-ZZZZ9999" not in r.output


def test_sem_credenciais_orienta_o_usuario_sem_stacktrace(cli, env, monkeypatch):
    monkeypatch.delenv("CLOUD_USER_TOKEN")
    r = cli("analyze", ok=False)
    assert r.exit_code != 0 and ".env" in r.output


# ---------------------------------------------------------------------------------------------- 7) FLUXO COMPLETO
def test_comando_run_faz_analise_confirma_migra_e_verifica_nas_duas_estrategias(cli, fh2, env):
    fake, _ = fh2
    r = cli("run", "--mode", "two-phase", "--yes")
    assert "Estimativa de tempo" in r.output and "upload concluído" in r.output
    assert len(fake.op_files) == 30 and len(fake.op_waylines) == 3
    v = last_report(env, "verify")["verify"]
    assert v["local"]["ausentes"] == 0 and next(iter(v["destino"].values()))["midia_no_op"] == 33
    assert_no_secret_anywhere(env)


def test_comando_run_em_streaming_ponta_a_ponta(cli, fh2, env):
    fake, _ = fh2
    r = cli("run", "--mode", "stream", "--yes")
    assert "stream concluído" in r.output and len(fake.op_files) == 30
    assert next(iter(last_report(env, "verify")["verify"]["destino"].values()))["midia_no_op"] == 33
    assert_no_secret_anywhere(env)


# ---------------------------------------------------------------------------------------------- 8) CHECAGEM
def test_check_valida_credenciais_e_conectividade_sem_escrever_nada(cli, fh2, env):
    fake, _ = fh2
    r = cli("check", "--onprem")
    assert "Area Teste" in r.output and "Checagem OK" in r.output and "OP: autenticado" in r.output
    assert fake.mutations("cloud") == [] and fake.mutations("op") == [] and fake.s3 == {}
    assert not env.state_db.exists()                                                 # nem estado é criado
    assert CLOUD_TOKEN not in r.output and OP_TOKEN not in r.output
    assert "Rotas não documentadas" in r.output and r.output.count("responde") == 4   # mídia, modelos, lixeira, mapa


def test_check_com_token_errado_falha_sem_vazar(cli, fh2, env, monkeypatch):
    monkeypatch.setenv("ONPREM_USER_TOKEN", "op-errado-9999XXXX")
    r = cli("check", "--onprem", ok=False)
    assert r.exit_code == 1 and "op-errado-9999XXXX" not in r.output


# ---------------------------------------------------------------------------------------------- 9) OP: 1 org, 3 projetos
def _op_com_tres_projetos(fake):
    fake.op_projects = [{"uuid": "proj-A", "name": "ÁREA NORTE"}, {"uuid": "proj-B", "name": "ÁREA SUL"},
                        {"uuid": "proj-C", "name": "RECÔNCAVO"}]


def test_destino_com_tres_projetos_usa_mapeamento_explicito_e_nunca_cria(cli, fh2, env, monkeypatch):
    fake, _ = fh2
    _op_com_tres_projetos(fake)
    monkeypatch.setenv("CREATE_MISSING_PROJECTS", "false")
    monkeypatch.setenv("PROJECT_MAP", "Area Teste = ÁREA SUL")        # nome diferente na origem -> projeto B do OP

    chk = cli("check", "--onprem")
    assert "Mapeamento Cloud" in chk.output and "ÁREA SUL" in chk.output and "encontrado" in chk.output

    cli("analyze")
    cli("download")
    cli("upload", "--yes")
    assert fake.op_files and {f["ws"] for f in fake.op_files} == {"proj-B"}          # tudo no projeto mapeado
    assert {f["ws"] for f in fake.op_folders} == {"proj-B"}
    created = [e for e in fake.log if e[0] == "op" and e[1] == "POST" and e[2].endswith("/projects")]
    assert created == [] and len(fake.op_projects) == 3                              # nada foi criado no OP
    v = cli("verify", "--check-dest")
    assert next(iter(last_report(env, "verify")["verify"]["destino"].values()))["midia_no_op"] == 33


def test_nome_igual_sem_acento_casa_sozinho_com_o_projeto_do_op(cli, fh2, env, monkeypatch):
    fake, _ = fh2
    fake.op_projects = [{"uuid": "proj-A", "name": "ÁREA  TESTE".replace("  ", " ")}]   # 'ÁREA TESTE' x 'Area Teste'
    monkeypatch.setenv("CREATE_MISSING_PROJECTS", "false")
    cli("analyze")
    cli("download")
    cli("upload", "--yes", "--groups", "waylines")
    assert fake.op_waylines and len(fake.op_projects) == 1


def test_check_reprova_quando_projeto_de_destino_nao_existe(cli, fh2, env, monkeypatch):
    fake, _ = fh2
    _op_com_tres_projetos(fake)
    monkeypatch.setenv("CREATE_MISSING_PROJECTS", "false")
    r = cli("check", "--onprem", ok=False)
    assert r.exit_code == 1 and "NÃO EXISTE" in r.output and "PROJECT_MAP" in r.output


def test_upload_recusa_projeto_inexistente_com_mensagem_que_lista_os_do_op(cli, fh2, env, monkeypatch):
    fake, _ = fh2
    _op_com_tres_projetos(fake)
    monkeypatch.setenv("CREATE_MISSING_PROJECTS", "false")
    cli("analyze")
    cli("download")
    cli("upload", "--yes")
    failed = rows(env, "SELECT up_error FROM items WHERE up_status='failed' LIMIT 1")
    assert failed and "ÁREA NORTE" in failed[0]["up_error"] and "PROJECT_MAP" in failed[0]["up_error"]
    assert fake.op_files == [] and fake.s3 == {}


def test_env_em_camadas_destino_compartilhado_mais_um_env_por_organizacao(cli, fh2, env, monkeypatch, tmp_path):
    from e2e.fake_fh2 import OP_ORG

    _, srv = fh2
    for k in ("CLOUD_HOST", "CLOUD_USER_TOKEN", "ONPREM_HOST", "ONPREM_USER_TOKEN", "ONPREM_ORG_UUID"):
        monkeypatch.delenv(k)
    onprem = tmp_path / ".env.onprem"
    onprem.write_text(f"ONPREM_HOST={srv.base}\nONPREM_USER_TOKEN={OP_TOKEN}\nONPREM_ORG_UUID={OP_ORG}\n")
    source = tmp_path / ".env.fonte"          # traz ONPREM_* vazios de propósito: não podem apagar os do outro arquivo
    source.write_text(f"CLOUD_HOST={srv.base}\nCLOUD_USER_TOKEN={CLOUD_TOKEN}\nONPREM_HOST=\nONPREM_USER_TOKEN=\n")
    r = cli("check", "--onprem", "--env-file", str(onprem), "--env-file", str(source))
    assert "OP: autenticado" in r.output and "Checagem OK" in r.output


def test_measure_mede_vazao_sobre_o_inventario_sem_gravar_midia(cli, fh2, env):
    fake, _ = fh2
    cli("analyze", "--no-probe")
    assert last_report(env, "analysis")["estimate"]["rates"]["download_measured"] is False   # nada foi baixado
    assert not any(p.suffix == ".jpg" for p in env.root.rglob("*"))
    r = cli("measure")
    assert last_report(env, "analysis")["estimate"]["rates"]["download_measured"] is True
    assert "Estimativa de tempo" in r.output and not any(p.suffix == ".jpg" for p in env.root.rglob("*"))
    assert fake.mutations("cloud") == []


# ---------------------------------------------------------------------------------------------- 11) MODELOS (experimental)
def test_modelos_experimental_recria_a_pasta_no_op_e_nao_duplica_ao_repetir(cli, fh2, env):
    fake, _ = fh2
    cli("analyze")
    cli("download")
    cli("upload", "--yes", "--experimental", "--groups", "models")
    assert [f["name"] for f in fake.op_model_folders] == ["Pasta Modelos"]
    folder_id = fake.op_model_folders[0]["id"]
    by_name = {m["name"]: m for m in fake.op_models}
    assert len(fake.op_models) == 4, rows(env, "SELECT up_error FROM items WHERE kind='model'")  # 901, 902, 903 e 904
    assert by_name["Modelo so na biblioteca"]["parent_id"] == folder_id              # hierarquia preservada
    assert "parent_id" not in by_name["Modelo 1"]                                    # o que estava na raiz continua na raiz
    cli("upload", "--yes", "--experimental", "--groups", "models")
    assert len(fake.op_models) == 4 and len(fake.op_model_folders) == 1              # repetir não duplica


# ---------------------------------------------------------------------------------------------- 12) MAPA (experimental)
def test_mapa_envia_ponto_linha_poligono_e_circulo_e_declara_so_o_tipo_sem_equivalente(cli, fh2, env, monkeypatch):
    fake, _ = fh2
    cli("analyze")
    cli("download", "--groups", "tasks")                                             # exporta os JSONs (anotações incluídas)
    cli("upload", "--yes", "--experimental", "--groups", "map")
    posted = [e for e in fake.log if e[0] == "op" and e[1] == "POST" and e[2].endswith("/elements")]
    assert len(posted) == 4                                                          # 2 pontos, 1 linha e 1 polígono; o tipo 5 não
    assert sorted(e["resource"]["type"] for e in fake.op_elements) == [0, 0, 1, 2]   # padrão é identidade (medido no OP real)
    note = rows(env, "SELECT dest_id FROM items WHERE kind='map_groups'")[0]["dest_id"]
    assert "4 elementos" in note and "tipo 5 x1" in note and "ELEMENT_TYPE_MAP" in note


def test_verify_compara_altitude_das_anotacoes_sem_corrigir_nem_reenviar(cli, fh2, env):
    fake, _ = fh2
    cli("analyze")
    cli("download", "--groups", "tasks")
    cli("upload", "--yes", "--experimental", "--groups", "map")
    # o migrador preserva Z e clampToGround no payload (a divergência, se houver, nasce no OP)
    sent = {e["name"]: e["resource"]["content"] for e in fake.op_elements}
    assert sent["P1"]["geometry"]["coordinates"] == [-10.1, -20.0, 64.0] and sent["P1"]["properties"]["clampToGround"] is True
    assert sent["P2"]["geometry"]["coordinates"][2] == 112.5 and sent["P2"]["properties"]["clampToGround"] is False
    posts_antes = len(fake.mutations("op"))

    def el(i, name, t, content):
        return {"id": f"oe{i}", "name": name, "resource": {"type": t, "content": content}}
    fake.op_readback = [{"id": "og1", "name": "Torres", "elements": [
        el(1, "P1", 0, geo("Point", [-10.1, -20.0, 57.0], True)),   # preso ao terreno: Z mudou
        el(2, "L1", 1, sent["L1"]),                                  # sem Z na origem
        el(3, "P2", 0, sent["P2"]),                                  # Z preservado
        el(99, "Criado no OP", 0, sent["P2"])]}]                     # sem origem; e4 (Poly) sumiu

    cli("verify", "--check-dest", "--no-check-source")
    an = next(iter(last_report(env, "verify")["verify"]["destino"].values()))["anotacoes"]
    c = an["contagens"]
    assert (c["divergente"], c["igual"], c["sem_z"], c["sem_par_no_op"], c["sem_registro_no_estado"]) == (1, 1, 1, 1, 1)
    assert an["ok"] is False and an["desvio_de_altitude_m_arredondado_(n)"] == {"-7": 1} and an["desvio_dominante_m"] == -7
    assert an["camadas_com_falta"] == {"Torres": {"origem": 5, "no_op": 3}}
    assert an["elementos_no_op_sem_origem_(informativo)"] == 1 and an["exemplos"]["sem_par"] == ["Torres / Poly"]
    import csv
    rows_csv = {r["nome"]: r for r in csv.DictReader(open(an["csv"], encoding="utf-8-sig"))}
    assert rows_csv["P1"]["situacao"] == "divergente" and float(rows_csv["P1"]["dif_op_menos_origem_m"]) == -7.0
    assert rows_csv["P1"]["clamp_to_ground"] == "True" and rows_csv["P1"]["id_op"] == "oe1"
    assert rows_csv["P2"]["situacao"] == "igual" and rows_csv["L1"]["situacao"] == "sem_z_ou_vertices_diferentes"
    assert len(fake.mutations("op")) == posts_antes                                  # verificação não escreveu nada


def test_mapa_com_element_type_map_troca_o_tipo_e_inclui_o_que_antes_era_ignorado(cli, fh2, env, monkeypatch):
    fake, _ = fh2
    monkeypatch.setenv("ELEMENT_TYPE_MAP", "1=3;5=6")
    cli("analyze")
    cli("download", "--groups", "tasks")                                             # exporta os JSONs (anotações incluídas)
    cli("upload", "--yes", "--experimental", "--groups", "map")
    posted = [e for e in fake.log if e[0] == "op" and e[1] == "POST" and e[2].endswith("/elements")]
    assert len(posted) == 5
    assert sorted(e["resource"]["type"] for e in fake.op_elements) == [0, 0, 2, 3, 6]
    assert "ignorados" not in rows(env, "SELECT dest_id FROM items WHERE kind='map_groups'")[0]["dest_id"]


# ---------------------------------------------------------------------------------------------- 13) RECONCILIAÇÃO
def test_pasta_que_o_servidor_nao_devolve_inteira_e_completada_pela_listagem_plana(cli, fh2, env):
    fake, _ = fh2
    fake.cripple_folder = fake.files[min(fake.files)]["parent"]                    # uma pasta com arquivos
    cli("analyze")
    assert kinds(env)["media_file"] == 30 and kinds(env)["media_folder"] == 3        # nada ficou de fora
    kv = {r["k"]: r["v"] for r in rows(env, "SELECT k, v FROM kv WHERE k LIKE 'media_%'")}
    assert any(k.startswith("media_incomplete:") and v == "[]" for k, v in kv.items())  # e nada é apontado como faltante


# ---------------------------------------------------------------------------------------------- 6) EXCLUSÃO DE PASTAS
def test_exclusao_de_pastas_vale_em_todas_as_fases_e_e_reversivel(cli, fh2, env):
    fake, _ = fh2
    r = cli("analyze", "--exclude", "raiz/sub*")          # sem diferenciar caixa; * cobre Sub e o homônimo Sub~id
    assert "Exclusões ativas" in r.output
    st = rows(env, "SELECT kind, dl_status, up_status, COUNT(*) n FROM items WHERE kind IN ('media_file','media_folder') "
                   "GROUP BY kind, dl_status, up_status")
    assert {(x["kind"], x["dl_status"]): x["n"] for x in st} == {
        ("media_file", "pending"): 10, ("media_file", "excluded"): 20, ("media_folder", "pending"): 1, ("media_folder", "excluded"): 2}
    est = last_report(env, "analysis")["estimate"]
    assert est["download"]["files"] == 10 + 3 + rows(env, "SELECT COUNT(*) n FROM items WHERE kind IN "
                                                      "('model','offline_map','flight_areas_file','track')")[0]["n"]

    cli("download", "--exclude", "raiz/sub*")
    cli("upload", "--yes", "--exclude", "raiz/sub*")
    assert len(fake.op_files) == 10 and len(fake.op_folders) == 1                    # só o que não foi excluído
    assert len(list(env.download_dir.rglob("*.jpg"))) == 10                          # nada das pastas excluídas no disco
    assert "Excluídos" in cli("status", "--exclude", "raiz/sub*").output

    # sem a regra, o que ficou de fora volta para a fila e a migração se completa sem duplicar o que já foi
    r = cli("status")
    assert "voltaram para a fila" in r.output
    cli("download")
    cli("upload", "--yes")
    assert len(fake.op_files) == 30 and len(fake.op_folders) == 3
    assert len({f["object_key"] for f in fake.op_files}) == 30
    assert fake.mutations("cloud") == []
    assert_no_secret_anywhere(env)


def test_exclusao_pela_variavel_exclude_tambem_vale_no_streaming(cli, fh2, env, monkeypatch):
    fake, _ = fh2
    monkeypatch.setenv("EXCLUDE", "RAIZ/Sub;RAIZ/Sub~*")
    cli("analyze", "--no-probe")
    cli("stream", "--yes")
    assert len(fake.op_files) == 10 and len(fake.op_folders) == 1
    assert rows(env, "SELECT COUNT(*) n FROM items WHERE kind='media_file' AND dl_status='excluded'")[0]["n"] == 20


def test_mapa_e_idempotente_repetir_ou_retomar_apos_falha_nao_recria_nada(cli, fh2, env):
    fake, _ = fh2
    cli("analyze")
    cli("download", "--groups", "tasks")
    fake.op_fail_elements_after = 2                                                  # o OP cai no 3º elemento
    cli("upload", "--yes", "--experimental", "--groups", "map")
    assert len(fake.op_elements) == 2 and len(fake.op_groups) == 1
    assert rows(env, "SELECT up_status FROM items WHERE kind='map_groups'")[0]["up_status"] == "failed"

    fake.op_fail_elements_after = None                                               # OP volta: retoma de onde parou
    cli("upload", "--yes", "--experimental", "--groups", "map", "--retry-failed")
    assert len(fake.op_elements) == 4 and len(fake.op_groups) == 1                   # só o que faltava; camada não recriada
    note = rows(env, "SELECT dest_id FROM items WHERE kind='map_groups'")[0]["dest_id"]
    assert "4 elementos (2 já enviados antes)" in note

    # repetir de novo (estado resetado à força, como após perder o status do item) também não recria
    s = State(env.state_db)
    s._db.execute("UPDATE items SET up_status='pending' WHERE kind='map_groups'")
    s.close()
    cli("upload", "--yes", "--experimental", "--groups", "map")
    assert len(fake.op_elements) == 4 and len(fake.op_groups) == 1
    assert fake.mutations("cloud") == []
    assert_no_secret_anywhere(env)


# ---------------------------------------------------------------------------------------------- 7) VOOS EM FORMATOS ABERTOS
def test_voos_sao_exportados_em_csv_geojson_kml_e_gpx_sem_rede(cli, fh2, env):
    import csv
    import xml.etree.ElementTree as ET

    fake, _ = fh2
    cli("analyze")
    r = cli("download", "--groups", "tasks")
    assert "Voos exportados" in r.output
    flights = next(env.download_dir.iterdir()) / "flights"

    tasks = list(csv.DictReader((flights / "tasks.csv").open(encoding="utf-8")))
    assert len(tasks) == 3 and sum(1 for t in tasks if t["track_points"]) == 2        # a 3ª tarefa não tem trilha na DJI
    assert rows(env, "SELECT COUNT(*) n FROM items WHERE kind='track' AND dl_status!='done'")[0]["n"] == 0   # sem trilha não é falha
    com = next(t for t in tasks if t["track_points"])
    assert com["track_points"] == "3" and com["track_distance_m"] == "25" and com["uuid"] and com["begin_at"]

    gj = json.loads((flights / "flights.geojson").read_text(encoding="utf-8"))
    assert len(gj["features"]) == 2
    f0 = gj["features"][0]
    assert f0["geometry"]["type"] == "LineString" and len(f0["geometry"]["coordinates"]) == 3
    assert f0["geometry"]["coordinates"][0] == [-10.2, -20.1, 10.5]                     # [lon, lat, altura]
    assert f0["properties"]["start"].endswith("Z") and f0["properties"]["uuid"]

    ns = {"k": "http://www.opengis.net/kml/2.2", "g": "http://www.topografix.com/GPX/1/1"}
    assert len(ET.parse(flights / "flights.kml").getroot().findall(".//k:Placemark", ns)) == 2
    gpx = sorted((flights / "gpx").glob("*.gpx"))
    assert len(gpx) == 2
    pts = ET.parse(gpx[0]).getroot().findall(".//g:trkpt", ns)
    assert len(pts) == 3 and pts[0].find("g:time", ns).text.endswith("Z") and pts[0].find("g:ele", ns).text == "10.5"

    # comando offline: regenera sem tocar na Cloud
    n_cloud = len(fake.log)
    cli("export-flights")
    assert len(fake.log) == n_cloud and fake.mutations("cloud") == []
    assert_no_secret_anywhere(env)


# ---------------------------------------------------------------------------------------------- 8) ÁRVORE NO DESTINO
def test_verificacao_da_arvore_no_op_confere_pastas_arquivos_e_bytes_e_aponta_divergencias(cli, fh2, env):
    fake, _ = fh2
    cli("analyze")
    cli("download")
    cli("upload", "--yes")

    cli("verify", "--check-dest", "--no-check-source")
    arv = next(iter(last_report(env, "verify")["verify"]["destino"].values()))["arvore"]
    assert arv["ok"] is True and arv["pastas_esperadas"] == 3 and arv["arquivos_enviados"] == 30
    assert arv["pastas_ausentes"] == arv["pastas_com_arquivos_faltando"] == arv["listagens_incompletas"] == 0

    # estraga o OP de três jeitos: some um arquivo, some uma pasta, e um arquivo ganha bytes errados
    gone = fake.op_files.pop(0)
    fake.op_folders.pop()
    victim = next(x for x in fake.op_files if x["parent_id"] == fake.op_files[-1]["parent_id"])
    fake.s3[victim["object_key"]] = fake.s3[victim["object_key"]] + b"x"
    cli("verify", "--check-dest", "--no-check-source")
    arv = next(iter(last_report(env, "verify")["verify"]["destino"].values()))["arvore"]
    assert arv["ok"] is False
    assert arv["pastas_ausentes"] == 1
    assert arv["pastas_com_arquivos_faltando"] >= 1 or arv["pastas_com_bytes_diferentes"] >= 1
    assert gone["name"]                                                              # o arquivo removido era real
    assert fake.mutations("cloud") == []
    n_op_writes = len(fake.mutations("op"))
    cli("verify", "--check-dest", "--no-check-source")
    assert len(fake.mutations("op")) == n_op_writes                                  # verificar nunca escreve no OP


# ---------------------------------------------------------------------------------------------- 17) ROTAS: HIERARQUIA E NOMES
def test_rotas_mantem_as_pastas_da_cloud_e_tratam_nome_recusado_pelo_op(cli, fh2, env):
    """O OP recusa (code 214003) nome com '_' e nome repetido na biblioteca de rotas inteira, mesmo em outra pasta."""
    fake, _ = fh2
    fake.op_waylines.append({"uuid": "ja-existia", "name": "Rota A"})          # nome já ocupado no OP
    cli("analyze")
    cli("download")
    cli("upload", "--yes", "--groups", "waylines")
    pastas = {p["id"]: p for p in fake.op_wl_folders}

    def caminho(pid):
        return "" if pid not in pastas else (caminho(pastas[pid]["parent_id"]) + "/" if pastas[pid]["parent_id"] else "") + pastas[pid]["name"]

    por_nome = {w["name"]: w for w in fake.op_waylines if w["uuid"] != "ja-existia"}
    assert set(por_nome) == {"Rota A (2)", "Mapeamento B", "Mapeamento-C"}, set(por_nome)   # repetido ganha sufixo; '_' vira '-'
    assert caminho(por_nome["Rota A (2)"]["parent_id"]) == "Default Folder/SETOR/Torres"
    assert caminho(por_nome["Mapeamento B"]["parent_id"]) == "Default Folder/SETOR"
    assert "parent_id" not in por_nome["Mapeamento-C"]                                         # sem pasta na Cloud: padrão do OP
    assert sorted(p["name"] for p in fake.op_wl_folders if p["id"] != "odef") == ["SETOR", "Torres"]  # a padrão é reaproveitada
    antes = (len(fake.op_wl_folders), len(fake.op_waylines))
    cli("upload", "--yes", "--groups", "waylines")
    assert (len(fake.op_wl_folders), len(fake.op_waylines)) == antes                           # repetir não duplica nada


# ---------------------------------------------------------------------------------------------- 18) MODELOS: PASTA E EXTENSÃO
def test_modelos_reaproveitam_pasta_que_o_op_ja_tem_e_o_tiff_nao_vai_como_zip(cli, fh2, env):
    fake, _ = fh2
    fake.op_model_folders.append({"id": 77, "name": "Pasta Modelos", "parent_id": 0})   # o OP já traz uma pasta com esse nome
    cli("analyze")
    cli("download")
    cli("upload", "--yes", "--experimental", "--groups", "models")
    assert [f["name"] for f in fake.op_model_folders] == ["Pasta Modelos"]              # reaproveitou, não duplicou (217001)
    assert any(m.get("parent_id") == 77 for m in fake.op_models)
    tiff = [m for m in fake.op_models if m["name"] == "Modelo 2"][0]
    assert tiff["object_key"].endswith(".tif") and fake.s3[tiff["object_key"]].startswith(b"II*")   # extensão pelo conteúdo
    assert rows(env, "SELECT local_path FROM items WHERE kind='model' AND source_id='902'")[0]["local_path"].endswith(".tif")


# ---------------------------------------------------------------------------------------------- 19) MAPA: CAMADAS DE SISTEMA
def test_mapa_usa_a_camada_de_sistema_que_o_op_ja_tem_em_vez_de_criar_outra(cli, fh2, env):
    fake, _ = fh2
    fake.map_system_layer = True
    fake.op_system_layers = [{"id": "os7", "name": "dji_app", "type": 7, "pid": ""}]
    cli("analyze")
    cli("download", "--groups", "tasks")
    cli("upload", "--yes", "--experimental", "--groups", "map")
    assert [g["name"] for g in fake.op_groups] == ["Torres"]                           # nada de 'dji_app' nem da camada vazia de terceiros
    para_sistema = [e for e in fake.log if e[0] == "op" and e[1] == "POST" and e[2].endswith("/element-groups/os7/elements")]
    assert len(para_sistema) == 1                                                    # o elemento da camada de sistema caiu na do OP
    assert len(fake.op_elements) == 5


# ---------------------------------------------------------------------------------------------- 20) SÓ A ESTRUTURA DE PASTAS
def test_folders_cria_so_a_estrutura_organizada_sem_enviar_arquivo_e_sem_duplicar(cli, fh2, env):
    fake, _ = fh2
    cli("analyze")
    seco = cli("folders", "--dry-run")
    assert "RAIZ" in seco.output and fake.op_folders == [] and fake.op_files == []          # dry-run não escreve nada
    cli("folders", "--max-depth", "1", "--yes")
    assert [f["name"] for f in fake.op_folders] == ["RAIZ"]                                  # só o nível pedido
    cli("folders", "--yes", "--skip", "^zzz$")
    assert sorted(f["name"] for f in fake.op_folders) == ["RAIZ", "Sub", "Sub (2)"]          # irmãs homônimas ganham nome único
    assert fake.op_files == []                                                               # nenhum arquivo foi enviado
    assert all(r["up_status"] == "pending" for r in rows(env, "SELECT up_status FROM items WHERE kind='media_file'"))
    antes = len(fake.mutations("op"))
    cli("folders", "--yes")
    assert len(fake.mutations("op")) == antes                                                # repetir não recria nada


def test_folders_deixa_de_fora_o_que_a_cloud_gera_sozinha(cli, fh2, env):
    fake, _ = fh2
    cli("analyze")
    cli("folders", "--yes", "--skip", "^Sub")                                                # regra extra do usuário
    assert [f["name"] for f in fake.op_folders] == ["RAIZ"]
    from fh2mig.structure import is_structure
    assert is_structure("01.TORRES/01.SETOR/AREA-7")
    assert not is_structure("01.TORRES/01.SETOR/AREA-7/AREA 7 - TODAS 2026-09-16 08_28_24 (UTC-03)")   # nível 4
    assert not is_structure("01.TORRES/01.SETOR/AutoRecord") and not is_structure("D-SETOR-L-FLY-TO-2026-11-09 11_13_44 (UTC-03)")
    assert not is_structure("Record") and not is_structure("ZipRecord/LOTE-01")
