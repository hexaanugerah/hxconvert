export type JobStatus =
  | "queued"
  | "processing"
  | "completed"
  | "failed"
  | "cancelled"
  | "expired";

export type ToolCategory =
  | "pdf"
  | "manage"
  | "optimize"
  | "security"
  | "word"
  | "excel"
  | "powerpoint"
  | "image"
  | "text";

export interface ToolOptionChoice {
  value: string;
  label: string;
}

export interface ToolOption {
  name: string;
  label: string;
  type: "select" | "text" | "number" | "checkbox" | "pages" | string;
  default: string | number | boolean | null;
  choices: ToolOptionChoice[];
  help?: string | null;
  placeholder?: string | null;
  min?: number | null;
  max?: number | null;
}

export interface Tool {
  id: string;
  label: string;
  description: string;
  category: ToolCategory;
  inputs: string[];
  output: string;
  available: boolean;
  unavailable_reason?: string | null;
  multiple: boolean;
  min_files: number;
  max_files: number;
  processing_note?: string | null;
  options: ToolOption[];
}

export interface FormatsResponse {
  tools: Tool[];
  categories: { id: string; label: string }[];
  formats: { input: string[]; output: string[] };
  capabilities: {
    libreoffice: { available: boolean; path?: string | null; used_for: string[] };
    microsoft_word?: { available: boolean; path?: string | null; used_for: string[] };
    ocr: { available: boolean; engine?: string | null; languages: string[] };
    libraries: Record<string, string>;
    limits: { max_upload_mb: number; max_files_per_job: number; result_ttl_hours: number };
  };
}

export interface ConversionPage {
  page_number: number;
  status: "completed" | "pending" | "failed";
  preview_url: string | null;
  width_pt?: number | null;
  height_pt?: number | null;
  orientation?: "portrait" | "landscape" | null;
  pixel_width?: number | null;
  pixel_height?: number | null;
  dpi?: number | null;
  error?: string | null;
}

export interface ConversionJob {
  id: string;
  tool: string;
  original_filename: string;
  input_format: string;
  output_format: string;
  status: JobStatus;
  stage?: string | null;
  file_size: number;
  output_filename?: string | null;
  output_size?: number | null;
  /** 1-based place in the queue while the job waits for a free slot. */
  queue_position?: number | null;
  error_message?: string | null;
  warnings: string[];
  options: Record<string, unknown>;
  created_at: string;
  started_at?: string | null;
  completed_at?: string | null;
  expires_at?: string | null;
  download_url?: string | null;
  page_count?: number | null;
  pages: ConversionPage[];
  // Batch conversion fields
  batch_results?: Array<{
    index: number;
    original_name: string;
    success: boolean;
    output_filename?: string | null;
    output_mime?: string | null;
    error_message?: string | null;
    warnings: string[];
    download_url?: string | null;
  }>;
  zip_filename?: string | null;
  has_zip?: boolean;
  compare_url?: string | null;
}

export interface ComparisonPage {
  page: number;
  ratio: number;
  mean_difference: number;
  text_similarity: number | null;
  status: "Sama" | "Mirip" | "Berbeda" | string;
  offset: number[];
  original_url: string;
  result_url: string;
  difference_url: string;
}

export interface VisualComparison {
  available: boolean;
  reason: string | null;
  dpi: number;
  page_count: number;
  original_page_count: number;
  result_page_count: number;
  original_name: string | null;
  result_name: string | null;
  average_ratio: number;
  identical_pages: number;
  changed_pages: number[];
  truncated: boolean;
  max_pages: number;
  only_original: number[];
  only_result: number[];
  pages: ComparisonPage[];
}

export interface ConversionList {
  items: ConversionJob[];
  total: number;
  page: number;
  page_size: number;
}

export interface Usage {
  max_upload_mb: number;
  max_files_per_job: number;
  result_ttl_hours: number;
  allow_anonymous: boolean;
}

export interface ConversionStats {
  total: number;
  completed: number;
  failed: number;
  processing: number;
  success_rate: number;
  processed_bytes: number;
  recent: ConversionJob[];
  usage: Usage;
}

export interface User {
  id: string;
  name: string;
  email: string;
  created_at: string;
}

export interface AuthResponse {
  user: User;
  access_token: string;
  token_type: string;
}

export interface SessionResponse {
  authenticated: boolean;
  user: User | null;
  anonymous_allowed: boolean;
}

export interface ApiErrorBody {
  error: {
    code: string;
    message: string;
    details?: unknown;
  };
}
