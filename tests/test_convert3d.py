"""Conversão de modelos 3D (obj/ply/normal_ply -> 3D Tiles). Pula tudo se as dependências opcionais faltam."""
from __future__ import annotations

import io
import json
import struct
import zipfile
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
trimesh = pytest.importorskip("trimesh")
pytest.importorskip("pyproj")
Image = pytest.importorskip("PIL.Image")

from fh2mig import convert3d  # noqa: E402
from fh2mig.convert3d import ConvertError  # noqa: E402

METADATA = ('<?xml version="1.0" encoding="utf-8"?><ModelMetadata version="1"><SRS>EPSG:32729</SRS>'
            '<SRSOrigin>395000.0,7788000.0,40.0</SRSOrigin></ModelMetadata>')
GEO = {"cs_type": "LOCAL_ENU_CS", "offset": [0, 0, 0], "rvec": [0, 0, 0], "scale": 1.0,
       "ref_GPS": {"altitude": 100.0, "latitude": -20.0, "longitude": -10.0}}


def _jpg() -> bytes:
    b = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 200, 30)).save(b, "JPEG")
    return b.getvalue()


def _zip(path: Path, files: dict[str, bytes | str]) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        for n, d in files.items():
            z.writestr(n, d)
    return path


OBJ = ("mtllib q.mtl\nv 0 0 0\nv 10 0 0\nv 10 10 1\nv 0 10 1\nvt 0 0\nvt 1 0\nvt 1 1\nvt 0 1\nusemtl m\n"
       "f 1/1 2/2 3/3\nf 1/1 3/3 4/4\n")
MTL = "newmtl m\nKd 1 1 1\nmap_Kd q.jpg\n"


def obj_zip(tmp_path: Path) -> Path:
    return _zip(tmp_path / "SITE_obj.zip", {
        "terra_obj/BlockR/BlockR.obj": OBJ.replace("q.mtl", "BlockR.mtl"), "terra_obj/BlockR/BlockR.mtl": MTL.replace("q.jpg", "BlockR_0_0.jpg"),
        "terra_obj/BlockR/BlockR_0_0.jpg": _jpg(), "terra_obj/metadata.xml": METADATA, "AT/report/report.md": "x" * 1000})


def ply_mesh_zip(tmp_path: Path) -> Path:
    m = trimesh.Trimesh(vertices=[[0, 0, 0], [5, 0, 0], [5, 5, 1], [0, 5, 1]], faces=[[0, 1, 2], [0, 2, 3]], process=False)
    return _zip(tmp_path / "SITE_ply.zip", {"terra_ply/BlockR/BlockR.ply": m.export(file_type="ply"),
                                         "terra_ply/metadata.xml": METADATA, "AT/ROI_box.json": "{}"})


def cloud_zip(tmp_path: Path, n: int = 50) -> Path:
    pts = np.random.default_rng(1).uniform(-50, 50, (n, 3))
    pc = trimesh.PointCloud(pts, colors=np.tile([[200, 100, 50, 255]], (n, 1)))
    return _zip(tmp_path / "AREA_normal_ply.zip", {"model/download/terra_ply_with_normals/cloud.ply": pc.export(file_type="ply"),
                                                  "model/download/terra_ply_with_normals/sfm_geo_desc.json": json.dumps(GEO),
                                                  "model/download/AT/report/report.md": "x" * 500})


def tiles_zip(tmp_path: Path) -> Path:
    return _zip(tmp_path / "T_b3dm.zip", {"terra_b3dms/tileset.json": "{}", "terra_b3dms/BlockR/tileset.json": "{}"})


def test_classify_reconhece_cada_formato(tmp_path):
    assert convert3d.classify(obj_zip(tmp_path)) == "obj"
    assert convert3d.classify(ply_mesh_zip(tmp_path)) == "ply"
    assert convert3d.classify(cloud_zip(tmp_path)) == "normal_ply"
    assert convert3d.classify(tiles_zip(tmp_path)) == "3dtiles"
    assert convert3d.classify(_zip(tmp_path / "o.zip", {"model/download/terra_osgbs/Block.osgb": "x"})) == "osgb"
    tif = tmp_path / "a.tif"
    tif.write_bytes(b"II*\x00rest")
    assert convert3d.classify(tif) == "tif"
    assert convert3d.classify(tmp_path / "nao_existe.zip") == "desconhecido"


def _read(z: zipfile.ZipFile, name: str):
    return json.loads(z.read(name))


def _b3dm_glb(data: bytes) -> bytes:
    assert data[:4] == b"b3dm"
    _, total, ftj, ftb, btj, btb = struct.unpack("<IIIIII", data[4:28])
    assert total == len(data) and ftb == btj == btb == 0
    glb = data[28 + ftj:]
    assert glb[:4] == b"glTF"
    return glb


def test_obj_vira_b3dm_com_estrutura_do_terra_e_georreferenciada(tmp_path):
    src = obj_zip(tmp_path)
    info = convert3d.convert(src, tmp_path / "out.zip")
    assert info["kind_in"] == "obj" and info["kind_out"] == "b3dm" and info["blocks"] == 1 and info["vertices"] > 0
    assert -21 < info["lat"] < -19 and -11 < info["lon"] < -9
    with zipfile.ZipFile(tmp_path / "out.zip") as z:
        assert sorted(z.namelist()) == ["terra_b3dms/BlockR/BlockR.b3dm", "terra_b3dms/BlockR/tileset.json", "terra_b3dms/tileset.json"]
        assert not any(n.startswith("AT/") for n in z.namelist())  # o que é descartado está documentado
        top = _read(z, "terra_b3dms/tileset.json")
        assert top["asset"]["gltfUpAxis"] == "Z"
        assert top["root"]["children"][0]["content"]["uri"] == "BlockR/tileset.json"
        inner = _read(z, "terra_b3dms/BlockR/tileset.json")
        tf = inner["root"]["transform"]
        assert len(tf) == 16 and 6.3e6 < float(np.linalg.norm(tf[12:15])) < 6.4e6  # origem sobre a superfície da Terra
        assert inner["root"]["content"]["uri"] == "BlockR.b3dm"
        glb = _b3dm_glb(z.read("terra_b3dms/BlockR/BlockR.b3dm"))
        assert b"image/jpeg" in glb  # textura preservada


def test_ply_malha_e_nuvem_de_pontos(tmp_path):
    info = convert3d.convert(ply_mesh_zip(tmp_path), tmp_path / "p.zip")
    assert info["kind_out"] == "b3dm"
    info = convert3d.convert(cloud_zip(tmp_path), tmp_path / "c.zip")
    assert info["kind_out"] == "pnts" and info["points"] == 50 and info["colors"] is True and info["tiles"] == 1
    with zipfile.ZipFile(tmp_path / "c.zip") as z:
        data = z.read("terra_pnts/BlockR/cloud.pnts")
        assert data[:4] == b"pnts"
        _, total, ftj, ftb, _, _ = struct.unpack("<IIIIII", data[4:28])
        assert total == len(data)
        ft = json.loads(data[28:28 + ftj])
        assert ft["POINTS_LENGTH"] == 50 and "RGB" in ft
        assert ftb >= 50 * 15
        assert _read(z, "terra_pnts/BlockR/tileset.json")["root"]["transform"][15] == 1.0


def test_nuvem_grande_vira_varios_tiles_pnts(tmp_path, monkeypatch):
    monkeypatch.setattr(convert3d, "POINTS_PER_TILE", 100)
    info = convert3d.convert(cloud_zip(tmp_path, n=250), tmp_path / "c.zip")
    assert info["tiles"] == 3 and info["points"] == 250
    with zipfile.ZipFile(tmp_path / "c.zip") as z:
        root = _read(z, "terra_pnts/BlockR/tileset.json")["root"]
        assert root["refine"] == "ADD" and len(root["children"]) == 3
        total = sum(json.loads(z.read(f"terra_pnts/BlockR/cloud_{k}.pnts")[28:28 + struct.unpack("<I", z.read(f"terra_pnts/BlockR/cloud_{k}.pnts")[12:16])[0]])["POINTS_LENGTH"] for k in range(3))
        assert total == 250  # nenhum ponto perdido na divisão


def test_recusas_explicitas(tmp_path):
    with pytest.raises(ConvertError, match="osgb"):
        convert3d.convert(_zip(tmp_path / "o.zip", {"model/download/terra_osgbs/Block.osgb": "x"}), tmp_path / "x.zip")
    with pytest.raises(ConvertError, match="metadata"):
        convert3d.convert(_zip(tmp_path / "s.zip", {"terra_obj/BlockR/BlockR.obj": OBJ}), tmp_path / "x.zip")
    with pytest.raises(ConvertError, match="limite"):
        convert3d.convert(obj_zip(tmp_path), tmp_path / "x.zip", max_mib=0)
    with pytest.raises(ConvertError, match="não é convertível"):
        convert3d.convert(tiles_zip(tmp_path), tmp_path / "x.zip")
    assert not (tmp_path / "x.zip").exists() and not list(tmp_path.glob("*.part"))  # nada pela metade


def test_prepare_nao_mexe_no_que_ja_serve_e_reaproveita_o_convertido(tmp_path):
    t = tiles_zip(tmp_path)
    assert convert3d.prepare(t, tmp_path / "w") == (t, None)
    src = obj_zip(tmp_path)
    out, info = convert3d.prepare(src, tmp_path / "w")
    assert out.name == "SITE_obj.3dtiles.zip" and info["kind_out"] == "b3dm" and info["bytes_out"] > 0
    out2, info2 = convert3d.prepare(src, tmp_path / "w")
    assert out2 == out and info2["reaproveitado"] is True


def test_extracao_segura_contra_caminho_fora_do_diretorio(tmp_path):
    bad = _zip(tmp_path / "bad_obj.zip", {"terra_obj/metadata.xml": METADATA, "../../fora.txt": "x", "terra_obj/BlockR/BlockR.obj": OBJ})
    with pytest.raises(ConvertError, match="fora do diretório"):
        convert3d.convert(bad, tmp_path / "x.zip")
    assert not (tmp_path.parent / "fora.txt").exists()
