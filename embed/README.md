# embed

Jetson Orin tooling for the CLIP image index and search API.

`catembed.py` generates a deterministic, L2-normalized `vectors.bin` and matching `photo_ids.json` from the S3 320px derivatives. The detailed, gated indexing procedure is in [`orin-clip-embeddings-runbook.md`](orin-clip-embeddings-runbook.md).

`search_api.py` keeps the OpenAI CLIP text encoder on the Orin GPU and memory-maps the 512-dimensional vector index on CPU. It serves sequential `GET /search?q=...` requests and `GET /health`; startup downloads missing index objects from S3 into `runtime/search-api/`. `runtime/`, local virtual environments, and generated artifacts are intentionally ignored.
