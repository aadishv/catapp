import { createSignal } from "solid-js";
import type { VectorHit, VectorResult } from "../types";

const SEARCH_API_ORIGIN = import.meta.env.VITE_SEARCH_API_ORIGIN?.replace(/\/$/, "");

export const [loadStage, setLoadStage] = createSignal<"idle" | "loading" | "ready">("idle");

let ready = false;
let readyPromise: Promise<void> | null = null;

function endpoint(path: string): URL {
  if (!SEARCH_API_ORIGIN) {
    throw new Error("Search is not configured");
  }
  const base = new URL(SEARCH_API_ORIGIN, window.location.origin);
  return new URL(path, `${base.toString().replace(/\/$/, "")}/`);
}

export const vectorSearch = {
  get isReady() {
    return ready;
  },

  init(): Promise<void> {
    if (ready) return Promise.resolve();
    if (readyPromise) return readyPromise;

    setLoadStage("loading");
    readyPromise = fetch(endpoint("health"), { cache: "no-store" })
      .then((response) => {
        if (!response.ok) throw new Error(`Search is unavailable (${response.status})`);
        ready = true;
        setLoadStage("ready");
      })
      .catch((error: unknown) => {
        readyPromise = null;
        setLoadStage("idle");
        throw error;
      });
    return readyPromise;
  },

  async search(query: string): Promise<VectorResult> {
    if (!ready) throw new Error("Search is unavailable");
    const url = endpoint("search");
    url.searchParams.set("q", query);
    const response = await fetch(url);
    if (!response.ok) throw new Error(`Search failed (${response.status})`);
    const payload = (await response.json()) as {
      results: VectorHit[];
      timing: { embed_ms: number; search_ms: number };
    };
    return {
      results: payload.results,
      timing: { embedMs: payload.timing.embed_ms, searchMs: payload.timing.search_ms },
    };
  },

  getHitIds(hits: VectorHit[]): Set<string> {
    return new Set(hits.map((hit) => hit.photo_id));
  },
};
