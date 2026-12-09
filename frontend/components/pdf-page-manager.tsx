"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import type { PDFDocumentProxy } from "pdfjs-dist";
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  ArrowUpDown,
  Check,
  CheckCircle2,
  Clock,
  CloudUpload,
  Download,
  FilePlus2,
  FileText,
  Grid2x2,
  GripVertical,
  Info,
  LayoutList,
  Loader2,
  Redo2,
  RotateCcw,
  RotateCw,
  ShieldCheck,
  Sparkles,
  SquarePlus,
  Trash2,
  Undo2,
  XCircle,
} from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";
import { toast } from "sonner";

import { JobStatusBadge } from "@/components/job-status-badge";
import { UploadDropzone } from "@/components/upload-dropzone";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { downloadJobFile } from "@/lib/api";
import { isTerminalStatus } from "@/lib/job-status";
import {
  buildManifest,
  initialHistory,
  ORGANIZER_ACCEPTED_EXTENSIONS,
  organizerHistoryReducer,
  type OrganizerPage,
} from "@/lib/pdf-page-state";
import {
  loadImageElement,
  openPdfDocument,
  ThumbnailStore,
  type ThumbnailSource,
} from "@/lib/pdf-thumbnails";
import { TOOL_ICONS } from "@/lib/tools";
import { cn, extensionOf, formatBytes } from "@/lib/utils";
import { cancelJob, createConversion, getJob } from "@/services/conversions";
import { findTool, getFormats } from "@/services/formats";
import { usePendingFileStore } from "@/store/pending-file";

const ORGANIZER_TOOL_ID = "organize-pdf";
const MAX_ORGANIZED_PAGES = 3000;
const MAX_SOURCE_FILES = 10;
const ACCEPTED_EXTENSIONS = ORGANIZER_ACCEPTED_EXTENSIONS;
const GRID_CLASSES = "grid grid-cols-2 gap-3 sm:grid-cols-3 md:grid-cols-4 2xl:grid-cols-5";

// Stable ids keep selections and drag targets attached to the same page after
// reordering. They are local to the browser session only.
let pageCounter = 0;
let sourceCounter = 0;

function createPageId(): string {
  pageCounter += 1;
  return `page-${pageCounter}`;
}

function createSourceUid(): string {
  sourceCounter += 1;
  return `source-${sourceCounter}`;
}

function introFor(toolId: string): string {
  switch (toolId) {
    case "remove-pages":
      return "Klik halaman yang ingin dihapus, atau pilih beberapa halaman lalu hapus sekaligus. Urutan, rotasi, dan sisipan juga bisa diatur dari pratinjau yang sama.";
    case "reorder-pdf":
      return "Tarik halaman ke posisi baru atau gunakan tombol panah. Halaman juga bisa dihapus, diputar, dan disisipkan dari PDF atau gambar lain.";
    case "rotate-pdf":
      return "Pilih halaman lalu putar ke kiri atau kanan. Anda juga bisa mengurutkan ulang, menghapus, dan menyisipkan halaman sebelum menyimpan PDF baru.";
    default:
      return "Hapus, urutkan ulang, putar, dan sisipkan halaman PDF dengan pratinjau visual. Semua perubahan diterapkan ke PDF baru tanpa mengubah berkas asli.";
  }
}

interface SourceRecord {
  uid: string;
  file: File;
  kind: "pdf" | "image";
  status: "loading" | "ready" | "error";
  document?: PDFDocumentProxy;
  image?: HTMLImageElement;
  objectUrl?: string;
  pageCount: number;
  error?: string;
}

interface Session {
  sources: SourceRecord[];
  pages: OrganizerPage[];
}

function pagesForPdf(source: SourceRecord, count: number): OrganizerPage[] {
  return Array.from({ length: count }, (_, index) => ({
    id: createPageId(),
    sourceUid: source.uid,
    page: index + 1,
    rotate: 0 as const,
  }));
}

export function PdfPageManager({ toolId }: { toolId: string }) {
  const formatsQuery = useQuery({ queryKey: ["formats"], queryFn: getFormats, staleTime: 60_000 });
  const requestedTool = findTool(formatsQuery.data, toolId);
  const organizerTool = findTool(formatsQuery.data, ORGANIZER_TOOL_ID);
  const maxUploadMb = formatsQuery.data?.capabilities.limits.max_upload_mb ?? 200;
  const available = organizerTool?.available ?? false;

  const [pick, setPick] = useState<File[]>([]);
  const [starting, setStarting] = useState(false);
  const [startError, setStartError] = useState<string | null>(null);
  const [session, setSession] = useState<Session | null>(null);
  const [sessionKey, setSessionKey] = useState(0);
  const documents = useRef<Set<PDFDocumentProxy>>(new Set());

  useEffect(() => {
    const tracked = documents.current;
    return () => {
      for (const document of tracked) void document.destroy();
      tracked.clear();
    };
  }, []);

  const maxSizeBytes = maxUploadMb * 1024 * 1024;

  const beginSession = useCallback(
    async (file: File) => {
      if (starting) return;
      if (extensionOf(file.name) !== "pdf") {
        const message = "Berkas pertama harus berupa PDF.";
        setStartError(message);
        toast.error(message);
        return;
      }
      if (file.size === 0) {
        const message = `${file.name}: berkas kosong.`;
        setStartError(message);
        toast.error(message);
        return;
      }
      if (file.size > maxSizeBytes) {
        const message = `${file.name}: melebihi batas ${maxUploadMb} MB.`;
        setStartError(message);
        toast.error(message);
        return;
      }

      setStarting(true);
      setStartError(null);
      try {
        const document = await openPdfDocument(file);
        if (document.numPages === 0) {
          await document.destroy();
          throw new Error("PDF ini tidak memiliki halaman yang bisa diatur.");
        }
        documents.current.add(document);
        const source: SourceRecord = {
          uid: createSourceUid(),
          file,
          kind: "pdf",
          status: "ready",
          document,
          pageCount: document.numPages,
        };
        setSession({ sources: [source], pages: pagesForPdf(source, document.numPages) });
        setSessionKey((value) => value + 1);
        setPick([]);
      } catch (error) {
        setStartError(
          error instanceof Error
            ? error.message
            : "PDF tidak dapat dibaca. Berkas mungkin rusak atau terenkripsi.",
        );
      } finally {
        setStarting(false);
      }
    },
    [maxSizeBytes, maxUploadMb, starting],
  );

  useEffect(() => {
    if (!formatsQuery.data || session || starting) return;
    const pending = usePendingFileStore.getState().consume();
    if (pending && extensionOf(pending.name) === "pdf") {
      setPick([pending]);
      void beginSession(pending);
    }
    // Run once after the catalog (and therefore the upload limit) is known.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [formatsQuery.data]);

  function resetSession() {
    for (const document of documents.current) void document.destroy();
    documents.current.clear();
    setSession(null);
    setStartError(null);
    setPick([]);
  }

  const Icon = TOOL_ICONS[toolId] ?? TOOL_ICONS[ORGANIZER_TOOL_ID] ?? FileText;
  const title = requestedTool?.label ?? organizerTool?.label ?? "Atur Halaman PDF";

  if (formatsQuery.isLoading) {
    return (
      <div className="container max-w-7xl py-10">
        <Skeleton className="h-8 w-64" />
        <Skeleton className="mt-3 h-4 w-96" />
        <Skeleton className="mt-8 h-96" />
      </div>
    );
  }

  if (formatsQuery.isError) {
    return (
      <div className="container max-w-3xl py-16">
        <div className="rounded-xl border border-destructive/30 bg-destructive/5 p-6 text-center">
          <AlertTriangle className="mx-auto h-8 w-8 text-destructive" />
          <h1 className="mt-3 text-lg font-semibold">Backend tidak dapat dihubungi</h1>
          <p className="mt-2 text-sm text-muted-foreground">
            {(formatsQuery.error as Error).message}
          </p>
          <Button className="mt-4" onClick={() => void formatsQuery.refetch()}>
            Coba lagi
          </Button>
        </div>
      </div>
    );
  }

  return (
    <div className="container max-w-7xl pt-8 pb-28 sm:pt-10 lg:pb-10">
      <Link
        href="/tools"
        className="inline-flex items-center gap-1.5 text-sm text-muted-foreground hover:text-foreground"
      >
        <ArrowLeft className="h-4 w-4" /> Semua alat
      </Link>

      <div className="mt-5 flex flex-wrap items-start gap-4">
        <span className="grid h-12 w-12 place-items-center rounded-xl bg-primary/10 text-primary">
          <Icon className="h-6 w-6" aria-hidden />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="text-2xl font-semibold tracking-tight sm:text-3xl">{title}</h1>
            <span className="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">
              PDF
            </span>
          </div>
          <p className="mt-1 max-w-3xl text-sm text-muted-foreground">{introFor(toolId)}</p>
        </div>
      </div>

      {!available && (
        <div
          role="alert"
          className="mt-6 flex items-start gap-3 rounded-lg border border-amber-500/30 bg-amber-500/5 p-4 text-sm"
        >
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
          <div>
            <p className="font-medium">Pengelola halaman belum tersedia di server</p>
            <p className="text-muted-foreground">
              {organizerTool?.unavailable_reason ??
                "Alat Atur Halaman PDF tidak terdaftar pada backend ini."}
            </p>
          </div>
        </div>
      )}

      {!session ? (
        <Card className="mt-8">
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <span className="grid h-6 w-6 place-items-center rounded-full bg-primary/10 text-xs font-semibold text-primary">
                1
              </span>
              Unggah PDF
            </CardTitle>
            <CardDescription>
              Pilih satu PDF untuk dibuka di pengelola halaman. Setelah terbuka, Anda bisa
              menambahkan PDF atau gambar lain sebagai halaman baru.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <UploadDropzone
              files={pick}
              onFilesChange={(files) => {
                setPick(files);
                const file = files[0];
                if (file) void beginSession(file);
              }}
              extensions={[".pdf"]}
              maxFiles={1}
              maxSizeMb={maxUploadMb}
              disabled={!available || starting}
            />
            {starting && (
              <div className="flex items-center gap-3 rounded-lg border bg-muted/30 p-3 text-sm">
                <Loader2 className="h-5 w-5 animate-spin text-primary" />
                <div>
                  <p className="font-medium">Membaca dokumen PDF…</p>
                  <p className="text-xs text-muted-foreground">
                    Halaman akan ditampilkan sebagai pratinjau setelah dokumen siap.
                  </p>
                </div>
              </div>
            )}
            {startError && (
              <div
                role="alert"
                className="flex items-start gap-2 rounded-lg border border-destructive/30 bg-destructive/5 p-3 text-sm text-destructive"
              >
                <XCircle className="mt-0.5 h-4 w-4 shrink-0" />
                <div className="flex-1">
                  <p>{startError}</p>
                  {pick[0] && (
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      className="mt-2"
                      onClick={() => void beginSession(pick[0])}
                      disabled={starting}
                    >
                      <RotateCcw className="h-3.5 w-3.5" /> Coba lagi
                    </Button>
                  )}
                </div>
              </div>
            )}
            <div className="flex items-start gap-2 text-xs text-muted-foreground">
              <ShieldCheck className="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-500" />
              Berkas hanya diproses di server ini dan dihapus otomatis setelah masa berlaku.
              Hasil berupa PDF baru; berkas asli tidak diubah.
            </div>
          </CardContent>
        </Card>
      ) : (
        <OrganizerWorkspace
          key={sessionKey}
          initialSources={session.sources}
          initialPages={session.pages}
          maxUploadMb={maxUploadMb}
          maxFiles={Math.min(MAX_SOURCE_FILES, organizerTool?.max_files ?? MAX_SOURCE_FILES)}
          onReset={resetSession}
          onTrackDocument={(document) => documents.current.add(document)}
        />
      )}
    </div>
  );
}

function OrganizerWorkspace({
  initialSources,
  initialPages,
  maxUploadMb,
  maxFiles,
  onReset,
  onTrackDocument,
}: {
  initialSources: SourceRecord[];
  initialPages: OrganizerPage[];
  maxUploadMb: number;
  maxFiles: number;
  onReset: () => void;
  onTrackDocument: (document: PDFDocumentProxy) => void;
}) {
  const [sources, setSources] = useState<SourceRecord[]>(initialSources);
  const [history, dispatch] = useReducer(organizerHistoryReducer, initialPages, initialHistory);
  const pages = history.present;
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [view, setView] = useState<"grid" | "list">("grid");
  const [adding, setAdding] = useState(0);
  const [dragId, setDragId] = useState<string | null>(null);
  const [dropHint, setDropHint] = useState<{ targetId: string; after: boolean } | null>(null);
  const [jobId, setJobId] = useState<string | null>(null);
  const [elapsed, setElapsed] = useState(0);
  const [downloading, setDownloading] = useState(false);
  const fileInput = useRef<HTMLInputElement | null>(null);
  const selectAllRef = useRef<HTMLInputElement | null>(null);
  const notified = useRef<string | null>(null);
  const submittedPages = useRef<OrganizerPage[] | null>(null);
  const store = useMemo(() => new ThumbnailStore(), []);
  const sourcesRef = useRef(sources);
  sourcesRef.current = sources;

  const sourceByUid = useMemo(
    () => new Map(sources.map((source) => [source.uid, source])),
    [sources],
  );

  const selectedPages = useMemo(
    () => pages.filter((page) => selected.has(page.id)),
    [pages, selected],
  );
  const allSelected = pages.length > 0 && selectedPages.length === pages.length;
  const someSelected = selectedPages.length > 0 && !allSelected;

  useEffect(() => {
    if (selectAllRef.current) selectAllRef.current.indeterminate = someSelected;
  }, [someSelected]);

  useEffect(() => {
    return () => {
      store.dispose();
      for (const source of sourcesRef.current) {
        if (source.objectUrl) URL.revokeObjectURL(source.objectUrl);
      }
    };
  }, [store]);

  const jobQuery = useQuery({
    queryKey: ["conversion", jobId],
    queryFn: () => getJob(jobId as string),
    enabled: Boolean(jobId),
    refetchInterval: (query) =>
      isTerminalStatus(query.state.data?.status) ? false : 700,
  });
  const job = jobQuery.data;

  const cancelMutation = useMutation({
    mutationFn: () => cancelJob(jobId as string),
    onSuccess: () => void jobQuery.refetch(),
    onError: (error: Error) => {
      toast.error("Tidak dapat membatalkan pekerjaan", { description: error.message });
    },
  });

  useEffect(() => {
    if (!jobId) return;
    setElapsed(0);
    const timer = window.setInterval(() => setElapsed((value) => value + 1), 1000);
    return () => window.clearInterval(timer);
  }, [jobId]);

  useEffect(() => {
    if (!job) return;
    if (job.status === "completed" && notified.current !== job.id) {
      notified.current = job.id;
      toast.success("PDF berhasil disusun", { description: job.output_filename ?? undefined });
    }
    if (job.status === "failed" && notified.current !== job.id) {
      notified.current = job.id;
      toast.error("PDF gagal disusun", { description: job.error_message ?? undefined });
    }
  }, [job]);

  function toggleSelected(id: string) {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  function toggleAll() {
    setSelected(allSelected ? new Set() : new Set(pages.map((page) => page.id)));
  }

  function removePages(ids: string[]) {
    if (ids.length === 0) return;
    if (ids.length >= pages.length) {
      toast.error("PDF harus memiliki minimal satu halaman.");
      return;
    }
    dispatch({ type: "remove", ids });
    setSelected((current) => {
      const next = new Set(current);
      for (const id of ids) next.delete(id);
      return next;
    });
  }

  function rotatePages(ids: string[], delta: 90 | -90) {
    if (ids.length === 0) return;
    dispatch({ type: "rotate", ids, delta });
  }

  function addBlankPage() {
    const anchorId = selectedPages[selectedPages.length - 1]?.id ?? null;
    dispatch({
      type: "insert",
      anchorId,
      pages: [
        {
          id: createPageId(),
          sourceUid: null,
          page: 1,
          rotate: 0,
          blankWidth: 595.28,
          blankHeight: 841.89,
        },
      ],
    });
  }

  function reverseOrder() {
    dispatch({ type: "reverse" });
  }

  function restoreOriginal() {
    dispatch({ type: "restore" });
    setSelected(new Set());
  }

  async function handleAddFiles(fileList: File[]) {
    const remainingFiles = Math.max(0, maxFiles - sources.length);
    if (remainingFiles === 0) {
      toast.error(`Maksimal ${maxFiles} berkas untuk pengelola halaman ini.`);
      return;
    }
    const candidates = fileList.slice(0, remainingFiles);
    if (fileList.length > remainingFiles) {
      toast.error(`Maksimal ${maxFiles} berkas. Beberapa berkas tidak ditambahkan.`);
    }

    const invalid: string[] = [];
    const accepted: File[] = [];
    for (const file of candidates) {
      if (!ACCEPTED_EXTENSIONS.includes(`.${extensionOf(file.name)}`)) {
        invalid.push(`${file.name}: format tidak didukung`);
      } else if (file.size === 0) {
        invalid.push(`${file.name}: berkas kosong`);
      } else if (file.size > maxUploadMb * 1024 * 1024) {
        invalid.push(`${file.name}: melebihi ${maxUploadMb} MB`);
      } else {
        accepted.push(file);
      }
    }
    if (invalid.length > 0) {
      toast.error("Beberapa berkas tidak dapat ditambahkan", {
        description: invalid.slice(0, 3).join(" • "),
      });
    }
    if (accepted.length === 0) return;

    let anchorId = selectedPages[selectedPages.length - 1]?.id ?? null;
    let totalPages = pages.length;

    for (const file of accepted) {
      const placeholder: SourceRecord = {
        uid: createSourceUid(),
        file,
        kind: extensionOf(file.name) === "pdf" ? "pdf" : "image",
        status: "loading",
        pageCount: 0,
      };
      setSources((current) => [...current, placeholder]);
      setAdding((value) => value + 1);
      try {
        if (placeholder.kind === "pdf") {
          const document = await openPdfDocument(file);
          onTrackDocument(document);
          if (document.numPages === 0) {
            await document.destroy();
            throw new Error("PDF tidak memiliki halaman.");
          }
          const remainingBudget = Math.max(0, MAX_ORGANIZED_PAGES - totalPages);
          const count = Math.min(document.numPages, remainingBudget);
          if (count < document.numPages) {
            toast.error(
              `Hanya ${count} dari ${document.numPages} halaman "${file.name}" yang disisipkan karena batas ${MAX_ORGANIZED_PAGES} halaman.`,
            );
          }
          setSources((current) =>
            current.map((source) =>
              source.uid === placeholder.uid
                ? { ...source, status: "ready", document, pageCount: document.numPages }
                : source,
            ),
          );
          if (count > 0) {
            const group = pagesForPdf(placeholder, count);
            dispatch({ type: "insert", pages: group, anchorId });
            anchorId = group[group.length - 1]?.id ?? anchorId;
            totalPages += count;
          }
        } else {
          const loaded = await loadImageElement(file);
          if (!loaded.width || !loaded.height) {
            URL.revokeObjectURL(loaded.url);
            throw new Error("Gambar tidak memiliki ukuran yang dapat dibaca.");
          }
          if (totalPages >= MAX_ORGANIZED_PAGES) {
            URL.revokeObjectURL(loaded.url);
            toast.error(`Batas ${MAX_ORGANIZED_PAGES} halaman sudah tercapai.`);
            setSources((current) => current.filter((source) => source.uid !== placeholder.uid));
            continue;
          }
          setSources((current) =>
            current.map((source) =>
              source.uid === placeholder.uid
                ? {
                    ...source,
                    status: "ready",
                    image: loaded.image,
                    objectUrl: loaded.url,
                    pageCount: 1,
                  }
                : source,
            ),
          );
          const page: OrganizerPage = {
            id: createPageId(),
            sourceUid: placeholder.uid,
            page: 1,
            rotate: 0,
          };
          dispatch({ type: "insert", pages: [page], anchorId });
          anchorId = page.id;
          totalPages += 1;
        }
      } catch (error) {
        setSources((current) => current.filter((source) => source.uid !== placeholder.uid));
        toast.error("Berkas tidak dapat dibaca", {
          description: `${file.name}: ${
            error instanceof Error ? error.message : "format atau isi berkas tidak didukung."
          }`,
        });
      } finally {
        setAdding((value) => Math.max(0, value - 1));
      }
    }
  }

  const mutation = useMutation({
    mutationFn: () => {
      if (pages.length === 0) throw new Error("PDF harus memiliki minimal satu halaman.");
      if (adding > 0) throw new Error("Tunggu hingga semua berkas selesai dibaca.");
      const { entries, sourceIndices } = buildManifest(
        pages,
        sources.map((source) => source.uid),
      );
      const files = sourceIndices.map((index) => sources[index].file);
      if (files.length === 0) throw new Error("Tidak ada berkas yang bisa dikirim.");
      return createConversion({
        tool: ORGANIZER_TOOL_ID,
        files,
        options: { operations: { pages: entries } },
      });
    },
    onSuccess: (created) => {
      notified.current = null;
      submittedPages.current = pages;
      setJobId(created.id);
    },
    onError: (error: Error) => {
      toast.error("Tidak dapat memulai penyusunan PDF", { description: error.message });
    },
  });

  const busy = job?.status === "queued" || job?.status === "processing" || mutation.isPending;
  const canSubmit = pages.length > 0 && adding === 0 && !busy;

  // A completed download only matches the layout that produced it. Once the
  // page list changes, drop the old job so the status card cannot offer a
  // stale PDF that no longer matches what is on screen.
  useEffect(() => {
    if (!submittedPages.current || pages === submittedPages.current) return;
    submittedPages.current = null;
    setJobId(null);
  }, [pages]);

  function submit() {
    if (!canSubmit) return;
    setJobId(null);
    mutation.mutate();
  }

  useEffect(() => {
    function handleKeyDown(event: KeyboardEvent) {
      const target = event.target as HTMLElement | null;
      if (target && ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName)) {
        return;
      }
      if (busy) return;
      const modifier = event.ctrlKey || event.metaKey;
      if (modifier && event.key.toLowerCase() === "z") {
        event.preventDefault();
        dispatch({ type: event.shiftKey ? "redo" : "undo" });
        return;
      }
      if (modifier && event.key.toLowerCase() === "y") {
        event.preventDefault();
        dispatch({ type: "redo" });
        return;
      }
      if ((event.key === "Delete" || event.key === "Backspace") && selectedPages.length > 0) {
        event.preventDefault();
        removePages(selectedPages.map((page) => page.id));
      }
    }
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
    // The handler uses the latest page list through the effect dependencies.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [busy, selectedPages, pages]);

  async function handleDownload() {
    if (!job?.download_url) return;
    setDownloading(true);
    try {
      await downloadJobFile(job.download_url, job.output_filename || "organized.pdf");
    } catch (error) {
      toast.error("Unduhan gagal", { description: (error as Error).message });
    } finally {
      setDownloading(false);
    }
  }

  const submitLabel = "Simpan PDF";

  return (
    <>
      <div className="mt-8 grid items-start gap-6 xl:grid-cols-[minmax(0,1fr)_340px]">
        <div className="min-w-0 space-y-4">
          <Card>
            <CardContent className="space-y-3 p-3">
              <div className="flex flex-wrap items-center gap-1.5">
                <Button
                  type="button"
                  size="sm"
                  onClick={() => fileInput.current?.click()}
                  disabled={busy || adding > 0 || sources.length >= maxFiles}
                >
                  <FilePlus2 className="h-4 w-4" /> Tambah halaman
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={addBlankPage}
                  disabled={busy || adding > 0}
                >
                  <SquarePlus className="h-4 w-4" /> Halaman kosong
                </Button>
                <input
                  ref={fileInput}
                  type="file"
                  multiple
                  accept={ACCEPTED_EXTENSIONS.join(",")}
                  className="hidden"
                  onChange={(event) => {
                    const files = Array.from(event.target.files ?? []);
                    event.target.value = "";
                    if (files.length > 0) void handleAddFiles(files);
                  }}
                />

                <span className="mx-1 h-6 w-px bg-border" aria-hidden />

                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  title="Undo (Ctrl+Z)"
                  aria-label="Undo"
                  onClick={() => dispatch({ type: "undo" })}
                  disabled={busy || history.past.length === 0}
                >
                  <Undo2 className="h-4 w-4" />
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  title="Redo (Ctrl+Shift+Z)"
                  aria-label="Redo"
                  onClick={() => dispatch({ type: "redo" })}
                  disabled={busy || history.future.length === 0}
                >
                  <Redo2 className="h-4 w-4" />
                </Button>

                <span className="mx-1 h-6 w-px bg-border" aria-hidden />

                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  title="Putar halaman terpilih ke kiri"
                  aria-label="Putar halaman terpilih ke kiri"
                  onClick={() => rotatePages(selectedPages.map((page) => page.id), -90)}
                  disabled={busy || selectedPages.length === 0}
                >
                  <RotateCcw className="h-4 w-4" />
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  title="Putar halaman terpilih ke kanan"
                  aria-label="Putar halaman terpilih ke kanan"
                  onClick={() => rotatePages(selectedPages.map((page) => page.id), 90)}
                  disabled={busy || selectedPages.length === 0}
                >
                  <RotateCw className="h-4 w-4" />
                </Button>

                <div className="ml-auto flex items-center rounded-lg border p-0.5">
                  <button
                    type="button"
                    aria-label="Tampilan kisi"
                    aria-pressed={view === "grid"}
                    onClick={() => setView("grid")}
                    className={cn(
                      "grid h-7 w-8 place-items-center rounded-md text-muted-foreground transition-colors hover:text-foreground",
                      view === "grid" && "bg-muted text-foreground",
                    )}
                  >
                    <Grid2x2 className="h-4 w-4" />
                  </button>
                  <button
                    type="button"
                    aria-label="Tampilan daftar"
                    aria-pressed={view === "list"}
                    onClick={() => setView("list")}
                    className={cn(
                      "grid h-7 w-8 place-items-center rounded-md text-muted-foreground transition-colors hover:text-foreground",
                      view === "list" && "bg-muted text-foreground",
                    )}
                  >
                    <LayoutList className="h-4 w-4" />
                  </button>
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-x-3 gap-y-2 border-t pt-3">
                <label className="flex cursor-pointer select-none items-center gap-2 text-xs font-medium">
                  <span className="relative grid h-4 w-4 place-items-center">
                    <input
                      ref={selectAllRef}
                      type="checkbox"
                      checked={allSelected}
                      onChange={toggleAll}
                      disabled={busy || pages.length === 0}
                      className="peer h-4 w-4 appearance-none rounded border border-input bg-card checked:border-primary checked:bg-primary disabled:opacity-50"
                      aria-label="Pilih semua halaman"
                    />
                    <Check className="pointer-events-none absolute h-3 w-3 text-primary-foreground opacity-0 peer-checked:opacity-100" />
                  </span>
                  Pilih semua
                </label>

                {selectedPages.length > 0 && (
                  <span className="rounded-full bg-primary/10 px-2 py-0.5 text-[11px] font-medium text-primary">
                    {selectedPages.length} dipilih
                  </span>
                )}

                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="text-destructive hover:text-destructive"
                  onClick={() => removePages(selectedPages.map((page) => page.id))}
                  disabled={busy || selectedPages.length === 0}
                >
                  <Trash2 className="h-4 w-4" /> Hapus terpilih
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={reverseOrder}
                  disabled={busy || pages.length < 2}
                >
                  <ArrowUpDown className="h-4 w-4" /> Balik urutan
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={restoreOriginal}
                  disabled={busy || pages === history.initial}
                >
                  <RotateCcw className="h-4 w-4" /> Pulihkan asli
                </Button>

                <span className="ml-auto flex items-center gap-2 text-[11px] text-muted-foreground">
                  {adding > 0 && (
                    <span className="flex items-center gap-1.5 text-primary">
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      Membaca {adding} berkas…
                    </span>
                  )}
                  <span>
                    {pages.length} halaman · {sources.length}/{maxFiles} berkas
                  </span>
                </span>
              </div>
            </CardContent>
          </Card>

          {adding > 0 && pages.length > 0 && (
            <div className="flex items-center gap-2 rounded-lg border border-primary/20 bg-primary/5 px-3 py-2 text-xs text-primary">
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
              Halaman dari berkas baru akan muncul di sini setelah selesai dibaca.
            </div>
          )}

          <div className={view === "grid" ? GRID_CLASSES : "space-y-2"}>
            {pages.map((page, index) => (
              <PageTile
                key={page.id}
                page={page}
                index={index}
                total={pages.length}
                view={view}
                selected={selected.has(page.id)}
                source={page.sourceUid ? sourceByUid.get(page.sourceUid) : undefined}
                store={store}
                busy={busy}
                dragging={dragId === page.id}
                dropTarget={dropHint?.targetId === page.id}
                dropAfter={dropHint?.targetId === page.id ? dropHint.after : undefined}
                onToggle={() => toggleSelected(page.id)}
                onRemove={() => removePages([page.id])}
                onRotate={(delta) => rotatePages([page.id], delta)}
                onMove={(direction) => {
                  const target = pages[index + direction];
                  if (!target) return;
                  dispatch({
                    type: "move",
                    id: page.id,
                    targetId: target.id,
                    after: direction > 0,
                  });
                }}
                onDragStart={(event) => {
                  event.dataTransfer.effectAllowed = "move";
                  event.dataTransfer.setData("text/plain", page.id);
                  setDragId(page.id);
                }}
                onDragOver={(event) => {
                  event.preventDefault();
                  event.dataTransfer.dropEffect = "move";
                  const rect = event.currentTarget.getBoundingClientRect();
                  const after =
                    view === "grid"
                      ? event.clientX > rect.left + rect.width / 2
                      : event.clientY > rect.top + rect.height / 2;
                  setDropHint({ targetId: page.id, after });
                }}
                onDrop={(event) => {
                  event.preventDefault();
                  if (!dragId || dragId === page.id) {
                    setDragId(null);
                    setDropHint(null);
                    return;
                  }
                  const rect = event.currentTarget.getBoundingClientRect();
                  const after =
                    view === "grid"
                      ? event.clientX > rect.left + rect.width / 2
                      : event.clientY > rect.top + rect.height / 2;
                  dispatch({ type: "move", id: dragId, targetId: page.id, after });
                  setDragId(null);
                  setDropHint(null);
                }}
                onDragEnd={() => {
                  setDragId(null);
                  setDropHint(null);
                }}
              />
            ))}
          </div>

          <p className="flex items-start gap-1.5 text-[11px] text-muted-foreground">
            <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            Tarik kartu halaman untuk mengubah urutan, atau gunakan tombol panah. Klik kartu
            untuk memilih; Ctrl+Z / Ctrl+Shift+Z membatalkan atau mengulang perubahan.
          </p>
        </div>

        <aside className="space-y-4 xl:sticky xl:top-24">
          <Card>
            <CardHeader className="pb-3">
              <CardTitle className="text-base">Simpan hasil</CardTitle>
              <CardDescription>
                {pages.length} halaman siap disusun menjadi PDF baru.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-3">
              <dl className="space-y-1.5 rounded-lg bg-muted/40 p-3 text-xs">
                <div className="flex justify-between gap-3">
                  <dt className="text-muted-foreground">Jumlah halaman</dt>
                  <dd className="font-medium">{pages.length}</dd>
                </div>
                <div className="flex justify-between gap-3">
                  <dt className="text-muted-foreground">Dipilih</dt>
                  <dd className="font-medium">{selectedPages.length}</dd>
                </div>
                <div className="flex justify-between gap-3">
                  <dt className="text-muted-foreground">Berkas sumber</dt>
                  <dd className="font-medium">{sources.length}</dd>
                </div>
              </dl>

              <Button className="w-full" onClick={submit} disabled={!canSubmit}>
                {busy ? (
                  <Loader2 className="h-4 w-4 animate-spin" />
                ) : (
                  <Sparkles className="h-4 w-4" />
                )}
                {mutation.isPending
                  ? "Mengunggah…"
                  : job?.status === "queued"
                    ? "Dalam antrean…"
                    : job?.status === "processing"
                      ? "Memproses…"
                      : submitLabel}
              </Button>

              <p className="flex items-start gap-1.5 text-[11px] text-muted-foreground">
                <ShieldCheck className="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-500" />
                PDF asli tidak diubah. Gambar yang disisipkan ditempatkan pada halaman A4 dengan
                rasio aspek dipertahankan.
              </p>

              {sources.length > 0 && (
                <details className="rounded-lg border bg-muted/20 p-2.5 text-xs">
                  <summary className="cursor-pointer font-medium">
                    Berkas sumber ({sources.length})
                  </summary>
                  <ul className="mt-2 space-y-1.5">
                    {sources.map((source) => (
                      <li key={source.uid} className="flex items-center justify-between gap-2">
                        <span className="min-w-0 flex-1 truncate" title={source.file.name}>
                          {source.file.name}
                        </span>
                        <span className="shrink-0 text-[10px] text-muted-foreground">
                          {source.status === "loading"
                            ? "memuat…"
                            : source.status === "error"
                              ? "gagal"
                              : source.kind === "pdf"
                                ? `${source.pageCount} hal.`
                                : "gambar"}
                        </span>
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </CardContent>
          </Card>

          {(jobId || mutation.isPending) && (
            <Card>
              <CardHeader className="pb-3">
                <CardTitle className="text-base">Status pekerjaan</CardTitle>
              </CardHeader>
              <CardContent>
                {mutation.isPending && (
                  <div className="flex items-center gap-3 text-sm">
                    <Loader2 className="h-5 w-5 animate-spin text-primary" />
                    <div>
                      <p className="font-medium">Mengunggah berkas…</p>
                      <p className="text-xs text-muted-foreground">
                        Menunggu server memulai pekerjaan.
                      </p>
                    </div>
                  </div>
                )}

                {jobId && !job && jobQuery.isError && (
                  <div className="space-y-3">
                    <div className="rounded-lg border border-destructive/30 bg-destructive/5 p-3 text-sm text-destructive">
                      <p className="font-medium">Status pekerjaan tidak dapat dimuat.</p>
                      <p className="mt-1 text-xs">{(jobQuery.error as Error).message}</p>
                    </div>
                    <Button
                      variant="outline"
                      className="w-full"
                      onClick={() => void jobQuery.refetch()}
                    >
                      <RotateCcw className="h-4 w-4" /> Coba muat status lagi
                    </Button>
                  </div>
                )}

                {job && (
                  <div className="animate-fade-in space-y-3">
                    <div className="flex items-center justify-between gap-2">
                      <JobStatusBadge status={job.status} />
                      {(job.status === "queued" || job.status === "processing") && (
                        <span className="flex items-center gap-1 text-xs text-muted-foreground">
                          <Clock className="h-3.5 w-3.5" /> {elapsed} detik
                        </span>
                      )}
                    </div>

                    {(job.status === "queued" || job.status === "processing") && (
                      <div className="space-y-2">
                        <div className="h-1.5 overflow-hidden rounded-full bg-muted">
                          <div className="h-full w-1/3 animate-shimmer rounded-full bg-primary/70" />
                        </div>
                        <p className="text-sm text-muted-foreground">
                          {job.status === "queued"
                            ? "Menunggu slot konversi kosong. Halaman ini memperbarui sendiri."
                            : "Halaman sedang disusun di server. Halaman ini memperbarui sendiri."}
                        </p>
                        <Button
                          variant="outline"
                          className="w-full"
                          onClick={() => cancelMutation.mutate()}
                          disabled={cancelMutation.isPending}
                        >
                          {cancelMutation.isPending ? (
                            <Loader2 className="h-4 w-4 animate-spin" />
                          ) : (
                            <XCircle className="h-4 w-4" />
                          )}
                          Batalkan
                        </Button>
                      </div>
                    )}

                    {job.status === "cancelled" && (
                      <div className="space-y-3">
                        <div className="rounded-lg border border-muted bg-muted/30 p-3 text-sm">
                          Penyusunan PDF dibatalkan. Halaman Anda masih ada di sini.
                        </div>
                        <Button className="w-full" onClick={submit} disabled={!canSubmit}>
                          <Sparkles className="h-4 w-4" /> Coba lagi
                        </Button>
                      </div>
                    )}

                    {job.status === "completed" && (
                      <div className="space-y-3">
                        <div className="flex items-start gap-2 rounded-lg border border-emerald-500/30 bg-emerald-500/5 p-3">
                          <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-emerald-600" />
                          <div className="min-w-0">
                            <p className="truncate text-sm font-medium">
                              {job.output_filename ?? "PDF hasil"}
                            </p>
                            <p className="text-xs text-muted-foreground">
                              {formatBytes(job.output_size)} · PDF
                              {job.page_count ? ` · ${job.page_count} halaman` : ""}
                            </p>
                          </div>
                        </div>
                        <Button
                          className="w-full"
                          onClick={() => void handleDownload()}
                          disabled={downloading || !job.download_url}
                        >
                          {downloading ? (
                            <Loader2 className="h-4 w-4 animate-spin" />
                          ) : (
                            <Download className="h-4 w-4" />
                          )}
                          Unduh hasil
                        </Button>
                        <Button
                          variant="outline"
                          className="w-full"
                          onClick={onReset}
                          disabled={busy}
                        >
                          <CloudUpload className="h-4 w-4" /> Kelola PDF lain
                        </Button>
                      </div>
                    )}

                    {job.status === "failed" && (
                      <div className="space-y-3">
                        <div className="rounded-lg border border-destructive/30 bg-destructive/5 p-3 text-sm text-destructive">
                          {job.error_message ?? "PDF gagal disusun."}
                        </div>
                        <Button
                          variant="outline"
                          className="w-full"
                          onClick={submit}
                          disabled={!canSubmit}
                        >
                          <RotateCcw className="h-4 w-4" /> Coba lagi
                        </Button>
                      </div>
                    )}

                    {job.status === "expired" && (
                      <div className="space-y-2 rounded-lg border border-amber-500/30 bg-amber-500/5 p-3 text-sm">
                        Hasil sudah dihapus karena melewati masa penyimpanan.
                      </div>
                    )}

                    {job.warnings.length > 0 && (
                      <details className="rounded-lg bg-muted/50 p-3 text-xs">
                        <summary className="cursor-pointer font-medium">
                          Catatan hasil ({job.warnings.length})
                        </summary>
                        <ul className="mt-2 list-disc space-y-1.5 pl-4 text-muted-foreground">
                          {job.warnings.map((warning, index) => (
                            <li key={index}>{warning}</li>
                          ))}
                        </ul>
                      </details>
                    )}

                    <Button
                      variant="ghost"
                      className="w-full"
                      onClick={onReset}
                      disabled={busy}
                    >
                      Berkas lain
                    </Button>
                  </div>
                )}
              </CardContent>
            </Card>
          )}

          {!jobId && !mutation.isPending && (
            <div className="rounded-lg border bg-card/60 p-4 text-xs text-muted-foreground">
              <p className="flex items-start gap-1.5">
                <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                Semua halaman diproses dalam satu dokumen. Hapus halaman dengan tombol tempat
                sampah pada kartu, atau pilih beberapa halaman lalu gunakan “Hapus terpilih”.
              </p>
            </div>
          )}
        </aside>
      </div>

      <div className="fixed inset-x-3 bottom-3 z-30 flex items-center gap-3 rounded-xl border bg-background/95 p-2.5 shadow-lg backdrop-blur sm:p-3 xl:hidden">
        <div className="min-w-0 flex-1 text-xs text-muted-foreground">
          <p className="truncate font-medium text-foreground">{pages.length} halaman</p>
          <p className="truncate">
            {selectedPages.length > 0
              ? `${selectedPages.length} dipilih`
              : "Klik halaman untuk memilih"}
          </p>
        </div>
        <Button onClick={submit} disabled={!canSubmit} className="shrink-0">
          {busy ? (
            <Loader2 className="h-4 w-4 animate-spin" />
          ) : (
            <Sparkles className="h-4 w-4" />
          )}
          {mutation.isPending ? "Mengunggah…" : submitLabel}
        </Button>
      </div>
    </>
  );
}

function PageTile({
  page,
  index,
  total,
  view,
  selected,
  source,
  store,
  busy,
  dragging,
  dropTarget,
  dropAfter,
  onToggle,
  onRemove,
  onRotate,
  onMove,
  onDragStart,
  onDragOver,
  onDrop,
  onDragEnd,
}: {
  page: OrganizerPage;
  index: number;
  total: number;
  view: "grid" | "list";
  selected: boolean;
  source?: SourceRecord;
  store: ThumbnailStore;
  busy: boolean;
  dragging: boolean;
  dropTarget: boolean;
  dropAfter?: boolean;
  onToggle: () => void;
  onRemove: () => void;
  onRotate: (delta: 90 | -90) => void;
  onMove: (direction: -1 | 1) => void;
  onDragStart: (event: React.DragEvent<HTMLElement>) => void;
  onDragOver: (event: React.DragEvent<HTMLElement>) => void;
  onDrop: (event: React.DragEvent<HTMLElement>) => void;
  onDragEnd: () => void;
}) {
  const stop = (event: React.MouseEvent) => event.stopPropagation();
  const sourceTitle = source
    ? source.kind === "image"
      ? `Gambar: ${source.file.name}`
      : `${source.file.name} · halaman ${page.page}`
    : "Halaman kosong";
  const sourceShort = source
    ? source.kind === "image"
      ? "Gambar"
      : `Hal. ${page.page}`
    : "Kosong";

  const interactiveProps = {
    draggable: true,
    onDragStart,
    onDragOver,
    onDrop,
    onDragEnd,
  };

  if (view === "list") {
    return (
      <article
        {...interactiveProps}
        onClick={onToggle}
        className={cn(
          "relative flex cursor-pointer items-center gap-2.5 rounded-xl border bg-card p-2.5 transition-shadow",
          selected
            ? "border-primary shadow-sm ring-2 ring-primary/25"
            : "hover:border-primary/40",
          dragging && "opacity-50",
          dropTarget && "ring-2 ring-primary",
        )}
        aria-label={`Halaman ${index + 1} dari ${total}`}
      >
        {dropTarget && (
          <span
            aria-hidden
            className={cn(
              "pointer-events-none absolute inset-x-2 h-0.5 rounded-full bg-primary",
              dropAfter ? "bottom-0" : "top-0",
            )}
          />
        )}
        <span
          className={cn(
            "relative grid h-4 w-4 shrink-0 place-items-center rounded border bg-card",
            selected ? "border-primary bg-primary" : "border-input",
          )}
          onClick={(event) => {
            event.stopPropagation();
            onToggle();
          }}
          role="checkbox"
          aria-checked={selected}
          aria-label={`Pilih halaman ${index + 1}`}
          tabIndex={0}
          onKeyDown={(event) => {
            if (event.key === " " || event.key === "Enter") {
              event.preventDefault();
              onToggle();
            }
          }}
        >
          {selected && <Check className="h-3 w-3 text-primary-foreground" />}
        </span>

        <PageThumbnail page={page} source={source} store={store} className="h-20 w-14" />

        <div className="min-w-0 flex-1 leading-tight">
          <p className="truncate text-sm font-medium">Halaman {index + 1}</p>
          <p className="truncate text-[11px] text-muted-foreground" title={sourceTitle}>
            {sourceTitle}
          </p>
          {page.rotate !== 0 && (
            <p className="text-[10px] text-primary">Diputar {page.rotate}°</p>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-0.5">
          <TileAction
            label="Putar ke kiri"
            onClick={(event) => {
              stop(event);
              onRotate(-90);
            }}
            disabled={busy}
          >
            <RotateCcw className="h-4 w-4" />
          </TileAction>
          <TileAction
            label="Putar ke kanan"
            onClick={(event) => {
              stop(event);
              onRotate(90);
            }}
            disabled={busy}
          >
            <RotateCw className="h-4 w-4" />
          </TileAction>
          <TileAction
            label="Pindah ke kiri"
            onClick={(event) => {
              stop(event);
              onMove(-1);
            }}
            disabled={busy || index === 0}
          >
            <ArrowLeft className="h-4 w-4" />
          </TileAction>
          <TileAction
            label="Pindah ke kanan"
            onClick={(event) => {
              stop(event);
              onMove(1);
            }}
            disabled={busy || index === total - 1}
          >
            <ArrowRight className="h-4 w-4" />
          </TileAction>
          <TileAction
            label="Hapus halaman"
            destructive
            onClick={(event) => {
              stop(event);
              onRemove();
            }}
            disabled={busy || total <= 1}
          >
            <Trash2 className="h-4 w-4" />
          </TileAction>
          <GripVertical className="ml-1 h-4 w-4 text-muted-foreground/50" aria-hidden />
        </div>
      </article>
    );
  }

  return (
    <article
      {...interactiveProps}
      onClick={onToggle}
      onKeyDown={(event) => {
        if (event.target !== event.currentTarget) return;
        if (event.key === " " || event.key === "Enter") {
          event.preventDefault();
          onToggle();
        }
      }}
      tabIndex={0}
      className={cn(
        "group relative flex cursor-pointer flex-col overflow-hidden rounded-xl border bg-card text-left transition-shadow focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
        selected
          ? "border-primary shadow-sm ring-2 ring-primary/25"
          : "hover:border-primary/40 hover:shadow-sm",
        dragging && "opacity-50",
        dropTarget && "ring-2 ring-primary",
      )}
      aria-label={`Halaman ${index + 1} dari ${total}`}
    >
      {dropTarget && (
        <span
          aria-hidden
          className={cn(
            "pointer-events-none absolute inset-y-2 z-10 w-0.5 rounded-full bg-primary",
            dropAfter ? "right-0.5" : "left-0.5",
          )}
        />
      )}
      <div className="relative flex h-60 items-center justify-center bg-muted/30 p-2">
        <PageThumbnail page={page} source={source} store={store} className="h-full" />

        <span
          className={cn(
            "absolute left-2.5 top-2.5 grid h-5 w-5 place-items-center rounded border bg-background/90 shadow-sm",
            selected ? "border-primary bg-primary" : "border-input",
          )}
          onClick={(event) => {
            event.stopPropagation();
            onToggle();
          }}
          role="checkbox"
          aria-checked={selected}
          aria-label={`Pilih halaman ${index + 1}`}
          tabIndex={0}
          onKeyDown={(event) => {
            if (event.key === " " || event.key === "Enter") {
              event.preventDefault();
              onToggle();
            }
          }}
        >
          {selected && <Check className="h-3.5 w-3.5 text-primary-foreground" />}
        </span>

        <TileAction
          label={`Hapus halaman ${index + 1}`}
          destructive
          className="absolute right-2 top-2 bg-background/90 shadow-sm"
          onClick={(event) => {
            stop(event);
            onRemove();
          }}
          disabled={busy || total <= 1}
        >
          <Trash2 className="h-3.5 w-3.5" />
        </TileAction>

        <span className="pointer-events-none absolute bottom-2.5 left-2.5 rounded-md bg-foreground/80 px-1.5 py-0.5 text-[10px] font-medium text-background">
          {index + 1}
        </span>
        {page.rotate !== 0 && (
          <span className="pointer-events-none absolute bottom-2.5 right-2.5 rounded-md bg-primary/90 px-1.5 py-0.5 text-[10px] font-medium text-primary-foreground">
            {page.rotate}°
          </span>
        )}
      </div>

      <div className="space-y-1.5 p-2.5">
        <div className="flex items-center justify-between gap-2">
          <p className="truncate text-xs font-medium">Halaman {index + 1}</p>
          <span className="shrink-0 text-[10px] text-muted-foreground">{sourceShort}</span>
        </div>
        <div className="flex items-center justify-between gap-1">
          <div className="flex items-center gap-0.5">
            <TileAction
              label="Putar ke kiri"
              onClick={(event) => {
                stop(event);
                onRotate(-90);
              }}
              disabled={busy}
            >
              <RotateCcw className="h-3.5 w-3.5" />
            </TileAction>
            <TileAction
              label="Putar ke kanan"
              onClick={(event) => {
                stop(event);
                onRotate(90);
              }}
              disabled={busy}
            >
              <RotateCw className="h-3.5 w-3.5" />
            </TileAction>
          </div>
          <div className="flex items-center gap-0.5">
            <TileAction
              label="Pindah ke kiri"
              onClick={(event) => {
                stop(event);
                onMove(-1);
              }}
              disabled={busy || index === 0}
            >
              <ArrowLeft className="h-3.5 w-3.5" />
            </TileAction>
            <TileAction
              label="Pindah ke kanan"
              onClick={(event) => {
                stop(event);
                onMove(1);
              }}
              disabled={busy || index === total - 1}
            >
              <ArrowRight className="h-3.5 w-3.5" />
            </TileAction>
            <GripVertical className="ml-0.5 h-3.5 w-3.5 text-muted-foreground/50" aria-hidden />
          </div>
        </div>
      </div>
    </article>
  );
}

function TileAction({
  label,
  children,
  onClick,
  disabled,
  destructive,
  className,
}: {
  label: string;
  children: React.ReactNode;
  onClick: (event: React.MouseEvent<HTMLButtonElement>) => void;
  disabled?: boolean;
  destructive?: boolean;
  className?: string;
}) {
  return (
    <button
      type="button"
      title={label}
      aria-label={label}
      onClick={onClick}
      disabled={disabled}
      className={cn(
        "inline-grid h-7 w-7 place-items-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground disabled:pointer-events-none disabled:opacity-30",
        destructive && "hover:text-destructive",
        className,
      )}
    >
      {children}
    </button>
  );
}

function PageThumbnail({
  page,
  source,
  store,
  className,
}: {
  page: OrganizerPage;
  source?: SourceRecord;
  store: ThumbnailStore;
  className?: string;
}) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const [visible, setVisible] = useState(false);
  const [failed, setFailed] = useState(false);
  const [thumb, setThumb] = useState<{ url: string; width: number; height: number } | null>(() =>
    source ? store.get(source.uid, page.page, page.rotate) ?? null : null,
  );

  useEffect(() => {
    const element = containerRef.current;
    if (!element) return;
    if (typeof IntersectionObserver === "undefined") {
      setVisible(true);
      return;
    }
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          setVisible(true);
          observer.disconnect();
        }
      },
      { rootMargin: "400px" },
    );
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    if (!source) return;
    setFailed(false);
    const cached = store.get(source.uid, page.page, page.rotate);
    if (cached) {
      setThumb(cached);
      return;
    }
    if (!visible) return;
    let cancelled = false;
    const thumbnailSource: ThumbnailSource | null =
      source.kind === "pdf" && source.document
        ? { kind: "pdf", document: source.document }
        : source.kind === "image" && source.image
          ? { kind: "image", image: source.image }
          : null;
    if (!thumbnailSource) {
      setFailed(true);
      return;
    }
    void store.load(source.uid, thumbnailSource, page.page, page.rotate).then((result) => {
      if (cancelled) return;
      if (result) setThumb(result);
      else setFailed(true);
    });
    return () => {
      cancelled = true;
    };
  }, [visible, source, page.page, page.rotate, store]);

  if (!page.sourceUid) {
    const rotated = page.rotate % 180 !== 0;
    const width = rotated ? page.blankHeight ?? 841.89 : page.blankWidth ?? 595.28;
    const height = rotated ? page.blankWidth ?? 595.28 : page.blankHeight ?? 841.89;
    return (
      <div
        ref={containerRef}
        className={cn("flex items-center justify-center overflow-hidden bg-white", className)}
      >
        <div
          className="flex h-full max-h-full max-w-full flex-col items-center justify-center gap-1 border border-dashed bg-white text-muted-foreground"
          style={{ aspectRatio: `${width} / ${height}` }}
        >
          <FileText className="h-5 w-5" />
          <span className="text-[9px]">Kosong</span>
        </div>
      </div>
    );
  }

  return (
    <div
      ref={containerRef}
      className={cn("flex items-center justify-center overflow-hidden", className)}
    >
      {thumb ? (
        // eslint-disable-next-line @next/next/no-img-element
        <img
          src={thumb.url}
          alt={`Pratinjau halaman ${page.page}`}
          draggable={false}
          className="max-h-full max-w-full rounded-[2px] border border-border/70 object-contain shadow-sm"
        />
      ) : failed ? (
        <span className="flex flex-col items-center gap-1 px-1 text-center text-[10px] text-destructive">
          <AlertTriangle className="h-4 w-4" />
          Gagal dimuat
        </span>
      ) : (
        <span className="flex flex-col items-center gap-1 text-[10px] text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" />
          Memuat…
        </span>
      )}
    </div>
  );
}
