import type { PDFDocumentProxy } from "pdfjs-dist";

/**
 * Shared PDF.js thumbnail machinery for the visual page organizer.
 *
 * Rendering happens in the browser at a small fixed width, one page at a time,
 * and the resulting PNG object URLs are cached by source/page/rotation so
 * reordering or undoing does not render the same page again.
 */

const THUMBNAIL_WIDTH = 220;
const MAX_PIXEL_RATIO = 1.5;
const WORKER_URL = "/pdf.worker.min.mjs";

let pdfjsPromise: Promise<typeof import("pdfjs-dist")> | null = null;

function loadPdfjs(): Promise<typeof import("pdfjs-dist")> {
  if (!pdfjsPromise) {
    pdfjsPromise = import("pdfjs-dist").then((module) => {
      module.GlobalWorkerOptions.workerSrc = WORKER_URL;
      return module;
    });
  }
  return pdfjsPromise;
}

function friendlyPdfError(error: unknown): Error {
  const name = (error as { name?: string } | null)?.name;
  if (name === "PasswordException") {
    return new Error(
      "PDF ini dilindungi kata sandi. Buka proteksinya terlebih dahulu, lalu coba lagi.",
    );
  }
  const message = error instanceof Error ? error.message : "";
  return new Error(
    message
      ? `PDF tidak dapat dibaca: ${message}`
      : "PDF tidak dapat dibaca. Berkas mungkin rusak atau terenkripsi.",
  );
}

export async function openPdfDocument(file: File): Promise<PDFDocumentProxy> {
  try {
    const pdfjs = await loadPdfjs();
    const data = new Uint8Array(await file.arrayBuffer());
    const task = pdfjs.getDocument({ data, isEvalSupported: false });
    return await task.promise;
  } catch (error) {
    throw friendlyPdfError(error);
  }
}

export interface LoadedImage {
  image: HTMLImageElement;
  url: string;
  width: number;
  height: number;
}

export function loadImageElement(file: File): Promise<LoadedImage> {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const image = new Image();
    image.decoding = "async";
    image.onload = () =>
      resolve({
        image,
        url,
        width: image.naturalWidth,
        height: image.naturalHeight,
      });
    image.onerror = () => {
      URL.revokeObjectURL(url);
      reject(new Error("Gambar tidak dapat dibaca. Coba berkas lain."));
    };
    image.src = url;
  });
}

export interface ThumbnailSource {
  kind: "pdf" | "image";
  document?: PDFDocumentProxy;
  image?: HTMLImageElement;
}

export interface RenderedThumbnail {
  url: string;
  width: number;
  height: number;
}

function cacheKey(sourceId: string, pageNumber: number, rotation: number): string {
  return `${sourceId}:${pageNumber}:${rotation % 360}`;
}

async function renderPdfPage(
  document: PDFDocumentProxy,
  pageNumber: number,
  rotation: number,
): Promise<RenderedThumbnail> {
  const page = await document.getPage(pageNumber);
  const canvas = window.document.createElement("canvas");
  try {
    const pageRotation = (page.rotate + rotation) % 360;
    const base = page.getViewport({ scale: 1, rotation: pageRotation });
    const scale = Math.min(2, THUMBNAIL_WIDTH / base.width);
    const viewport = page.getViewport({ scale, rotation: pageRotation });
    const ratio = Math.min(
      MAX_PIXEL_RATIO,
      Math.max(1, window.devicePixelRatio || 1),
    );
    canvas.width = Math.max(1, Math.round(viewport.width * ratio));
    canvas.height = Math.max(1, Math.round(viewport.height * ratio));
    const context = canvas.getContext("2d");
    if (!context) throw new Error("Canvas 2D tidak tersedia di peramban ini.");
    await page.render({
      canvasContext: context,
      viewport,
      transform: ratio !== 1 ? [ratio, 0, 0, ratio, 0, 0] : undefined,
    }).promise;
    const blob = await new Promise<Blob | null>((resolve) =>
      canvas.toBlob(resolve, "image/png"),
    );
    if (!blob) throw new Error("Halaman tidak menghasilkan gambar pratinjau.");
    return {
      url: URL.createObjectURL(blob),
      width: Math.round(viewport.width),
      height: Math.round(viewport.height),
    };
  } finally {
    page.cleanup();
    canvas.width = 0;
    canvas.height = 0;
  }
}

async function renderImagePage(
  image: HTMLImageElement,
  rotation: number,
): Promise<RenderedThumbnail> {
  const rotated = rotation % 180 !== 0;
  const displayWidth = rotated ? image.naturalHeight : image.naturalWidth;
  const displayHeight = rotated ? image.naturalWidth : image.naturalHeight;
  if (!displayWidth || !displayHeight) {
    throw new Error("Gambar tidak memiliki ukuran yang dapat dibaca.");
  }
  const scale = Math.min(2, THUMBNAIL_WIDTH / displayWidth);
  const width = Math.max(1, Math.round(displayWidth * scale));
  const height = Math.max(1, Math.round(displayHeight * scale));
  const ratio = Math.min(
    MAX_PIXEL_RATIO,
    Math.max(1, window.devicePixelRatio || 1),
  );

  const canvas = window.document.createElement("canvas");
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  try {
    const context = canvas.getContext("2d");
    if (!context) throw new Error("Canvas 2D tidak tersedia di peramban ini.");
    context.fillStyle = "#ffffff";
    context.fillRect(0, 0, canvas.width, canvas.height);
    context.translate(canvas.width / 2, canvas.height / 2);
    context.rotate((rotation * Math.PI) / 180);
    const drawWidth = image.naturalWidth * scale * ratio;
    const drawHeight = image.naturalHeight * scale * ratio;
    context.drawImage(image, -drawWidth / 2, -drawHeight / 2, drawWidth, drawHeight);
    const blob = await new Promise<Blob | null>((resolve) =>
      canvas.toBlob(resolve, "image/png"),
    );
    if (!blob) throw new Error("Gambar tidak menghasilkan pratinjau.");
    return { url: URL.createObjectURL(blob), width, height };
  } finally {
    canvas.width = 0;
    canvas.height = 0;
  }
}

/**
 * Per-editor thumbnail cache. Call `dispose()` when the organizer unmounts so
 * the generated object URLs do not leak.
 */
export class ThumbnailStore {
  private cache = new Map<string, RenderedThumbnail>();
  private inflight = new Map<string, Promise<RenderedThumbnail | null>>();
  private disposed = false;

  get(sourceId: string, pageNumber: number, rotation: number): RenderedThumbnail | undefined {
    return this.cache.get(cacheKey(sourceId, pageNumber, rotation));
  }

  async load(
    sourceId: string,
    source: ThumbnailSource,
    pageNumber: number,
    rotation: number,
  ): Promise<RenderedThumbnail | null> {
    if (this.disposed) return null;
    const key = cacheKey(sourceId, pageNumber, rotation);
    const cached = this.cache.get(key);
    if (cached) return cached;
    const pending = this.inflight.get(key);
    if (pending) return pending;

    const job = (async () => {
      try {
        let thumbnail: RenderedThumbnail;
        if (source.kind === "pdf") {
          if (!source.document) return null;
          thumbnail = await renderPdfPage(source.document, pageNumber, rotation);
        } else {
          if (!source.image) return null;
          thumbnail = await renderImagePage(source.image, rotation);
        }
        if (this.disposed) {
          URL.revokeObjectURL(thumbnail.url);
          return null;
        }
        this.cache.set(key, thumbnail);
        return thumbnail;
      } catch {
        return null;
      } finally {
        this.inflight.delete(key);
      }
    })();
    this.inflight.set(key, job);
    return job;
  }

  dispose(): void {
    this.disposed = true;
    for (const thumbnail of this.cache.values()) {
      URL.revokeObjectURL(thumbnail.url);
    }
    this.cache.clear();
    this.inflight.clear();
  }
}
