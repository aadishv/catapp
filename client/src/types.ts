export type Photo = {
  id: string;
  taken_at: string | null;
  title: string;
  w: number;
  h: number;
  thumb?: string;
  small?: string;
  medium?: string;
  original?: string;
  placeholder?: string;
};

export const CDN_ORIGIN = "https://cdn.catapp.aadishv.dev";

/** Resolve an S3 object key served by the public CDN. */
export function photoUrl(path: string | undefined): string | undefined {
  if (!path) return undefined;
  return new URL(path, `${CDN_ORIGIN}/`).toString();
}

export function placeholderDataUrl(b64: string | undefined): string | undefined {
  if (!b64) return undefined;
  return `data:image/webp;base64,${b64}`;
}
