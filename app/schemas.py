"""요청·응답 모양."""
from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator

# 등록 벡터 차원과 정확히 같은지는 적재된 DB 를 아는 라우트에서 확인한다. 여기서는 상한만 둔다.
MAX_VECTOR_LENGTH = 4096

FiniteFloat = Annotated[float, Field(strict=True, allow_inf_nan=False)]
DatasetId = Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")]
TransformerHash = Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{64}$")]
DatasetName = Annotated[str, Field(strict=True, pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")]


class PlaintextQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scheme: Literal["plaintext"]
    vector: list[FiniteFloat] = Field(min_length=1, max_length=MAX_VECTOR_LENGTH)
    top_k: int = Field(default=5, ge=1)
    dataset_id: DatasetId | None = None
    transformer_hash: TransformerHash | None = None
    dataset: DatasetName | None = None
    """파일 기반 DB 이름 (예: heart, diabetes). 생략하면 기존처럼 활성 등록본 또는 기본 DB 를 검색한다."""

    @model_validator(mode="after")
    def require_ref_pair(self):
        if (self.dataset_id is None) != (self.transformer_hash is None):
            raise ValueError("dataset_id 와 transformer_hash 는 함께 지정해야 합니다.")
        if self.dataset is not None and self.dataset_id is not None:
            raise ValueError("dataset 과 dataset_id 는 함께 지정할 수 없습니다.")
        return self


class EncryptedQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scheme: Literal["ckks-hec3"]
    payload: str = Field(min_length=1, description="BlindMatchCore 가 만든 질의 암호문 (base64)")
    dataset: DatasetName | None = None


SearchRequest = Annotated[Union[PlaintextQuery, EncryptedQuery], Field(discriminator="scheme")]


class HitOut(BaseModel):
    rank: int
    record_id: str
    score: float


class PlaintextResult(BaseModel):
    scheme: Literal["plaintext"] = "plaintext"
    encrypted: Literal[False] = False
    dataset: str
    searched: int
    top_k: int
    results: list[HitOut]
    elapsed_ms: float
    dataset_id: str | None = None


class EncryptedResult(BaseModel):
    scheme: Literal["ckks-hec3"] = "ckks-hec3"
    encrypted: Literal[True] = True
    dataset: str
    searched: int
    encrypted_scores: str = Field(description="점수 암호문 (base64). 의료기관이 복호화한 뒤 Top-K 를 고른다")
    elapsed_ms: float
