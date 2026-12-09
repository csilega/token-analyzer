"""
Pydantic schemas: the API's executable contract.

These are deliberately separate from token_analyzer's internal dataclasses
(AnalysisResult, AnalysisError, TokenString) even though the fields
currently mirror them 1:1. The API's public shape and the library's
internal shape are allowed to diverge over time without either one
breaking the other.
"""

from typing import Literal

from pydantic import BaseModel, Field

from token_analyzer.registry import SUPPORTED_MODELS

# Upper bound on submitted text length, in characters: a cheap FIRST gate only.
#
# The real memory limit is the token budget (api/app/admission.py), because
# memory grows with tokens, and tokens per character ranges from ~0.13 to ~4.
# This cap exists because counting tokens means running encode(), whose cost
# grows with input size: without it, a huge body would be received, parsed and
# tokenized before it could be rejected.
#
# 100,000 chars: English (~0.25 tokens/char) is ~25k tokens per model, ~150k
# across all six -- the per-request token budget, so the two limits describe the
# same request. Dense text (~4 tokens/char) is rejected after counting, under a
# bounded reservation (measured: ~270 MiB peak). CI runs memory_worst_case.sh.
# (History: 512,000 chars OOM-killed the server; 10,000 was the stopgap.)
MAX_TEXT_LENGTH = 100_000
MAX_MODELS_PER_COMPARE = len(SUPPORTED_MODELS)


class AnalyzeRequest(BaseModel):
    text: str = Field(..., max_length=MAX_TEXT_LENGTH)
    model: str


class CompareRequest(BaseModel):
    text: str = Field(..., max_length=MAX_TEXT_LENGTH)
    models: list[str] = Field(..., max_length=MAX_MODELS_PER_COMPARE)


class TokenStringResponse(BaseModel):
    token_id: int
    text: str | None


class AnalyzeSuccessResponse(BaseModel):
    status: Literal["success"] = "success"
    model_name: str
    text: str
    token_count: int
    char_count: int
    tokens: list[TokenStringResponse]
    estimated_cost_usd: float | None


class AnalyzeErrorResponse(BaseModel):
    status: Literal["error"] = "error"
    model_name: str
    error: str


class UnsupportedModelErrorResponse(BaseModel):
    error: Literal["unsupported_model"]
    detail: str


class CompareResponse(BaseModel):
    results: dict[str, AnalyzeSuccessResponse | AnalyzeErrorResponse]


class TooManyTokensErrorResponse(BaseModel):
    error: Literal["too_many_tokens"] = "too_many_tokens"
    detail: str
    token_count_at_least: int
    limit: int


class ServerBusyErrorResponse(BaseModel):
    error: Literal["server_busy"] = "server_busy"
    detail: str
