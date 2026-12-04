"""heart(기본) + diabetes(추가) 파일 DB 를 한 서버에서 함께 검색한다."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings, _paths  # noqa: E402
from app.engines import top_k_order  # noqa: E402
from app.main import create_app  # noqa: E402
from app.store import StoreError  # noqa: E402


def unit(rows: np.ndarray) -> np.ndarray:
    return rows / np.linalg.norm(rows, axis=-1, keepdims=True)


def write(folder: Path, name: str | None, vectors: np.ndarray, prefix: str) -> list[str]:
    folder.mkdir(parents=True, exist_ok=True)
    ids = [f"{prefix}{i:06d}" for i in range(1, len(vectors) + 1)]
    np.save(folder / "database.npy", vectors)
    (folder / "database_ids.csv").write_text("record_id\n" + "\n".join(ids) + "\n", encoding="utf-8")
    if name is not None:
        (folder / "metadata.json").write_text(json.dumps({"dataset": name}), encoding="utf-8")
    return ids


@pytest.fixture()
def two(tmp_path):
    rng = np.random.default_rng(3)
    heart = unit(rng.normal(size=(30, 32)))
    diabetes = unit(rng.normal(size=(9000, 64)))  # 8,192 슬롯 그룹 경계를 넘는 크기
    heart_ids = write(tmp_path / "heart", "heart", heart, "H")
    diabetes_ids = write(tmp_path / "diabetes", "diabetes", diabetes, "D")
    settings = Settings(data_dir=tmp_path / "heart", extra_data_dirs=(tmp_path / "diabetes",))
    with TestClient(create_app(settings)) as client:
        yield client, (heart, heart_ids), (diabetes, diabetes_ids)


def search(client, vector, **extra):
    return client.post("/v1/search", json={"scheme": "plaintext", "vector": [float(x) for x in vector], **extra})


def test_meta_lists_both_datasets(two):
    client, _, _ = two
    meta = client.get("/v1/meta").json()
    assert meta["dataset"] == {"name": "heart", "records": 30, "dimension": 32}
    assert meta["datasets"] == [
        {"name": "heart", "records": 30, "dimension": 32, "default": True},
        {"name": "diabetes", "records": 9000, "dimension": 64, "default": False},
    ]


def test_diabetes_search_by_name(two):
    client, _, (vectors, ids) = two
    q = unit(np.random.default_rng(9).normal(size=64))
    body = search(client, q, dataset="diabetes", top_k=5).json()
    expected = np.argsort(-(vectors @ q), kind="stable")[:5]
    assert body["dataset"] == "diabetes" and body["searched"] == 9000
    assert [r["record_id"] for r in body["results"]] == [ids[i] for i in expected]
    assert "dataset_id" not in body
    self_hit = search(client, vectors[8500], dataset="diabetes", top_k=1).json()["results"][0]
    assert self_hit["record_id"] == ids[8500] and self_hit["score"] == pytest.approx(1.0)


def test_default_search_is_unchanged(two):
    client, (vectors, ids), _ = two
    body = search(client, vectors[3], top_k=1).json()
    assert body["dataset"] == "heart" and body["results"][0]["record_id"] == ids[3]
    assert search(client, vectors[3], dataset="heart", top_k=1).json()["results"][0]["record_id"] == ids[3]


def test_dimension_and_name_errors(two):
    client, (heart, _), (diabetes, _) = two
    wrong_dim = search(client, heart[0], dataset="diabetes")
    assert wrong_dim.status_code == 422 and "64차원" in wrong_dim.json()["error"]["message"]
    assert search(client, diabetes[0]).status_code == 422  # 기본(heart)은 32차원
    missing = search(client, diabetes[0], dataset="cancer")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "dataset_not_found"
    assert search(client, diabetes[0], dataset="Diabetes!").status_code == 422
    both = search(client, diabetes[0], dataset="diabetes", dataset_id="fd86cd23-27be-43a1-8801-d798a36070ca",
                  transformer_hash="a" * 64)
    assert both.status_code == 422


def test_encrypted_search_with_dataset(two):
    client, _, _ = two
    assert client.post("/v1/search", json={"scheme": "ckks-hec3", "payload": "AA==", "dataset": "diabetes"}).status_code == 501
    assert client.post("/v1/search", json={"scheme": "ckks-hec3", "payload": "AA==", "dataset": "x"}).status_code == 404


def test_extra_dir_needs_unique_name(tmp_path):
    rng = np.random.default_rng(0)
    write(tmp_path / "a", "heart", unit(rng.normal(size=(3, 4))), "A")
    write(tmp_path / "b", "heart", unit(rng.normal(size=(3, 4))), "B")
    write(tmp_path / "c", None, unit(rng.normal(size=(3, 4))), "C")
    for extra in (tmp_path / "b", tmp_path / "c"):
        with pytest.raises(StoreError):
            with TestClient(create_app(Settings(data_dir=tmp_path / "a", extra_data_dirs=(extra,)))):
                pass


def test_top_k_order_matches_stable_sort_with_ties():
    rng = np.random.default_rng(5)
    for _ in range(200):
        scores = rng.integers(0, 6, size=int(rng.integers(1, 60))).astype(float)
        k = int(rng.integers(1, len(scores) + 2))
        assert top_k_order(scores, min(k, len(scores))).tolist() == np.argsort(-scores, kind="stable")[:k].tolist()


def test_paths_env_parsing():
    import os
    assert _paths("") == ()
    assert _paths(f"x{os.pathsep} y {os.pathsep}") == (Path("x"), Path("y"))
