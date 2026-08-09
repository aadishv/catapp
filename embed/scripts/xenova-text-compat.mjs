import { mkdir, writeFile } from "node:fs/promises";
import { join } from "node:path";
import {
  AutoTokenizer,
  CLIPTextModelWithProjection,
  env,
} from "@xenova/transformers";

const root = new URL("..", import.meta.url).pathname;
const artifacts = join(root, "artifacts");
const results = join(artifacts, "results");
const prompts = ["cat", "black cat", "orange cat", "cat sleeping", "dog"];
const modelId = "Xenova/clip-vit-base-patch32";
const revision = "d15189d7028b43f1d3e65039190477f6af591c2a";

env.allowLocalModels = false;
const [tokenizer, model] = await Promise.all([
  AutoTokenizer.from_pretrained(modelId, { revision }),
  CLIPTextModelWithProjection.from_pretrained(modelId, { quantized: true, revision }),
]);
const inputs = await tokenizer(prompts, { padding: true, truncation: true });
const { text_embeds } = await model(inputs);
const raw = Array.from(text_embeds.data);
const rows = prompts.map((_, i) => raw.slice(i * 512, (i + 1) * 512));
const norms = rows.map((row) => Math.hypot(...row));
const normalized = rows.map((row, i) => row.map((value) => value / norms[i]));
const dot = (a, b) => a.reduce((sum, value, i) => sum + value * b[i], 0);
await mkdir(results, { recursive: true });
await writeFile(
  join(results, "xenova-text.json"),
  JSON.stringify(
    {
      model_id: modelId,
      revision,
      transformers_js_version: "2.17.2",
      quantized: true,
      prompts,
      shape: [prompts.length, 512],
      raw_vectors: rows,
      normalized_vectors: normalized,
      raw_norms: norms,
      normalized_norms: normalized.map((row) => Math.hypot(...row)),
      raw_dot_products: rows.map((a) => rows.map((b) => dot(a, b))),
      normalized_dot_products: normalized.map((a) => normalized.map((b) => dot(a, b))),
    },
    null,
    2,
  ) + "\n",
);
