"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import {
  AlertTriangle,
  ArrowLeft,
  CheckCircle2,
  Clock,
  Download,
  FileText,
  Info,
  Loader2,
  RotateCcw,
  ScanEye,
  ShieldCheck,
  Sparkles,
  XCircle,
} from "lucide-react";
import Link from "next/link";
import { useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import { FastModeNotice } from "@/components/fast-mode-notice";
import { ImagePreviewGrid } from "@/components/image-preview";
import { JobStatusBadge } from "@/components/job-status-badge";
import { PdfPreview } from "@/components/pdf-preview";
import { UploadDropzone } from "@/components/upload-dropzone";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select } from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { API_URL, downloadJobFile } from "@/lib/api";
import { isTerminalStatus } from "@/lib/job-status";
import { TOOL_ICONS } from "@/lib/tools";
import { cn, extensionOf, formatBytes } from "@/lib/utils";
import { findTool, getFormats } from "@/services/formats";
import { cancelJob, createConversion, getJob } from "@/services/conversions";
import { usePendingFileStore } from "@/store/pending-file";
import type { ConversionJob, ConversionPage, Tool, ToolOption } from "@/types";

const REQUIRED_OPTIONS: Record<string, string[]> = {
  "remove-pages": ["pages"],
  "reorder-pdf": ["order"],
  "extract-pages": ["pages"],
  "protect-pdf": ["password"],
  "unlock-pdf": ["password"],
};

// Mirrors STALE_WORKER_MESSAGE in backend/app/workers/runner.py. Such a job keeps
// its uploads, so retrying right away is the expected next step and earns the
// primary button instead of the usual outlined one.
const WORKER_STOPPED_PREFIX = "Konversi dihentikan karena proses worker berhenti";

function stoppedByWorker(job: ConversionJob): boolean {
  return job.status === "failed" && (job.error_message ?? "").startsWith(WORKER_STOPPED_PREFIX);
}

function stageLabel(stage: string | null | undefined, status: string): string {
  if (status === "queued") return "Dalam antrean";
  if (status === "processing") {
    if (stage === "packaging") return "Menyiapkan ZIP";
    if (stage === "converting") return "Memproses berkas";
    return "Memproses";
  }
  if (status === "completed") return "Selesai";
  if (status === "failed") return "Gagal";
  if (status === "cancelled") return "Dibatalkan";
  if (status === "expired") return "Kedaluwarsa";
  return "Menunggu";
}

function defaultsFor(tool: Tool): Record<string, string | number | boolean> {
  const result: Record<string, string | number | boolean> = {};
  for (const option of tool.options) {
    result[option.name] = (option.default ?? "") as string | number | boolean;
  }
  return result;
}

function submitLabel(tool: Tool): string {
  // Tools named "<input>-to-<output>" are conversions. Operations such as
  // merge, split, rotate, watermark, or OCR already carry their own verb, so
  // using the label avoids telling users they are "converting" a PDF they are
  // actually merging.
  return tool.id.includes("-to-") ? `Konversi ${tool.label}` : tool.label;
}

const PAPER_SIZES: [number, number, string][] = [
  [595.3, 841.9, "A4"],
  [612, 792, "Letter"],
  [612, 1008, "Legal"],
  [841.9, 1190.6, "A3"],
  [595.3, 935.4, "F4"],
];

function describePageSize(page: ConversionPage | undefined): string | null {
  if (!page?.width_pt || !page.height_pt) return null;
  const width = page.width_pt;
  const height = page.height_pt;
  const shortSide = Math.min(width, height);
  const longSide = Math.max(width, height);
  const paper = PAPER_SIZES.find(
    ([paperWidth, paperHeight]) =>
      Math.abs(shortSide - paperWidth) < 6 && Math.abs(longSide - paperHeight) < 6,
  );
  const millimetres = `${Math.round((width / 72) * 25.4)} × ${Math.round((height / 72) * 25.4)} mm`;
  const orientation = width > height ? "lanskap" : "potret";
  return `${paper ? `${paper[2]} · ` : ""}${millimetres} · ${orientation}`;
}

export function Converter({ toolId }: { toolId: string }) {
  const formatsQuery = useQuery({ queryKey: ["formats"], queryFn: getFormats, staleTime: 60_000 });
  const tool = findTool(formatsQuery.data, toolId);

  const [files, setFiles] = useState<File[]>([]);
  const [options, setOptions] = useState<Record<string, string | number | boolean>>({});
  const [jobId, setJobId] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [downloading, setDownloading] = useState(false);
  const [showPreview, setShowPreview] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  const notified = useRef<string | null>(null);
  const statusCard = useRef<HTMLElement | null>(null);
  const scrolledJob = useRef<string | null>(null);

  const maxUploadMb = formatsQuery.data?.capabilities.limits.max_upload_mb ?? 200;

  useEffect(() => {
    if (!tool) return;
    setOptions(defaultsFor(tool));
    setFiles([]);
    setJobId(null);
    setFormError(null);
    const pending = usePendingFileStore.getState().consume();
    if (pending && tool.inputs.includes(`.${extensionOf(pending.name)}`)) {
      setFiles([pending]);
    }
  }, [tool?.id]); // eslint-disable-line react-hooks/exhaustive-deps

  const jobQuery = useQuery({
    queryKey: ["conversion", jobId],
    queryFn: () => getJob(jobId as string),
    enabled: Boolean(jobId),
    refetchInterval: (query) =>
      isTerminalStatus(query.state.data?.status) ? false : 500,
  });

  const job = jobQuery.data;

  const cancelMutation = useMutation({
    mutationFn: () => cancelJob(jobId as string),
    onSuccess: () => void jobQuery.refetch(),
    onError: (error: Error) => {
      toast.error("Tidak dapat membatalkan proses", { description: error.message });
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
      toast.success("Proses selesai", { description: job.output_filename ?? undefined });
    }
    if (job.status === "failed" && notified.current !== job.id) {
      notified.current = job.id;
      toast.error("Proses gagal", { description: job.error_message ?? undefined });
    }
  }, [job]);

  // On small screens the finished result lives below the uploader, so bring the
  // status card into view once instead of leaving the user on the file list.
  useEffect(() => {
    if (job?.status !== "completed" || scrolledJob.current === job.id) return;
    scrolledJob.current = job.id;
    if (window.matchMedia("(min-width: 1024px)").matches) return;
    const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    statusCard.current?.scrollIntoView({
      behavior: reduceMotion ? "auto" : "smooth",
      block: "start",
    });
  }, [job]);

  const mutation = useMutation({
    mutationFn: () => {
      if (!tool) throw new Error("Alat tidak ditemukan.");
      return createConversion({ tool: tool.id, files, options });
    },
    onSuccess: (created) => {
      setFormError(null);
      notified.current = null;
      setJobId(created.id);
    },
    onError: (error: Error) => {
      setFormError(error.message);
      toast.error("Tidak dapat memulai proses", { description: error.message });
    },
  });

  const busy = job?.status === "queued" || job?.status === "processing" || mutation.isPending;

  function validate(): string | null {
    if (!tool) return "Alat tidak ditemukan.";
    if (files.length < tool.min_files) {
      return `Pilih minimal ${tool.min_files} berkas.`;
    }
    if (files.length > tool.max_files) {
      return `Maksimal ${tool.max_files} berkas untuk alat ini.`;
    }
    for (const file of files) {
      if (!tool.inputs.includes(`.${extensionOf(file.name)}`)) {
        return `${file.name}: format tidak didukung oleh alat ini.`;
      }
      if (file.size > maxUploadMb * 1024 * 1024) {
        return `${file.name}: melebihi batas ${maxUploadMb} MB.`;
      }
      if (file.size === 0) return `${file.name}: berkas kosong.`;
    }
    for (const name of REQUIRED_OPTIONS[tool.id] ?? []) {
      if (!String(options[name] ?? "").trim()) {
        const option = tool.options.find((item) => item.name === name);
        return `${option?.label ?? name} wajib diisi.`;
      }
    }
    if (tool.id === "add-signature") {
      const pdfs = files.filter((file) => extensionOf(file.name) === "pdf").length;
      const images = files.filter((file) =>
        ["png", "jpg", "jpeg"].includes(extensionOf(file.name)),
      ).length;
      if (pdfs !== 1 || images !== 1) {
        return "Pilih tepat satu berkas PDF dan satu gambar tanda tangan (PNG/JPG).";
      }
    }
    return null;
  }

  function handleSubmit(event: React.FormEvent) {
    event.preventDefault();
    const message = validate();
    if (message) {
      setFormError(message);
      return;
    }
    setFormError(null);
    setJobId(null);
    mutation.mutate();
  }

  async function handleDownload() {
    if (!job?.download_url) return;
    setDownloading(true);
    try {
      await downloadJobFile(job.download_url, job.output_filename || "hasil");
    } catch (error) {
      toast.error("Unduhan gagal", { description: (error as Error).message });
    } finally {
      setDownloading(false);
    }
  }

  async function handleBatchFileDownload(url: string, filename: string) {
    setDownloading(true);
    try {
      await downloadJobFile(url, filename);
    } catch (error) {
      toast.error("Unduhan berkas gagal", { description: (error as Error).message });
    } finally {
      setDownloading(false);
    }
  }

  function reset() {
    setJobId(null);
    setFiles([]);
    setFormError(null);
    if (tool) setOptions(defaultsFor(tool));
  }

  const Icon = useMemo(() => TOOL_ICONS[toolId] ?? FileText, [toolId]);
  const pdfFiles = useMemo(
    () => files.filter((file) => file.name.toLowerCase().endsWith(".pdf")),
    [files],
  );
  const imageFiles = useMemo(
    () =>
      files.filter((file) => /\.(png|jpe?g|webp|bmp|tiff?|gif)$/i.test(file.name)),
    [files],
  );
  const previewableFiles = pdfFiles.length + imageFiles.length;
  const totalSize = useMemo(
    () => files.reduce((sum, file) => sum + file.size, 0),
    [files],
  );
  const sourcePageSize = useMemo(() => {
    if (!job?.pages.length) return null;
    const first = describePageSize(job.pages[0]);
    if (!first) return null;
    const sizes = new Set(
      job.pages.map((page) => `${Math.round(page.width_pt ?? 0)}x${Math.round(page.height_pt ?? 0)}`),
    );
    return sizes.size > 1 ? `${first} · ukuran halaman campuran` : first;
  }, [job]);

  if (formatsQuery.isLoading) {
    return (
      <div className="container max-w-6xl py-10">
        <Skeleton className="h-8 w-64" />
        <Skeleton className="mt-3 h-4 w-96" />
        <div className="mt-8 grid gap-6 lg:grid-cols-[1fr_380px]">
          <Skeleton className="h-96" />
          <Skeleton className="h-72" />
        </div>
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
          <Button className="mt-4" onClick={() => void formatsQuery.refetch()}>Coba lagi</Button>
        </div>
      </div>
    );
  }

  if (!tool) {
    return (
      <div className="container max-w-3xl py-16 text-center">
        <h1 className="text-2xl font-semibold">Alat konversi tidak ditemukan</h1>
        <p className="mt-2 text-muted-foreground">Alat yang Anda cari tidak tersedia di server ini.</p>
        <Button className="mt-6" asChild>
          <Link href="/tools">Lihat semua alat</Link>
        </Button>
      </div>
    );
  }

  return (
    <div className="container max-w-6xl pt-8 pb-28 sm:pt-10 lg:pb-10">
      <Link href="/tools" className="inline-flex items-center gap-1.5 text-sm text-muted-foreground hover:text-foreground">
        <ArrowLeft className="h-4 w-4" /> Semua alat
      </Link>

      <div className="mt-5 flex flex-wrap items-start gap-4">
        <span className="grid h-12 w-12 place-items-center rounded-xl bg-primary/10 text-primary">
          <Icon className="h-6 w-6" aria-hidden />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="text-2xl font-semibold tracking-tight sm:text-3xl">{tool.label}</h1>
            <span className="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">
              {tool.output.toUpperCase()}
            </span>
          </div>
          <p className="mt-1 max-w-2xl text-sm text-muted-foreground">{tool.description}</p>
        </div>
      </div>

      {!tool.available && (
        <div role="alert" className="mt-6 flex items-start gap-3 rounded-lg border border-amber-500/30 bg-amber-500/5 p-4 text-sm">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
          <div>
            <p className="font-medium">Alat ini belum tersedia di server</p>
            <p className="text-muted-foreground">{tool.unavailable_reason}</p>
          </div>
        </div>
      )}

      <div className="mt-8 grid items-start gap-6 lg:grid-cols-[1fr_380px]">
        <div className="space-y-6">
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2 text-base">
                <span className="grid h-6 w-6 place-items-center rounded-full bg-primary/10 text-xs font-semibold text-primary">1</span>
                Unggah berkas
              </CardTitle>
              <CardDescription>
                Format diterima: {tool.inputs.join(", ")}. Validasi format dan isi berkas dilakukan di server.
              </CardDescription>
            </CardHeader>
            <CardContent>
              <UploadDropzone
                files={files}
                onFilesChange={setFiles}
                extensions={tool.inputs}
                maxFiles={tool.max_files}
                maxSizeMb={maxUploadMb}
                disabled={!tool.available || busy}
              />                  {previewableFiles > 0 && (
                    <div className="mt-2">
                      <div className="mb-1 flex items-center justify-between">
                        <p className="text-xs text-muted-foreground">
                          Pratinjau halaman ({previewableFiles})
                        </p>
                        <Button type="button" variant="ghost" size="sm" onClick={() => setShowPreview((value) => !value)}>
                          {showPreview ? "Sembunyikan" : "Tampilkan"}
                        </Button>
                      </div>
                      {showPreview && (
                    <div className="space-y-3">
                      {pdfFiles.slice(0, 1).map((file) => (
                        <PdfPreview key={`${file.name}-${file.size}-${file.lastModified}`} file={file} />
                      ))}
                      {pdfFiles.length > 1 && (
                        <p className="text-xs text-muted-foreground">
                          Menampilkan pratinjau PDF pertama dari {pdfFiles.length} PDF yang dipilih.
                        </p>
                      )}
                      {imageFiles.length > 0 && <ImagePreviewGrid files={imageFiles} />}
                    </div>
                  )}
                </div>
              )}
            </CardContent>
          </Card>

          {tool.options.length > 0 && (
            <Card>
              <CardHeader>
                <CardTitle className="flex items-center gap-2 text-base">
                  <span className="grid h-6 w-6 place-items-center rounded-full bg-primary/10 text-xs font-semibold text-primary">2</span>
                  Pengaturan
                </CardTitle>
                <CardDescription>Pengaturan ini dikirim ke server untuk diproses.</CardDescription>
              </CardHeader>
              <CardContent>
                <div className="grid gap-4 sm:grid-cols-2">
                  {tool.options.map((option) => (
                    <OptionField
                      key={option.name}
                      option={option}
                      value={options[option.name]}
                      onChange={(value) => setOptions((current) => ({ ...current, [option.name]: value }))}
                      disabled={!tool.available || busy}
                    />
                  ))}
                </div>
                {tool.id === "pdf-to-word" && (
                  <FastModeNotice visible={options.mode === "fast"} dpi={options.fast_dpi} />
                )}
              </CardContent>
            </Card>
          )}

          <form
            onSubmit={handleSubmit}
            className={cn(
              "fixed inset-x-3 bottom-3 z-30 space-y-2 rounded-xl border bg-background/95 p-2.5 shadow-lg backdrop-blur sm:p-3 lg:sticky lg:inset-x-auto lg:bottom-3 lg:z-20 lg:shadow-md",
              // Once a job finished, the status card owns the next actions, so the
              // bottom bar would only cover the result on small screens.
              isTerminalStatus(job?.status) && "hidden lg:block",
            )}
          >
            {formError && (
              <div role="alert" className="flex items-start gap-2 rounded-lg border border-destructive/30 bg-destructive/5 p-2.5 text-sm text-destructive">
                <XCircle className="mt-0.5 h-4 w-4 shrink-0" />
                <span>{formError}</span>
              </div>
            )}
            <div className="flex flex-wrap items-center gap-2 sm:justify-between sm:gap-3">
              <div className="min-w-0 flex-1 text-xs text-muted-foreground">
                <p className="truncate font-medium text-foreground">
                  {files.length > 0
                    ? `${files.length} berkas siap · ${formatBytes(totalSize)}`
                    : "Belum ada berkas"}
                </p>
                <p className="hidden truncate sm:block">
                  hasil maks. {formatsQuery.data?.capabilities.limits.result_ttl_hours ?? 24} jam
                </p>
              </div>
              <Button
                type="submit"
                size="lg"
                className="w-full sm:w-auto"
                disabled={!tool.available || busy || files.length === 0}
              >
                {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Sparkles className="h-4 w-4" />}
                {busy ? "Memproses…" : submitLabel(tool)}
              </Button>
            </div>
          </form>
        </div>

        <aside ref={statusCard} className="scroll-mt-20 space-y-4 lg:sticky lg:top-24">
          <Card>
            <CardHeader className="pb-3">
              <CardTitle className="text-base">Status pekerjaan</CardTitle>
            </CardHeader>
            <CardContent>
              {!jobId && !mutation.isPending && (
                <div className="space-y-3 text-sm">
                  <div className="flex items-center gap-2 text-muted-foreground">
                    <Info className="h-4 w-4" /> Unggah berkas lalu jalankan alat ini.
                  </div>
                  <dl className="space-y-2 rounded-lg bg-muted/40 p-3 text-xs">
                    <div className="flex justify-between gap-3">
                      <dt className="text-muted-foreground">Input</dt>
                      <dd className="font-medium">{tool.inputs.join(", ")}</dd>
                    </div>
                    <div className="flex justify-between gap-3">
                      <dt className="text-muted-foreground">Output</dt>
                      <dd className="font-medium">{tool.output}</dd>
                    </div>
                    <div className="flex justify-between gap-3">
                      <dt className="text-muted-foreground">Batas per berkas</dt>
                      <dd className="font-medium">{maxUploadMb} MB</dd>
                    </div>
                  </dl>
                  {tool.processing_note && (
                    <p className="flex items-start gap-2 text-xs text-muted-foreground">
                      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                      {tool.processing_note}
                    </p>
                  )}
                  <p className="flex items-start gap-2 text-xs text-muted-foreground">
                    <ShieldCheck className="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-500" />
                    Berkas hanya diproses di server ini dan dihapus otomatis setelah masa berlaku.
                  </p>
                </div>
              )}

              {mutation.isPending && (
                <div className="flex items-center gap-3 text-sm">
                  <Loader2 className="h-5 w-5 animate-spin text-primary" />
                  <div>
                    <p className="font-medium">Mengunggah berkas…</p>
                    <p className="text-xs text-muted-foreground">Menunggu server memulai pekerjaan.</p>
                  </div>
                </div>
              )}

              {jobId && !job && jobQuery.isError && (
                <div className="space-y-3">
                  <div className="rounded-lg border border-destructive/30 bg-destructive/5 p-3 text-sm text-destructive">
                    <p className="font-medium">Status pekerjaan tidak dapat dimuat.</p>
                    <p className="mt-1 text-xs">{(jobQuery.error as Error).message}</p>
                  </div>
                  <Button variant="outline" className="w-full" onClick={() => void jobQuery.refetch()}>
                    <RotateCcw className="h-4 w-4" /> Coba muat status lagi
                  </Button>
                  <Button variant="ghost" className="w-full" onClick={reset}>Pilih berkas lain</Button>
                </div>
              )}

              {job && (
                <div className="animate-fade-in space-y-4">
                  <div className="flex items-center justify-between gap-2">
                    <JobStatusBadge status={job.status} />
                    {(job.status === "queued" || job.status === "processing") && (
                      <span className="flex items-center gap-1 text-xs text-muted-foreground">
                        <Clock className="h-3.5 w-3.5" /> {elapsed} detik
                      </span>
                    )}
                  </div>

                  {(job.status === "queued" || job.status === "processing") && (
                    <div className="space-y-3">
                      <div className="h-1.5 overflow-hidden rounded-full bg-muted">
                        <div className="h-full w-1/3 animate-shimmer rounded-full bg-primary/70" />
                      </div>
                      <p className="text-sm font-medium">
                        {stageLabel(job.stage, job.status)}
                      </p>
                      {job.status === "queued" ? (
                        <p className="text-sm text-muted-foreground">
                          {job.queue_position
                            ? `Posisi ke-${job.queue_position} dalam antrean. Konversi dimulai otomatis begitu ada slot kosong; halaman ini memperbarui sendiri.`
                            : "Menunggu slot konversi kosong. Konversi dimulai otomatis; halaman ini memperbarui sendiri."}
                        </p>
                      ) : (
                        <p className="text-sm text-muted-foreground">
                          Berkas sedang diproses di server. Persentase tidak ditampilkan karena durasi
                          setiap berkas berbeda dan tidak diukur sebelumnya.
                        </p>
                      )}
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
                        Proses dibatalkan. Berkas pilihan Anda masih ada di halaman ini.
                      </div>
                      <Button
                        className="w-full"
                        onClick={() => { setJobId(null); mutation.mutate(); }}
                        disabled={mutation.isPending}
                      >
                        <RotateCcw className="h-4 w-4" /> Coba lagi
                      </Button>
                      <Button variant="ghost" className="w-full" onClick={reset}>Pilih berkas lain</Button>
                    </div>
                  )}

                  {job.status === "completed" && (
                    <div className="space-y-3">
                      {/* Batch results display */}
                      {job.batch_results && job.batch_results.length > 0 && (
                        <div className="space-y-2">
                          <div className="flex items-center justify-between text-sm">
                            <span className="font-medium">
                              Batch selesai: {job.batch_results.filter((r: any) => r.success).length} dari {job.batch_results.length} berhasil
                            </span>
                            {job.has_zip && (
                              <span className="text-xs text-emerald-600 font-medium">
                                ZIP tersedia
                              </span>
                            )}
                          </div>
                          <div className="max-h-48 overflow-y-auto space-y-1 rounded border bg-muted/30 p-2">
                            {job.batch_results.map((result, idx) => (
                              <div key={idx} className="flex items-center justify-between gap-2 rounded px-2 py-1 text-xs">
                                <span className="min-w-0 flex-1 truncate">{result.original_name}</span>
                                {result.success && result.download_url ? (
                                  <button
                                    type="button"
                                    className="inline-flex items-center gap-1 text-primary hover:underline disabled:opacity-50"
                                    disabled={downloading}
                                    onClick={() =>
                                      void handleBatchFileDownload(
                                        result.download_url as string,
                                        result.output_filename || "hasil",
                                      )
                                    }
                                  >
                                    <Download className="h-3.5 w-3.5" />
                                    Unduh
                                  </button>
                                ) : (
                                  <span className="shrink-0 text-destructive">
                                    {result.error_message ?? "Gagal"}
                                  </span>
                                )}
                                <span className={result.success ? "text-emerald-600" : "text-destructive"}>
                                  {result.success ? "✓" : "✗"}
                                </span>
                              </div>
                            ))}
                          </div>
                        </div>
                      )}
                      
                      {/* Single file or ZIP result (absent when the batch ZIP was
                          refused for exceeding the size limit) */}
                      {job.output_filename && (
                        <div className="flex items-start gap-2 rounded-lg border border-emerald-500/30 bg-emerald-500/5 p-3">
                          <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-emerald-600" />
                          <div className="min-w-0">
                            <p className="truncate text-sm font-medium">{job.output_filename}</p>
                            <p className="text-xs text-muted-foreground">
                              {formatBytes(job.output_size)} · {job.output_format.toUpperCase()}
                              {job.has_zip && " · ZIP"}
                            </p>
                            {sourcePageSize && !job.has_zip && (
                              <p className="text-xs text-muted-foreground">
                                {job.page_count ?? job.pages.length} halaman · {sourcePageSize}
                              </p>
                            )}
                          </div>
                        </div>
                      )}
                      
                      {/* Download buttons */}
                      <div className="space-y-2">
                        <Button className="w-full" onClick={() => void handleDownload()} disabled={downloading || !job.download_url}>
                          {downloading ? <Loader2 className="h-4 w-4 animate-spin" /> : <Download className="h-4 w-4" />}
                          {job.has_zip
                            ? "Unduh Semua (ZIP)"
                            : job.download_url
                              ? "Unduh hasil"
                              : "Unduh berkas satu per satu di atas"}
                        </Button>
                        {job.compare_url && (
                          <Button variant="outline" className="w-full" asChild>
                            <Link href={`/compare/${job.id}`}>
                              <ScanEye className="h-4 w-4" /> Bandingkan asli vs hasil
                            </Link>
                          </Button>
                        )}
                        <Button variant="outline" className="w-full" onClick={reset}>
                          <RotateCcw className="h-4 w-4" /> Proses berkas lain
                        </Button>
                      </div>
                    </div>
                  )}

                  {job.status === "failed" && (
                    <div className="space-y-3">
                      <div className="rounded-lg border border-destructive/30 bg-destructive/5 p-3 text-sm text-destructive">
                        {job.error_message ?? "Proses gagal."}
                      </div>
                      {stoppedByWorker(job) && (
                        <p className="text-xs text-muted-foreground">
                          Berkas pilihan Anda masih ada di halaman ini, jadi Anda bisa langsung mencoba lagi.
                        </p>
                      )}
                      <Button
                        variant={stoppedByWorker(job) ? "default" : "outline"}
                        className="w-full"
                        onClick={() => { setJobId(null); mutation.mutate(); }}
                      >
                        <RotateCcw className="h-4 w-4" />
                        {stoppedByWorker(job) ? "Coba lagi sekarang" : "Coba lagi"}
                      </Button>
                      <Button variant="ghost" className="w-full" onClick={reset}>Pilih berkas lain</Button>
                    </div>
                  )}

                  {job.status === "expired" && (
                    <div className="space-y-3">
                      <div className="rounded-lg border border-amber-500/30 bg-amber-500/5 p-3 text-sm">
                        Hasil sudah dihapus karena melewati masa penyimpanan.
                      </div>
                      <Button variant="outline" className="w-full" onClick={reset}>Proses ulang</Button>
                    </div>
                  )}

                  {job.status === "completed" && job.pages.some((page) => page.preview_url) && (
                    <div className="space-y-2">
                      <p className="text-xs font-medium text-muted-foreground">
                        Pratinjau {job.page_count ?? job.pages.length} halaman hasil
                      </p>
                      <div className="grid grid-cols-3 gap-2">
                        {job.pages.map((page) => (
                          <a
                            key={page.page_number}
                            href={page.preview_url ? `${API_URL}${page.preview_url}` : undefined}
                            target="_blank"
                            rel="noreferrer"
                            className={cn(
                              "group overflow-hidden rounded-md border bg-muted/30",
                              page.status === "failed" && "border-destructive/40",
                              !page.preview_url && "pointer-events-none opacity-60",
                            )}
                            title={`Halaman ${page.page_number} (${page.status})`}
                          >
                            {page.preview_url ? (
                              /* eslint-disable-next-line @next/next/no-img-element */
                              <img
                                src={`${API_URL}${page.preview_url}`}
                                alt={`Halaman ${page.page_number}`}
                                loading="lazy"
                                className="aspect-[3/4] w-full object-contain transition-transform group-hover:scale-[1.02]"
                              />
                            ) : (
                              <span className="flex aspect-[3/4] items-center justify-center p-2 text-center text-[10px] text-muted-foreground">
                                {page.status === "failed" ? "Gagal" : "Menunggu"}
                              </span>
                            )}
                            <span className="block px-1.5 py-1 text-[10px] text-muted-foreground">
                              {page.page_number}
                            </span>
                          </a>
                        ))}
                      </div>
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

                  {job.page_count && job.status !== "completed" && (
                    <div className="mt-4 rounded-lg border border-muted/50 bg-muted/30 p-3 text-sm">
                      <div className="flex items-start gap-2">
                        <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                        <div className="flex-1">
                          <p className="font-medium">{job.page_count} halaman terdeteksi</p>
                          <p className="text-xs text-muted-foreground">
                            {job.pages.filter((page) => page.status === "completed").length} berhasil ·{" "}
                            {job.pages.filter((page) => page.status === "failed").length} gagal
                          </p>
                        </div>
                      </div>
                    </div>
                  )}

                  {job.error_message && (
                    <div className="mt-4 p-3 bg-destructive/5 border border-destructive/30 text-sm text-destructive">
                      <AlertTriangle className="mr-2 h-3.5 w-3.5" />
                      <span>{job.error_message}</span>
                    </div>
                  )}
                </div>
              )}
            </CardContent>
          </Card>

          <div className={cn("rounded-lg border bg-card/60 p-4 text-xs text-muted-foreground", !tool.available && "opacity-60")}>
            Ingin riwayat konversi tersimpan?{" "}
            <Link href="/register" className="font-medium text-primary hover:underline">Buat akun gratis</Link>{" "}
            atau masuk untuk mengaksesnya dari perangkat lain.
          </div>
        </aside>
      </div>
    </div>
  );
}

function OptionField({
  option,
  value,
  onChange,
  disabled,
}: {
  option: ToolOption;
  value: string | number | boolean | undefined;
  onChange: (value: string | number | boolean) => void;
  disabled?: boolean;
}) {
  if (option.type === "checkbox") {
    return (
      <label className="flex cursor-pointer items-start gap-2.5 rounded-lg border p-3 text-sm">
        <input
          type="checkbox"
          checked={Boolean(value)}
          onChange={(event) => onChange(event.target.checked)}
          disabled={disabled}
          className="mt-0.5 h-4 w-4 rounded border-input accent-primary"
        />
        <span>
          <span className="font-medium">{option.label}</span>
          {option.help && <span className="mt-0.5 block text-xs text-muted-foreground">{option.help}</span>}
        </span>
      </label>
    );
  }

  return (
    <div className="space-y-1.5">
      <Label htmlFor={`option-${option.name}`}>{option.label}</Label>
      {option.type === "select" ? (
        <Select
          id={`option-${option.name}`}
          value={String(value ?? "")}
          onChange={(event) => onChange(event.target.value)}
          disabled={disabled}
        >
          {option.choices.map((choice) => (
            <option key={choice.value} value={choice.value}>{choice.label}</option>
          ))}
        </Select>
      ) : (
        <Input
          id={`option-${option.name}`}
          type={option.type === "number" ? "number" : "text"}
          value={String(value ?? "")}
          onChange={(event) => onChange(option.type === "number" ? Number(event.target.value) : event.target.value)}
          placeholder={option.placeholder ?? undefined}
          min={option.min ?? undefined}
          max={option.max ?? undefined}
          disabled={disabled}
        />
      )}
      {option.help && <p className="text-xs text-muted-foreground">{option.help}</p>}
    </div>
  );
}