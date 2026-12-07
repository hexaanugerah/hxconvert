import { headers } from "next/headers";

import { API_URL } from "@/lib/api";
import type { FormatsResponse, Tool } from "@/types";

/**
 * Origin used to read the tool catalog while rendering metadata on the server.
 *
 * The browser can call a relative `/api` path when the deployment proxies the
 * backend (Docker/nginx or Vercel rewrites), but server code cannot fetch a
 * relative URL. Prefer the direct backend origin when it is configured, then
 * rebuild the same-origin URL from the incoming request.
 */
async function catalogBaseUrl(): Promise<string | null> {
  const backend = (process.env.BACKEND_URL ?? "").trim().replace(/\/+$/, "");
  if (backend) return backend;
  if (API_URL) return API_URL;

  try {
    const incoming = await headers();
    const host = incoming.get("x-forwarded-host") ?? incoming.get("host");
    if (!host) return null;
    const forwardedProto = incoming.get("x-forwarded-proto");
    const proto =
      forwardedProto ?? (host.startsWith("localhost") || host.startsWith("127.") ? "http" : "https");
    return `${proto}://${host}`;
  } catch {
    return null;
  }
}

/**
 * Look up a tool's public label and description for page metadata. Returns
 * undefined when the catalog cannot be reached so the page can fall back to a
 * label derived from the route instead of failing to render.
 */
export async function getToolForMetadata(toolId: string): Promise<Tool | undefined> {
  const base = await catalogBaseUrl();
  if (!base) return undefined;

  try {
    const response = await fetch(`${base}/api/v1/formats`, {
      next: { revalidate: 300 },
    });
    if (!response.ok) return undefined;
    const data = (await response.json()) as FormatsResponse;
    return data.tools.find((tool) => tool.id === toolId);
  } catch {
    return undefined;
  }
}
