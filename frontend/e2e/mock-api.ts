import type { Page, Route } from "@playwright/test";

import type { ConversionJob, FormatsResponse, JobStatus, Tool } from "../types";

const ORIGIN = "http://127.0.0.1:3000";

function tool(partial: Partial<Tool> & Pick<Tool, "id" | "label">): Tool {
  return {
    description: "Alat uji.",
    category: "pdf",
    inputs: [".pdf"],
    output: "pdf",
    available: true,
    multiple: false,
    min_files: 1,
    max_files: 1,
    options: [],
    ...partial,
  };
}

export const formatsPayload: FormatsResponse = {
  tools: [
    tool({
      id: "pdf-to-word",
      label: "PDF ke Word",
      description: "Mengubah PDF menjadi dokumen Word.",
      category: "word",
      output: "docx",
    }),
    tool({
      id: "organize-pdf",
      label: "Atur Halaman PDF",
      description: "Hapus, urutkan, dan putar halaman PDF.",
      category: "manage",
      max_files: 10,
    }),
  ],
  categories: [
    { id: "word", label: "Word" },
    { id: "manage", label: "Kelola" },
  ],
  formats: { input: [".pdf"], output: ["docx", "pdf"] },
  capabilities: {
    libreoffice: { available: true, used_for: [] },
    ocr: { available: false, languages: [] },
    libraries: {},
    limits: { max_upload_mb: 25, max_files_per_job: 10, result_ttl_hours: 24 },
  },
};

function job(id: string, status: JobStatus): ConversionJob {
  return {
    id,
    tool: "pdf-to-word",
    original_filename: "two-pages.pdf",
    input_format: "pdf",
    output_format: "docx",
    status,
    stage: status === "processing" ? "converting" : null,
    file_size: 1803,
    warnings: [],
    options: {},
    created_at: new Date().toISOString(),
    pages: [],
  };
}

const CORS_HEADERS = {
  "access-control-allow-origin": ORIGIN,
  "access-control-allow-credentials": "true",
  "content-type": "application/json",
};

function json(route: Route, status: number, body: unknown) {
  return route.fulfill({
    status,
    headers: CORS_HEADERS,
    body: JSON.stringify(body),
  });
}

export interface MockApiState {
  status: JobStatus;
  cancelCalls: string[];
}

/**
 * Serve the handful of endpoints the conversion pages use.
 *
 * The job stays in the status in ``options.status`` until the UI posts to
 * ``/cancel``; the mock then answers every later poll with ``cancelled``, which
 * is what the real backend does once it notices the request.
 */
export async function mockApi(
  page: Page,
  options: { status?: JobStatus; jobId?: string } = {},
): Promise<MockApiState> {
  const jobId = options.jobId ?? "job-1";
  const state: MockApiState = {
    status: options.status ?? "processing",
    cancelCalls: [],
  };

  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;

    if (path === "/api/v1/formats") {
      return json(route, 200, formatsPayload);
    }

    if (path === "/api/v1/conversions" && request.method() === "POST") {
      return json(route, 201, job(jobId, state.status));
    }

    const cancel = path.match(/^\/api\/v1\/conversions\/([^/]+)\/cancel$/);
    if (cancel) {
      state.cancelCalls.push(cancel[1]);
      state.status = "cancelled";
      return json(route, 200, job(cancel[1], state.status));
    }

    const detail = path.match(/^\/api\/v1\/conversions\/([^/]+)$/);
    if (detail) {
      return json(route, 200, job(detail[1], state.status));
    }

    return json(route, 404, {
      error: { code: "not_found", message: `No mock for ${request.method()} ${path}` },
    });
  });

  return state;
}
