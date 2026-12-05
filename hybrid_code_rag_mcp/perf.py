# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0
"""Measured numbers quoted by the setup wizard (see docs/install.md, "Measurements").

Measured on 2026-12-05 on one laptop: 24-core / 32-thread Intel CPU, no GPU
used, jinaai/jina-embeddings-v2-base-code, chunks of this repository's own
src/ and docs/ (95 files, 1 513 chunks, ~1 200 characters on average).
GPU numbers are not measured yet.
"""

# ONNX Runtime in-process (fastembed), 16 threads, 1 chunk per call.
ONNX_CPU_CHUNKS_PER_S = 2.6  # 1024-token cap (the CPU default written by setup); 2.3 with 4096
ONNX_CPU_PEAK_RAM_GB = 1.7  # process RSS, 1024-token cap; 3.1 GB (sample) to ~5 GB (long files) with 4096
ONNX_QUERY_MS_P50 = 21

# TEI CPU image 1.9.1 in Docker, all 32 threads busy.
TEI_CPU_CHUNKS_PER_S = 3.7  # --max-batch-tokens 1024 (inputs cut at 1024 tokens), 4 GB cap
TEI_CPU_RAM_GB_CAPPED = 1.2  # container memory with the 4 GB cap and 1024 batch tokens
TEI_CPU_RAM_GB_UNCAPPED = 13.0  # container memory after warm-up with TEI defaults, no cap
TEI_QUERY_MS_P50 = 31
