# Orin Nano runbook: build the catapp CLIP image index

## Goal

Generate an image-search index for catapp on a Jetson Orin Nano 8GB without using a cloud GPU.

Production compatibility requirements:

- model: **`openai/clip-vit-base-patch32`** (not a LAION/OpenCLIP checkpoint)
- input images: catapp's S3 `320.webp` derivatives
- output: one L2-normalized, 512-dimensional vector per photo
- `vectors.bin`: raw little-endian float32, row-major, with no header
- `photo_ids.json`: JSON string array; row `i` in `vectors.bin` belongs to ID `i`
- final objects must not become visible under production keys until the complete index passes validation

The current browser uses `Xenova/clip-vit-base-patch32` for text embeddings. The image model and preprocessing must therefore stay compatible with the original OpenAI CLIP ViT-B/32 checkpoint.

## Mandatory operating rule

> **STOP after every numbered phase. Report commands run, artifacts, checks, failures, measurements, and open questions. Do not begin the next phase until a human explicitly approves it.**

Treat S3 as production data even though the configured AWS CLI identity is an administrator. Never delete or overwrite existing production objects during development or smoke testing.

---

## Phase 0 — inspect the Orin and make a plan

Do not install or modify anything yet.

1. Record:
   - exact board/module (`/proc/device-tree/model`)
   - JetPack/L4T version (`/etc/nv_tegra_release`, installed NVIDIA packages)
   - CUDA, cuDNN, TensorRT, Python, PyTorch, ONNX Runtime versions
   - current `nvpmodel` mode and whether `jetson_clocks` is active
   - RAM, swap, root disk type/free space, and thermal state
   - whether this is original Orin Nano mode or the newer “Super” power mode
2. Confirm AWS identity and region:

   ```bash
   aws sts get-caller-identity
   aws configure get region
   aws s3api get-bucket-location \
     --bucket catapp-441931764302-us-east-1-an
   ```

3. Confirm these objects exist without downloading the collection:
   - `s3://catapp-441931764302-us-east-1-an/index.json`
   - several manifest-referenced `photos/<shard>/<id>/320.webp` objects
4. Read `index.json` metadata only and report:
   - number of photos
   - unique IDs
   - whether every record has a 320w key
   - projected 320w download size if cheaply measurable
5. Check disk capacity. Expected data is approximately:
   - all 320w files: **~1.8–2.0 GB** based on the production sample
   - model, ONNX, TensorRT engine, cache, and tools: allow 5–10 GB
   - vectors: about 225 MB for 110k photos
6. Do not enable MAXN, run `jetson_clocks`, install packages, or write to S3 yet. Recommend changes and ask first if they affect system power/configuration.

### Phase 0 acceptance criteria

- hardware/software versions are known
- S3 inputs are reachable
- enough disk exists
- a JetPack-compatible installation approach is proposed
- no production object was modified

### STOP 0

Report findings and wait for approval.

---

## Phase 1 — exact model, TensorRT engine, and equivalence proof

The objective is to prove that TensorRT FP16 produces effectively the same normalized embeddings as the PyTorch reference.

### 1.1 Reproducible environment

Prefer an NVIDIA JetPack-compatible container or NVIDIA-provided PyTorch wheel. Do not blindly install generic CUDA/x86 wheels from PyPI.

Create a project directory containing at least:

- dependency lock/version report
- model revision and downloaded-file hashes
- export script
- TensorRT build command/log
- equivalence test
- benchmark script/results

Pin a concrete Hugging Face revision of:

```text
openai/clip-vit-base-patch32
```

Do **not** substitute `laion2b_s34b_b79k`, another OpenCLIP checkpoint, ViT-B/16, or a distilled model.

### 1.2 Exact reference semantics

Use Hugging Face's CLIP image processor and vision projection model:

- decode as RGB
- resize/crop/interpolation exactly as `CLIPImageProcessor` specifies
- output tensor shape `[N, 3, 224, 224]`
- use the vision projection output, shape `[N, 512]`
- explicitly L2-normalize each row
- retain PyTorch output as float32 golden data

Save the complete preprocessing configuration with the artifacts. Preprocessing differences are just as dangerous as model differences.

Also check text-side compatibility with the deployed browser model:

1. Generate embeddings for a small fixed prompt list such as `cat`, `black cat`, `orange cat`, `cat sleeping`, and `dog` using the exact deployed Xenova text model.
2. Record vector norms and compare against Hugging Face's corresponding OpenAI CLIP text projection after applying the same normalization policy.
3. Do not alter catapp's similarity threshold until these norms and dot-product behavior are understood.

### 1.3 Test image set

Select 32–100 deterministic IDs from the production manifest, covering:

- portrait, landscape, and square images
- JPEG/PNG source ancestry if known
- very small and very large original dimensions
- a few visually distinct colors/scenes

Download only their 320w derivatives. Record IDs and S3 object ETags.

### 1.4 ONNX and TensorRT

Export only the vision encoder plus projection. Feed already-preprocessed pixel tensors to the engine; keep image decode/resize outside the graph unless an exact equivalent preprocessing graph is deliberately implemented and tested.

Suggested initial engine profile:

```text
minimum batch: 1
optimum batch: 8
maximum batch: 16 (also benchmark 32 if memory permits)
input: float16/float32 [batch, 3, 224, 224]
output: [batch, 512]
precision: FP16
```

A representative build command will resemble:

```bash
trtexec \
  --onnx=clip_vision.onnx \
  --saveEngine=clip_vision_fp16.engine \
  --fp16 \
  --minShapes=pixel_values:1x3x224x224 \
  --optShapes=pixel_values:8x3x224x224 \
  --maxShapes=pixel_values:16x3x224x224 \
  --builderOptimizationLevel=5 \
  --timingCacheFile=clip_vision.timing.cache
```

The actual tensor name must come from the exported ONNX graph; do not assume it blindly. Build the engine on the Orin. TensorRT engines are not portable across arbitrary GPU/TensorRT/JetPack versions.

Do not use INT8 for the first production index. It may be explored only after FP16 passes and retrieval quality is measured.

### 1.5 Equivalence tests

For identical preprocessed tensors, compare normalized PyTorch and TensorRT vectors.

Required report:

- no NaN/Inf values
- output shape exactly `[N, 512]`
- vector norms before/after explicit normalization
- per-image cosine similarity between PyTorch and TensorRT
- maximum/mean absolute element error
- nearest-neighbor ranking agreement on the small test set

Initial acceptance targets (adjust only with justification):

- minimum per-image cosine similarity: **>= 0.999**
- mean cosine similarity: **>= 0.9995**
- no unexpected nearest-neighbor rank inversions
- finite vectors with post-normalization norms within `1 +/- 1e-5` after conversion to float32

### 1.6 Throughput exploration

Benchmark warmed-up batch sizes 1, 4, 8, 16, and optionally 32. Separate:

- TensorRT inference-only images/sec
- preprocessing images/sec
- complete local-file pipeline images/sec
- peak RAM/GPU memory
- power mode, clocks, temperature, throttling, and wall power if available

Published reference points for Orin Nano are approximately 196 img/s in original mode, 314 img/s in Super mode, and 336 img/s for an NVIDIA TensorRT FP16 OpenCLIP ViT-B/32 batch-8 benchmark. Treat these as orientation, not acceptance requirements.

### Phase 1 acceptance criteria

- exact OpenAI model/revision is pinned
- ONNX and TensorRT artifact hashes are recorded
- FP16 equivalence thresholds pass
- batch-size benchmark exists
- browser text-vector compatibility is understood

### STOP 1

Report all results and attach logs/artifact manifest. Wait for approval.

---

## Phase 2 — implement a resumable embedding CLI

Implement a small Python CLI around the validated TensorRT engine. Favor correctness and restartability over cleverness.

Suggested commands:

```text
catembed plan
catembed download
catembed run
catembed verify
catembed publish
```

No command other than `publish` may write production S3 keys.

### 2.1 Inputs and ordering

- read `s3://catapp-441931764302-us-east-1-an/index.json`
- use each record's `id` and `thumb` (320w) key
- reject duplicate IDs
- choose one deterministic ordering (recommended: lexical ID ordering)
- persist that order before inference

### 2.2 Download/cache layer

Because the complete 320w corpus is only about 1.8–2.0 GB, prefer downloading it once to local SSD rather than repeatedly streaming it.

Requirements:

- bounded concurrent S3 GETs
- resumable downloads
- atomic `.part` to final rename
- key/ID mapping persisted locally
- verify HTTP/S3 success and non-empty files
- retries with backoff
- corrupt/decode failures recorded, not silently skipped
- never use originals or 768/1600 variants unless specifically approved

### 2.3 Inference pipeline

Use one TensorRT engine, not several duplicate model processes.

Recommended structure:

```text
CPU decode/preprocess workers
  -> bounded batches
  -> one TensorRT execution context (optionally test two CUDA streams)
  -> explicit float32 L2 normalization
  -> crash-safe output shards
```

Start with batch 8 or the best Phase 1 batch. Multiple engine copies will contend for the same GPU and memory bandwidth. One engine is expected to use roughly 1.1 GB at batch 8; 8GB is ample, but that is not a reason to launch five copies.

### 2.4 Resumability and output

Do not append blindly to one unjournaled binary file. Use either:

- fixed-size, checksummed shards plus a SQLite progress database, then merge; or
- a preallocated memory-mapped output with a durable completion bitmap and per-row validation

Final formats:

`photo_ids.json`:

```json
["id-for-row-0", "id-for-row-1"]
```

`vectors.bin`:

```text
count * 512 little-endian IEEE-754 float32 values
no header
row-major
```

Exact byte-size invariant:

```text
size(vectors.bin) == len(photo_ids) * 512 * 4
```

Generate `embedding-manifest.json` containing:

- model ID and pinned revision
- model/config/tokenizer/preprocessor hashes
- ONNX and TensorRT engine SHA-256
- TensorRT/CUDA/JetPack versions
- precision and optimization profile
- preprocessing settings
- vector dimension/dtype/endianness/normalization
- photo count and ordering rule
- SHA-256 of `vectors.bin` and `photo_ids.json`
- failures/exclusions
- benchmark results
- generation timestamp and CLI git commit

### 2.5 Tests

At minimum test:

- deterministic ID ordering
- duplicate rejection
- binary layout and exact byte count
- normalization
- interrupted download/run resume
- corrupt image handling
- shard merge order
- no production upload from non-`publish` commands

### Phase 2 acceptance criteria

- CLI and tests run locally
- restart simulation succeeds
- output format matches catapp's existing worker
- no bulk image inference has begun
- no production S3 key has been written

### STOP 2

Show code, tests, CLI help, and design decisions. Wait for approval.

---

## Phase 3 — deterministic 1,000-image smoke run

Use the first 1,000 IDs in the final deterministic ordering. Do not choose an easy or hand-curated subset.

### 3.1 Run

1. `plan` the 1,000 IDs and save the plan.
2. Download only their 320w derivatives.
3. Run the complete pipeline using the selected batch size.
4. Resume it once deliberately: interrupt after several batches, restart, and prove no duplication/reordering.
5. Generate smoke artifacts.
6. Upload only under a non-production prefix, for example:

   ```text
   search-index/smoke-1000/<run-id>/vectors.bin
   search-index/smoke-1000/<run-id>/photo_ids.json
   search-index/smoke-1000/<run-id>/embedding-manifest.json
   ```

### 3.2 Validate

Report:

- planned/downloaded/decoded/embedded counts
- download bytes and elapsed time
- inference-only throughput by batch
- end-to-end throughput, excluding and including download
- peak RAM, temperature, power mode, throttling
- output byte-size invariant (`1000 * 512 * 4 = 2,048,000` bytes)
- finite-value and norm statistics
- duplicate/missing IDs
- random TensorRT-vs-PyTorch comparison for at least 32 smoke images
- hashes of all outputs

Run a small semantic sanity check using exact-model text embeddings for prompts such as:

- `black cat`
- `orange cat`
- `cat sleeping`
- `cat outdoors`
- `dog`

Produce a contact sheet or list of top IDs/scores for human review. This is a sanity check, not a replacement for numerical equivalence.

### Phase 3 acceptance criteria

- 1,000 rows in deterministic order
- no unexplained failures
- equivalence remains within Phase 1 thresholds
- restart works
- throughput/thermal behavior is stable
- semantic results are plausible
- production keys remain untouched

### STOP 3

Report results and explicitly ask whether to begin the full run.

---

## Phase 4 — full run and atomic publication

Begin only after explicit approval based on the 1,000-image report.

### 4.1 Before starting

- refresh/download the final production `index.json`
- create and freeze the complete deterministic plan
- use the manifest count as the authoritative expected image count
- verify available disk and temporary AWS credentials/session duration
- verify TensorRT engine and CLI hashes match approved Phase 3 artifacts
- run in `tmux` or a supervised service with persistent logs
- never build a different engine or change batch/precision mid-run

### 4.2 Run and monitor

Download/cache all 320w derivatives, then embed. Report periodically:

- downloaded/expected
- embedded/expected
- end-to-end images/sec
- ETA
- RAM, temperature, power, and throttling
- retry/failure counts
- output shard/checkpoint status

Expected pure TensorRT inference time is roughly 5.5–9.5 minutes at published 196–336 img/s. Real end-to-end runtime is likely 10–25 minutes after accounting for download, decode, preprocessing, and output. Measure rather than promise.

### 4.3 Final verification

Before any production publication:

- IDs exactly match the frozen plan
- IDs are unique
- vector row count equals ID count
- `vectors.bin` exact-size invariant passes
- every float is finite
- all vector norms are near 1
- random rows match independently recomputed PyTorch references
- all shard and final hashes are recorded
- smoke semantic queries remain plausible
- no unexplained failures exist

### 4.4 Atomic/versioned publication

Upload to a new immutable version prefix first:

```text
search-index/versions/<run-id>/vectors.bin
search-index/versions/<run-id>/photo_ids.json
search-index/versions/<run-id>/embedding-manifest.json
search-index/versions/<run-id>/READY
```

Download/hash-verify those S3 objects after upload. Do not create `READY` until all other version objects pass.

Then stop and ask for approval before promoting/copying to catapp's currently expected keys:

```text
search-index/vectors.bin
search-index/photo_ids.json
```

Preserve the previous production version or record its version IDs before promotion. Never leave one production file from the old index and the other from the new index.

### STOP 4A — before production promotion

Report full verification and versioned S3 keys. Wait for explicit promotion approval.

### 4.5 Promote and verify

After approval only:

1. promote both index files as one controlled operation
2. invalidate/update CDN cache if needed
3. fetch the production URLs and verify hashes
4. load catapp in a clean browser cache
5. test several semantic searches and vector count
6. retain logs, manifest, source code commit, and versioned artifacts

### STOP 4B — complete

Report production hashes, URLs, counts, tests, and rollback instructions. Do nothing further.

---

## Notes for the Orin agent

- Do not run multiple CLIP model copies just because they fit in RAM. Batch one engine first.
- Do not use INT8, distilled weights, or another OpenCLIP checkpoint without a separate retrieval-quality evaluation and human approval.
- Do not assume TensorRT output is normalized; normalize explicitly and test it.
- Do not assume engine portability; record and pin the Orin software stack.
- Do not silently omit bad images. Every exclusion must appear in the final embedding manifest.
- Do not use an admin identity to modify unrelated AWS resources.
- Do not continue past a STOP gate without a new human message approving the next phase.
