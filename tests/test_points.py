"""Importador de pontos por CSV, pela CLI e contra o servidor falso."""
from __future__ import annotations

import pytest

CSV = ("name,lat,lon,alt,layer,color\n"
       "T-1,-20.0,-10.0,,Ativos/Torres,#FF0000\n"
       "T-2,-20.1,-10.1,55.5,Ativos/Torres,\n"
       "T-3,-20.2,-10.2,,,\n"
       "P1,-20.0,-10.1,,,\n"            # já existe na Cloud
       "t-1,-20.0,-10.0,,,\n"           # repetido (sem diferenciar caixa)
       "T-4,,,,,\n"                     # sem coordenada
       "T-5,abc,-10.0,,,\n"             # número inválido
       "T-6,-95,-10.0,,,\n")            # fora do intervalo


@pytest.fixture
def csv_file(tmp_path):
    p = tmp_path / "pontos.csv"
    p.write_text(CSV, encoding="utf-8")
    return p


def _layers(fake):
    """Camadas criadas no OP como o GET devolveria, com os elementos dentro."""
    where = [e[2].split("/")[-2] for e in fake.log if e[0] == "op" and e[1] == "POST" and e[2].endswith("/elements")]
    return [{"id": f"og{i}", "name": g["name"], "pid": g.get("pid"),
             "elements": [{"id": f"oe{n}", "name": e["name"]} for n, (e, w) in enumerate(zip(fake.op_elements, where), 1) if w == f"og{i}"]}
            for i, g in enumerate(fake.op_groups, 1)]


def test_dry_run_mostra_o_plano_e_nao_acessa_o_op(cli, fh2, csv_file):
    fake, _ = fh2
    cli("analyze")
    r = cli("points", "-p", "Area Teste", "--csv", str(csv_file), "--dry-run")
    assert "pontos no plano: 3" in r.output
    for why in ("já existe na Cloud", "nome repetido no CSV", "coordenada ausente ou inválida", "número inválido"):
        assert why in " ".join(r.output.split())
    assert not [e for e in fake.log if e[0] == "op"]


def test_envia_nas_camadas_sem_duplicar_e_sem_confirmacao_nao_escreve(cli, fh2, csv_file):
    fake, _ = fh2
    cli("analyze")
    args = ("points", "-p", "Area Teste", "--csv", str(csv_file))
    cli(*args, input="n\n")
    assert not fake.mutations("op")
    cli(*args, "--yes")
    assert [(g["name"], g.get("pid")) for g in fake.op_groups] == [("Ativos", None), ("Torres", "og1"), ("Pontos", None)]
    by_name = {e["name"]: e["resource"]["content"] for e in fake.op_elements}
    assert sorted(by_name) == ["T-1", "T-2", "T-3"]
    assert by_name["T-1"]["geometry"]["coordinates"] == [-10.0, -20.0, 0] and by_name["T-1"]["properties"]["clampToGround"] is True
    assert by_name["T-2"]["geometry"]["coordinates"][2] == 55.5 and by_name["T-2"]["properties"]["clampToGround"] is False
    antes = len(fake.mutations("op"))
    assert "ja_existiam: 3" in cli(*args, "--yes").output                              # pelo estado
    fake.op_readback = _layers(fake)
    assert "ja_existiam: 3" in cli(*args, "--batch", "outro", "--yes").output          # pelo nome no OP
    assert len(fake.mutations("op")) == antes


def test_falha_no_meio_e_informada_e_a_repeticao_completa(cli, fh2, csv_file):
    fake, _ = fh2
    cli("analyze")
    args = ("points", "-p", "Area Teste", "--csv", str(csv_file), "--yes")
    fake.op_fail_elements_after = 1
    r = cli(*args, ok=False)
    assert r.exit_code == 1 and "falhas: 2" in r.output and "T-2" in r.output
    fake.op_fail_elements_after = None
    assert "enviados: 2" in cli(*args).output
    assert sorted(e["name"] for e in fake.op_elements) == ["T-1", "T-2", "T-3"]


def test_relocate_move_so_o_que_o_lote_criou(cli, fh2, tmp_path, csv_file):
    fake, _ = fh2
    cli("analyze")
    cli("points", "-p", "Area Teste", "--csv", str(csv_file), "--yes")
    fake.op_readback = _layers(fake)
    fake.op_readback[0]["elements"].append({"id": "alheio", "name": "T-9"})            # criado à mão no OP
    novo = tmp_path / "novo.csv"
    novo.write_text("ID;LATITUDE;LONGITUDE;GRUPO\nT-3;-20,2;-10,2;Ativos/Torres\nT-1;-20,0;-10,0;Ativos/Torres\nT-9;-20,0;-10,0;Ativos/Torres\n",
                    encoding="utf-8")
    r = cli("points", "-p", "Area Teste", "--csv", str(novo), "--columns", "name=ID,lat=LATITUDE,lon=LONGITUDE,layer=GRUPO", "--relocate", "--yes")
    assert fake.op_moves == [{"target_layer_id": "og2", "element_ids": ["oe3"]}]
    assert "movidos: 1" in r.output and "ja_no_lugar: 1" in r.output and "sem_registro_ou_ausente_no_op: 1" in r.output


def test_csv_sem_coluna_obrigatoria_da_erro_claro(cli, fh2, tmp_path):
    cli("analyze")
    p = tmp_path / "ruim.csv"
    p.write_text("nome,lat\nA,1\n", encoding="utf-8")
    r = cli("points", "-p", "Area Teste", "--csv", str(p), "--dry-run", ok=False)
    assert r.exit_code != 0 and "--columns" in r.output
