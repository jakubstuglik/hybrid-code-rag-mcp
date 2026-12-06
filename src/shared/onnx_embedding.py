# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0
"""In-process ONNX Runtime embedding backend (no Docker, no PyTorch).

Selected with ``EMBED_BACKEND = "onnx"``. Runs the model's ONNX export
through `fastembed <https://github.com/qdrant/fastembed>`_ (already a
dependency for BM25). The default model ``jinaai/jina-embeddings-v2-base-code``
ships ``onnx/model.onnx``; TEI's CPU image runs the same file.

The class subclasses :class:`shared.embedding.TEIEmbedding` so the indexer
and MCP server treat it like the other server-style backends (prefixes,
dimension probe, no local tokenizer for truncation stats, no PyTorch VRAM
checks). Only the transport changes: ``_post_embed`` runs the ONNX session
instead of an HTTP call.

Settings (all optional):

``ONNX_EMBED_DEVICE``
    ``"cpu"`` (default) or ``"cuda"`` (needs ``onnxruntime-gpu`` instead of
    ``onnxruntime``). A requested CUDA provider that does not load is a hard
    error, not a silent CPU fallback.
``ONNX_CACHE_DIR``
    Model cache directory. Default: fastembed's default (system temp dir).
``ONNX_THREADS``
    Intra-op threads (default: half the logical CPUs on CPU; ONNX Runtime's
    own default on CUDA).
``ONNX_BATCH_SIZE``
    Chunks per inference call (default 1 on CPU, 16 on CUDA).
``ONNX_MAX_LENGTH``
    Token cap per chunk (default ``EMBED_MAX_SEQ_LENGTH``).

The backend family stored in collection provenance is ``"onnx"``.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any, Callable, List, Optional

from llama_index.core.bridge.pydantic import PrivateAttr

from shared.embedding import TEIEmbedding, _embed_batched
from shared.log import log

_LOG = logging.getLogger(__name__)

# Measured on CPU (jina-embeddings-v2-base-code): one chunk per call is
# ~2x faster than padded batches of 4-16, and half the logical cores beats
# all of them (hyper-threads / efficiency cores add contention).
ONNX_BATCH_SIZE_DEFAULT = 1
ONNX_BATCH_MAX_TOKENS_DEFAULT = 16000


def _preload_cuda_dlls() -> None:
    """Let onnxruntime-gpu find the CUDA/cuDNN DLLs from the nvidia-* wheels."""
    try:
        import onnxruntime as ort

        preload = getattr(ort, "preload_dlls", None)
        if callable(preload):
            preload()
    except Exception:  # noqa: BLE001  # best effort; provider check below decides
        _LOG.debug("CUDA DLL preload failed", exc_info=True)


def _active_providers(model: Any) -> List[str]:
    """Execution providers of the loaded ONNX session (best effort)."""
    inner = getattr(model, "model", None)
    session = getattr(inner, "model", None)
    get = getattr(session, "get_providers", None)
    if callable(get):
        try:
            return list(get())
        except Exception:  # noqa: BLE001  # best-effort: could not list active ONNX providers
            _LOG.debug("could not list active ONNX providers", exc_info=True)
            return []
    return []


class OnnxEmbedding(TEIEmbedding):
    """LlamaIndex embedding model running an ONNX export in-process."""

    _model: Any = PrivateAttr(default=None)
    _lock: Any = PrivateAttr(default=None)
    _device: str = PrivateAttr(default="cpu")
    _batch_size: int = PrivateAttr(default=ONNX_BATCH_SIZE_DEFAULT)
    _max_batch_tokens: int = PrivateAttr(default=ONNX_BATCH_MAX_TOKENS_DEFAULT)
    _providers: Any = PrivateAttr(default=None)

    def __init__(
        self,
        model_name: str = "jinaai/jina-embeddings-v2-base-code",
        device: str = "cpu",
        cache_dir: Optional[str] = None,
        threads: Optional[int] = None,
        batch_size: int = ONNX_BATCH_SIZE_DEFAULT,
        max_batch_tokens: int = ONNX_BATCH_MAX_TOKENS_DEFAULT,
        max_length: Optional[int] = None,
        query_prefix: Optional[str] = None,
        text_prefix: Optional[str] = None,
        model_factory: Optional[Callable[..., Any]] = None,
        **kwargs: Any,
    ):
        super().__init__(
            tei_url="onnx://local",
            model_name=model_name,
            query_prefix=query_prefix,
            text_prefix=text_prefix,
            **kwargs,
        )
        self._lock = threading.Lock()
        self._device = (device or "cpu").strip().lower()
        self._batch_size = max(1, int(batch_size))
        self._max_batch_tokens = max(1, int(max_batch_tokens))

        wants_cuda = self._device not in ("cpu", "")
        providers = ["CUDAExecutionProvider", "CPUExecutionProvider"] if wants_cuda else ["CPUExecutionProvider"]
        if wants_cuda:
            _preload_cuda_dlls()
        if model_factory is None:
            from fastembed import TextEmbedding

            model_factory = TextEmbedding
        init_kwargs: dict = {"model_name": model_name, "providers": providers}
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)
            init_kwargs["cache_dir"] = str(cache_dir)
        if not threads and not wants_cuda:
            threads = max(1, (os.cpu_count() or 2) // 2)
        if threads:
            init_kwargs["threads"] = int(threads)
        self._model = model_factory(**init_kwargs)
        if max_length:
            self._set_max_length(int(max_length))

        active = _active_providers(self._model)
        self._providers = active
        if wants_cuda and active and "CUDAExecutionProvider" not in active:
            raise RuntimeError(
                "ONNX_EMBED_DEVICE requests CUDA but ONNX Runtime loaded only "
                f"{active}. Install onnxruntime-gpu (not onnxruntime) with the CUDA 12 "
                "libraries, or set ONNX_EMBED_DEVICE = 'cpu'."
            )
        log(
            f"Using ONNX embedding backend ({model_name}, device={self._device}, "
            f"providers={active or providers})"
        )

    def _set_max_length(self, max_length: int) -> None:
        """Cap tokens per input on the model's fast tokenizer (if reachable)."""
        inner = getattr(self._model, "model", None)
        tok = getattr(inner, "tokenizer", None)
        enable = getattr(tok, "enable_truncation", None)
        if callable(enable):
            enable(max_length=max_length)

    @property
    def providers(self) -> List[str]:
        return list(self._providers or [])

    def _post_embed(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        with self._lock:
            vectors = list(self._model.embed(texts, batch_size=self._batch_size))
        out: List[List[float]] = []
        for vec in vectors:
            values = vec.tolist() if hasattr(vec, "tolist") else list(vec)
            norm = sum(v * v for v in values) ** 0.5
            out.append([v / norm for v in values] if norm > 0 else values)
        return out

    def _post_embed_once(self, texts: List[str]) -> List[List[float]]:
        return self._post_embed(texts)

    def served_model_name(self) -> Optional[str]:
        return self.model_name

    def embed_concurrent(
        self,
        texts: List[str],
        max_workers: int = 1,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> List[List[float]]:
        """Length-sorted local batches (no HTTP fan-out for an in-process model)."""
        self.last_concurrent_timings = None
        if not texts:
            return []
        return _embed_batched(
            embed_fn=self._get_text_embeddings,
            documents=list(texts),
            batch_size=self._batch_size,
            max_tokens=self._max_batch_tokens,
            clear_cache_between_batches=False,
            skip_vram_check=True,
            progress_callback=progress_callback,
        )


def onnx_embedding_from_config(cfg: Any) -> OnnxEmbedding:
    """Build :class:`OnnxEmbedding` from the merged config."""
    max_len = getattr(cfg, "ONNX_MAX_LENGTH", None) or getattr(cfg, "EMBED_MAX_SEQ_LENGTH", None)
    device = str(getattr(cfg, "ONNX_EMBED_DEVICE", "cpu") or "cpu")
    default_batch = ONNX_BATCH_SIZE_DEFAULT if device.lower() == "cpu" else 16
    return OnnxEmbedding(
        model_name=getattr(cfg, "MODEL_NAME", "jinaai/jina-embeddings-v2-base-code"),
        device=device,
        cache_dir=getattr(cfg, "ONNX_CACHE_DIR", None),
        threads=getattr(cfg, "ONNX_THREADS", None),
        batch_size=int(getattr(cfg, "ONNX_BATCH_SIZE", None) or default_batch),
        max_batch_tokens=int(getattr(cfg, "EMBED_BATCH_MAX_TOKENS", ONNX_BATCH_MAX_TOKENS_DEFAULT) or ONNX_BATCH_MAX_TOKENS_DEFAULT),
        max_length=int(max_len) if max_len else None,
        query_prefix=getattr(cfg, "EMBED_QUERY_PREFIX", None),
        text_prefix=getattr(cfg, "EMBED_TEXT_PREFIX", None),
    )
