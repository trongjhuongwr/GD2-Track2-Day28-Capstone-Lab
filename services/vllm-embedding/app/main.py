"""Lightweight offline OpenAI-compatible /v1/embeddings server backed by ONNX Runtime."""

from __future__ import annotations

import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import numpy as np
import onnxruntime as ort
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from tokenizers import Tokenizer

logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("vllm-embedding")

MODEL_DIR = Path(os.getenv("MODEL_DIR", "/models/paraphrase-multilingual-MiniLM-L12-v2"))
SERVED_MODEL_NAME = os.getenv("SERVED_MODEL_NAME", "embed")
MAX_MODEL_LEN = int(os.getenv("MAX_MODEL_LEN", "512"))
EXPECTED_DIMS = 384

_tokenizer: Tokenizer | None = None
_session: ort.InferenceSession | None = None
_input_names: set[str] = set()
_selected_onnx: str = ""


def _resolve_onnx_path(model_dir: Path) -> Path:
    custom = os.getenv("ONNX_MODEL_FILE", "").strip()
    candidates = [model_dir / custom] if custom else [
        model_dir / "onnx" / "model_quint8_avx2.onnx",
        model_dir / "onnx" / "model.onnx",
        model_dir / "model.onnx",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"No ONNX model file found under {model_dir}")


def _load_model() -> None:
    global _tokenizer, _session, _input_names, _selected_onnx
    cfg_path = MODEL_DIR / "config.json"
    pad_token_id = 0
    if cfg_path.is_file():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        pad_token_id = int(cfg.get("pad_token_id", 0))

    tok_path = MODEL_DIR / "tokenizer.json"
    if not tok_path.is_file():
        raise FileNotFoundError(f"Missing tokenizer.json at {tok_path}")

    tok = Tokenizer.from_file(str(tok_path))
    resolved_pad = tok.token_to_id("<pad>")
    if resolved_pad is not None:
        pad_token_id = int(resolved_pad)
    tok.enable_truncation(max_length=MAX_MODEL_LEN)
    tok.enable_padding(pad_id=pad_token_id, pad_token="<pad>")

    onnx_path = _resolve_onnx_path(MODEL_DIR)
    sess_opts = ort.SessionOptions()
    sess_opts.intra_op_num_threads = int(os.getenv("ORT_THREADS", "2"))
    sess_opts.inter_op_num_threads = 1
    session = ort.InferenceSession(
        str(onnx_path),
        sess_options=sess_opts,
        providers=["CPUExecutionProvider"],
    )

    _tokenizer = tok
    _session = session
    _input_names = {inp.name for inp in session.get_inputs()}
    _selected_onnx = str(onnx_path.name)
    logger.info(
        "Loaded ONNX embedding model %s (alias=%s, max_len=%d, inputs=%s)",
        _selected_onnx,
        SERVED_MODEL_NAME,
        MAX_MODEL_LEN,
        sorted(_input_names),
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    _load_model()
    yield


app = FastAPI(title="Local Offline ONNX Embedding Server", version="1.0.0", lifespan=lifespan)


class EmbeddingRequest(BaseModel):
    model: str = Field(default=SERVED_MODEL_NAME)
    input: str | list[str]
    encoding_format: str | None = None


def _encode_texts(texts: list[str]) -> tuple[np.ndarray, int]:
    if _tokenizer is None or _session is None:
        raise HTTPException(status_code=503, detail="Embedding model not initialized")
    if not texts:
        return np.zeros((0, EXPECTED_DIMS), dtype=np.float32), 0

    encodings = _tokenizer.encode_batch(texts)
    input_ids = np.array([enc.ids for enc in encodings], dtype=np.int64)
    attention_mask = np.array([enc.attention_mask for enc in encodings], dtype=np.int64)
    prompt_tokens = int(attention_mask.sum())

    feeds: dict[str, np.ndarray] = {}
    if "input_ids" in _input_names:
        feeds["input_ids"] = input_ids
    if "attention_mask" in _input_names:
        feeds["attention_mask"] = attention_mask
    if "token_type_ids" in _input_names:
        feeds["token_type_ids"] = np.zeros_like(input_ids, dtype=np.int64)

    token_embeddings = _session.run(None, feeds)[0]
    mask_expanded = np.expand_dims(attention_mask.astype(np.float32), axis=-1)
    sum_embeddings = np.sum(token_embeddings * mask_expanded, axis=1)
    sum_mask = np.clip(np.sum(mask_expanded, axis=1), a_min=1e-9, a_max=None)
    pooled = sum_embeddings / sum_mask
    norms = np.clip(np.linalg.norm(pooled, axis=1, keepdims=True), a_min=1e-12, a_max=None)
    normalized = pooled / norms
    return normalized, prompt_tokens


@app.get("/health")
def health() -> dict[str, Any]:
    if _session is None or _tokenizer is None:
        raise HTTPException(status_code=503, detail="Not ready")
    return {
        "status": "ok",
        "model": SERVED_MODEL_NAME,
        "dims": EXPECTED_DIMS,
        "backend": f"onnxruntime:{_selected_onnx}",
    }


@app.get("/v1/models")
def list_models() -> dict[str, Any]:
    return {
        "object": "list",
        "data": [
            {
                "id": SERVED_MODEL_NAME,
                "object": "model",
                "owned_by": "local-onnx",
            }
        ],
    }


@app.post("/v1/embeddings")
def create_embeddings(req: EmbeddingRequest) -> dict[str, Any]:
    texts = [req.input] if isinstance(req.input, str) else list(req.input)
    vectors, prompt_tokens = _encode_texts(texts)
    data = [
        {
            "object": "embedding",
            "index": idx,
            "embedding": vectors[idx].astype(np.float32).tolist(),
        }
        for idx in range(len(texts))
    ]
    return {
        "object": "list",
        "data": data,
        "model": req.model or SERVED_MODEL_NAME,
        "usage": {
            "prompt_tokens": prompt_tokens,
            "total_tokens": prompt_tokens,
        },
    }
