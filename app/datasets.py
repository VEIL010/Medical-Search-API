"""Immutable enrolled vector snapshots; raw records and transformers never enter this store."""
from __future__ import annotations

import json
import os
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .errors import ApiError
from .store import NORM_TOLERANCE

FiniteNumber = Annotated[float, Field(strict=True, allow_inf_nan=False)]
Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$", strict=True)]
RecordId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$", strict=True)]
# 등록본이 따르는 의료 속성 스키마 (예: heart 13개, diabetes 15개). 모드마다 활성 등록본을 따로 둔다.
Mode = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$", strict=True)]
DEFAULT_MODE = "heart"


class SnapshotRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset_id: str = Field(strict=True, min_length=36, max_length=36)
    transformer_hash: Hash
    scheme: str = Field(strict=True, max_length=32)

    @field_validator("dataset_id")
    @classmethod
    def valid_uuid(cls, value: str) -> str:
        if str(uuid.UUID(value)) != value:
            raise ValueError("Expected canonical UUID")
        return value


class DatasetRequest(SnapshotRef):
    name: str = Field(strict=True, min_length=1, max_length=80)
    mode: Mode = DEFAULT_MODE
    dimension: int = Field(strict=True, ge=1, le=128)
    records: int = Field(strict=True, ge=1, le=2000)
    ids: list[RecordId] = Field(min_length=1, max_length=2000)
    vectors: list[Annotated[list[FiniteNumber], Field(min_length=1, max_length=128)]] = Field(
        min_length=1, max_length=2000
    )

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("Invalid dataset name")
        return value


@dataclass(frozen=True)
class Snapshot:
    manifest: dict
    ids: tuple[str, ...]
    vectors: np.ndarray


def validate_vectors(vectors, records: int, dimension: int) -> np.ndarray:
    try:
        matrix = np.asarray(vectors, dtype=np.float64)
    except (TypeError, ValueError):
        raise ApiError(422, "invalid_vectors", "벡터 배열의 형식이 올바르지 않습니다.") from None
    if matrix.shape != (records, dimension) or not np.all(np.isfinite(matrix)):
        raise ApiError(422, "invalid_vectors", "벡터 개수와 차원을 확인해 주세요.")
    if np.any(np.abs(np.linalg.norm(matrix, axis=1) - 1.0) > NORM_TOLERANCE):
        raise ApiError(422, "invalid_vectors", "모든 벡터는 L2 정규화되어 있어야 합니다.")
    matrix.setflags(write=False)
    return matrix


def atomic_json(path: Path, value: dict) -> None:
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("x", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


class SnapshotStore:
    """모드(heart · diabetes …)마다 활성 등록본을 하나씩 둔다.

    active.json 은 {"modes": {"heart": "<id>", "diabetes": "<id>"}}. 예전 형식
    {"dataset_id": "<id>"} 은 그 등록본의 mode(없으면 heart)로 읽는다.
    """

    def __init__(self, root: Path):
        self.root = root
        self.lock = threading.Lock()
        self.active: dict[str, Snapshot] = {}
        self._restore()

    def _load(self, dataset_id: str) -> Snapshot:
        if str(uuid.UUID(dataset_id)) != dataset_id:
            raise ValueError("Invalid pointer")
        data = json.loads((self.root / "snapshots" / f"{dataset_id}.json").read_text(encoding="utf-8"))
        manifest = data["manifest"]
        body = DatasetRequest.model_validate({
            **{key: manifest[key] for key in DatasetRequest.model_fields
               if key not in ("ids", "vectors") and key in manifest},
            "ids": data["ids"], "vectors": data["vectors"],
        })
        if (body.dataset_id != dataset_id or body.scheme != "plaintext"
                or len(body.ids) != body.records or len(set(body.ids)) != body.records):
            raise ValueError("Inconsistent snapshot")
        matrix = validate_vectors(body.vectors, body.records, body.dimension)
        return Snapshot({**manifest, "mode": body.mode}, tuple(body.ids), matrix)

    def _restore(self) -> None:
        pointer = self.root / "active.json"
        if not pointer.exists():
            return
        # Local files are trusted outputs, but still validate references and vectors.
        try:
            data = json.loads(pointer.read_text(encoding="utf-8"))
            ids = list(data["modes"].values()) if "modes" in data else [data["dataset_id"]]
            for dataset_id in ids:
                snapshot = self._load(dataset_id)
                self.active[snapshot.manifest["mode"]] = snapshot
            if "modes" in data and any(self.active.get(mode) is None or self.active[mode].manifest["dataset_id"] != dataset_id
                                       for mode, dataset_id in data["modes"].items()):
                raise ValueError("Mode pointer mismatch")
        except (OSError, ValueError, KeyError, TypeError, AttributeError, ApiError) as exc:
            raise RuntimeError("로컬 등록본을 읽지 못했습니다. 서버 저장 폴더를 확인하세요.") from exc

    def register(self, body: DatasetRequest) -> dict:
        if body.scheme != "plaintext":
            raise ApiError(501, "encryption_not_connected", "암호화 코어가 아직 연결되지 않았습니다.")
        if len(body.ids) != body.records or len(set(body.ids)) != body.records:
            raise ApiError(422, "invalid_ids", "기록 ID는 벡터 수와 같고 서로 달라야 합니다.")
        matrix = validate_vectors(body.vectors, body.records, body.dimension)
        manifest = {
            "dataset_id": body.dataset_id, "name": body.name, "mode": body.mode, "records": body.records,
            "dimension": body.dimension, "scheme": "plaintext", "transformer_hash": body.transformer_hash,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        snapshot = Snapshot(manifest, tuple(body.ids), matrix)
        with self.lock:
            path = self.root / "snapshots" / f"{body.dataset_id}.json"
            if path.exists():
                raise ApiError(409, "dataset_exists", "이미 등록된 데이터셋 버전입니다.")
            pointers = {mode: item.manifest["dataset_id"] for mode, item in self.active.items()}
            pointers[body.mode] = body.dataset_id
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_json(path, {"manifest": manifest, "ids": body.ids, "vectors": body.vectors})
                atomic_json(self.root / "active.json", {"modes": pointers})
            except OSError:
                # An unactivated immutable snapshot may remain. Never alter the old pointer/state.
                raise ApiError(500, "storage_failed", "등록본을 저장하지 못했습니다. 기존 등록본을 유지합니다.") from None
            # 같은 모드의 이전 등록본만 비활성으로 바뀐다. 다른 모드의 등록본은 그대로다.
            self.active = {**self.active, body.mode: snapshot}
        return manifest.copy()

    def current(self, mode: str = DEFAULT_MODE) -> Snapshot | None:
        with self.lock:
            return self.active.get(mode)

    def find(self, dataset_id: str) -> Snapshot | None:
        """활성 등록본 가운데 이 ID 를 가진 것 (모드와 상관없이)."""
        with self.lock:
            return next((item for item in self.active.values() if item.manifest["dataset_id"] == dataset_id), None)

    def actives(self) -> dict[str, dict]:
        with self.lock:
            return {mode: item.manifest.copy() for mode, item in sorted(self.active.items())}
