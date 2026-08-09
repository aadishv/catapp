import { CDN_ORIGIN, type Photo } from "../types";

const IDB_NAME = "catapp-vector";
const IDB_STORE = "index";
const KEY = "photo-index-v2";

function openIdb(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(IDB_NAME, 1);
    req.onupgradeneeded = () => req.result.createObjectStore(IDB_STORE);
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

type PhotoBatchHandler = (photos: Photo[]) => void;

/** Parse the top-level JSON array one object at a time without buffering 78 MB. */
async function readPhotoStream(
  body: ReadableStream<Uint8Array>,
  onBatch: PhotoBatchHandler,
): Promise<Photo[]> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  const all: Photo[] = [];
  let batch: Photo[] = [];
  let object = "";
  let depth = 0;
  let inString = false;
  let escaped = false;

  const flush = () => {
    if (batch.length === 0) return;
    onBatch(batch);
    batch = [];
  };

  const consume = (text: string) => {
    for (const char of text) {
      if (depth === 0) {
        if (char === "{") {
          object = char;
          depth = 1;
        }
        continue;
      }

      object += char;
      if (inString) {
        if (escaped) escaped = false;
        else if (char === "\\") escaped = true;
        else if (char === '"') inString = false;
        continue;
      }
      if (char === '"') inString = true;
      else if (char === "{") depth += 1;
      else if (char === "}" && --depth === 0) {
        const photo = JSON.parse(object) as Photo;
        all.push(photo);
        batch.push(photo);
        object = "";
        if (batch.length === 100) flush();
      }
    }
  };

  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    consume(decoder.decode(value, { stream: true }));
  }
  consume(decoder.decode());
  flush();
  return all;
}

export async function loadPhotoIndex(onBatch: PhotoBatchHandler): Promise<Photo[]> {
  // Try IDB cache first.
  try {
    const db = await openIdb();
    const cached = await new Promise<Photo[] | undefined>((resolve, reject) => {
      const req = db.transaction(IDB_STORE).objectStore(IDB_STORE).get(KEY);
      req.onsuccess = () => resolve(req.result as Photo[] | undefined);
      req.onerror = () => reject(req.error);
    });
    if (cached) {
      onBatch(cached);
      return cached;
    }
  } catch {
    // IDB unavailable — fall through to network
  }

  const res = await fetch(`${CDN_ORIGIN}/index.json`);
  if (!res.ok || !res.body) throw new Error(`${res.status}`);
  const photos = await readPhotoStream(res.body, onBatch);

  // Persist for next load — fire and forget.
  openIdb()
    .then((db) => {
      db.transaction(IDB_STORE, "readwrite").objectStore(IDB_STORE).put(photos, KEY);
    })
    .catch(() => {});

  return photos;
}

export async function shufflePhotoIndex(current: Photo[]): Promise<Photo[]> {
  const shuffled = [...current].sort(() => Math.random() - 0.5);
  try {
    const db = await openIdb();
    await new Promise<void>((resolve, reject) => {
      const req = db.transaction(IDB_STORE, "readwrite").objectStore(IDB_STORE).put(shuffled, KEY);
      req.onsuccess = () => resolve();
      req.onerror = () => reject(req.error);
    });
  } catch {
    // IDB write failed — shuffled order will still apply in-memory
  }
  return shuffled;
}
