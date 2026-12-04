"""모드(heart · diabetes)별 활성 등록본: 한 모드의 등록이 다른 모드의 등록본을 바꾸지 않는다."""
from __future__ import annotations

import json
import tempfile
import unittest
import uuid
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def body(mode=None, name="fixture", dimension=2):
    vectors = [[1.0, 0.0], [0.0, 1.0], [0.6, 0.8]] if dimension == 2 else [[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0], [0.0, 0.0, 1.0, 0.0]]
    data = {
        "dataset_id": str(uuid.uuid4()), "name": name, "scheme": "plaintext", "transformer_hash": "a" * 64,
        "dimension": dimension, "records": 3, "ids": ["R1", "R2", "R3"], "vectors": vectors,
    }
    if mode is not None:
        data["mode"] = mode
    return data


class DatasetModeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.settings = Settings(data_dir=self.root / "legacy", dataset_dir=self.root / "enrolled",
                                 api_key="search-token", enrollment_api_key="enroll-token")
        self.client = TestClient(create_app(self.settings), headers={"X-API-Key": "search-token"})
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp.cleanup()

    def register(self, data):
        response = self.client.post("/v1/datasets", json=data, headers={"X-API-Key": "enroll-token"})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["active"]

    def search(self, data, client=None):
        query = {key: data[key] for key in ("dataset_id", "transformer_hash", "scheme")}
        query.update(vector=[1.0] + [0.0] * (data["dimension"] - 1), top_k=3)
        return (client or self.client).post("/v1/search", json=query)

    def test_modes_keep_their_own_active_snapshot(self):
        heart = body(name="heart csv")          # mode 를 생략하면 heart
        diabetes = body("diabetes", "diabetes csv", dimension=4)
        self.assertEqual(self.register(heart)["mode"], "heart")
        self.assertEqual(self.register(diabetes)["mode"], "diabetes")
        meta = self.client.get("/v1/meta").json()
        self.assertEqual(set(meta["active_by_mode"]), {"heart", "diabetes"})
        self.assertEqual(meta["active_by_mode"]["diabetes"]["dimension"], 4)
        self.assertEqual(meta["active"]["dataset_id"], heart["dataset_id"])  # 예전 필드는 heart 등록본
        self.assertEqual(self.search(heart).status_code, 200)
        found = self.search(diabetes)
        self.assertEqual(found.status_code, 200, found.text)
        self.assertEqual(found.json()["dataset_id"], diabetes["dataset_id"])
        self.assertEqual(found.json()["dataset"], "diabetes csv")

        # 같은 모드를 다시 등록하면 그 모드만 바뀐다
        newer = body("diabetes", "diabetes v2", dimension=4)
        self.register(newer)
        self.assertEqual(self.search(diabetes).json()["error"]["code"], "dataset_changed")
        self.assertEqual(self.search(newer).status_code, 200)
        self.assertEqual(self.search(heart).status_code, 200)

        # 재시작해도 모드별 활성 등록본이 그대로
        pointer = json.loads((self.settings.dataset_dir / "active.json").read_text())
        self.assertEqual(pointer, {"modes": {"heart": heart["dataset_id"], "diabetes": newer["dataset_id"]}})
        with TestClient(create_app(self.settings), headers={"X-API-Key": "search-token"}) as client:
            actives = client.get("/v1/meta").json()["active_by_mode"]
            self.assertEqual({m: a["dataset_id"] for m, a in actives.items()},
                             {"heart": heart["dataset_id"], "diabetes": newer["dataset_id"]})
            self.assertEqual(self.search(newer, client).status_code, 200)

    def test_legacy_pointer_is_read_as_heart(self):
        heart = body()
        self.register(heart)
        (self.settings.dataset_dir / "active.json").write_text(json.dumps({"dataset_id": heart["dataset_id"]}))
        with TestClient(create_app(self.settings), headers={"X-API-Key": "search-token"}) as client:
            meta = client.get("/v1/meta").json()
            self.assertEqual(list(meta["active_by_mode"]), ["heart"])
            self.assertEqual(self.search(heart, client).status_code, 200)

    def test_invalid_mode_rejected(self):
        response = self.client.post("/v1/datasets", json=body("Bad Mode!"), headers={"X-API-Key": "enroll-token"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.client.get("/v1/meta").json()["active_by_mode"], {})


if __name__ == "__main__":
    unittest.main()
