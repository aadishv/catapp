# catapp

Cat photo search split by where each workload runs.

- [`client/`](client/) is the static Solid/Vite app. It reads the photo manifest and images from CloudFront, and calls the public Orin search API configured with `VITE_SEARCH_API_ORIGIN`.
- [`ingest/`](ingest/) is the Rust/Shell EC2 pipeline. It downloads the source 7z archives, extracts them, normalizes and re-encodes derivatives, then uploads the derivatives and manifest to S3.
- [`embed/`](embed/) is the Jetson Orin project. It generates the normalized CLIP image index and serves text-to-image search: the CLIP text model stays on the GPU while `vectors.bin` stays memory-mapped on CPU.

The production data path is: archives → EC2 ingest → S3 → CloudFront → client. Search uses: client → Tailscale Funnel → Orin API → CLIP model + S3-backed vector index.
