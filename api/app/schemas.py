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

# Upper bound on submitted text length, in characters. STOPGAP -- see below.
#
# Memory, not CPU, is what a large request exhausts, and memory grows with
# TOKENS, not characters. Measured with scripts/memory_worst_case.sh under
# production's 512 MiB limit (one /compare request listing every model):
#
#   - Densest text found: rare 4-byte CJK (Extension B), ~4 tokens per char
#     on byte-level BPE models (3.48 averaged across all six models). The
#     previous cap assumed ~4 chars per token -- off by ~16x.
#   - Peak memory ~= 224 MiB (tokenizers loaded) + ~550 bytes per token.
#   - 10,000 chars -> 208k tokens -> 333 MiB peak: passes with headroom.
#   - 25,000 chars -> 521k tokens -> 497 MiB: passes with ~3% to spare.
#   - 50,000 chars and the old 512,000 cap: kernel OOM-kills the server.
#
# 10,000 chars is the mitigation, not the fix: a character cap cannot be both
# safe for dense text and generous for English (~0.25 tokens per char). The
# proper fix limits tokens per request and tokens in flight. CI runs
# memory_worst_case.sh at this cap, so it cannot be raised without proof.
MAX_TEXT_LENGTH = 10_000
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