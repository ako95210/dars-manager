export type StudioState = "draft" | "queued" | "running" | "action_required" | "completed" | "failed" | "cancelled" | "expired";
export type StudioTool = "montage" | "transcription" | "subtitles" | "clips" | "batch";

export type StudioOptions = {
  montage: boolean;
  transcribe: boolean;
  subtitles: boolean;
  shorts: boolean;
  audio_review: boolean;
  subtitle_review: boolean;
  ai_correction: boolean;
  transcription_mode: "local" | "cloud";
  shorts_mode: "local" | "ai";
  language: string;
  format: string;
  title: string;
  glossary_terms?: string[];
};

export type StudioMedia = {
  id: string;
  filename: string;
  content_type: string;
  size_bytes: number;
  duration_seconds: number;
  has_video: boolean;
  expires_at: string;
  url: string;
};

export type StudioResult = {
  kind: string;
  job_id: string;
  filename: string;
  url: string;
  mime_type: string;
  size_bytes: number;
  expires_at: string;
};

export type StudioStep = {
  id: string;
  kind: string;
  state: string;
  job_id: string | null;
  progress: number;
  message: string;
};

export type StudioRow = {
  id: string;
  batch_id: string;
  project_id: string;
  title: string;
  state: StudioState;
  message: string;
  progress: number;
  revision: number;
  options: StudioOptions;
  source: StudioMedia;
  background: StudioMedia | null;
  transcript: StudioMedia | null;
  voice: StudioMedia | null;
  steps: StudioStep[];
  results: StudioResult[];
  review_kind: "audio" | "subtitles" | "clips" | null;
  expires_at: string;
  estimated_amount: string;
  confirmed_amount: string;
  currency: string;
};

export type StudioBatch = {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
  state: StudioState;
  rows: StudioRow[];
};

export type StudioCapabilities = {
  max_rows: number;
  max_upload_bytes: number;
  formats: string[];
  languages: string[];
  tools: string[];
  transcription_modes: string[];
  retention_seconds: number;
  ai_correction_available?: boolean;
  shorts_ai_available?: boolean;
  cloud_available?: boolean;
};

export type StudioQuote = {
  id: string;
  batch_id: string;
  row_ids: string[];
  currency: string;
  amount: string;
  max_amount?: string;
  pricing_note?: string;
  expires_at: string;
  requires_confirmation: boolean;
  rows: {
    row_id: string;
    title: string;
    amount: string;
    operations: { step: string; label: string; amount: string; provider: string }[];
  }[];
};

export type StudioCue = {
  id?: string | number;
  start: number;
  end: number;
  text: string;
  original_text?: string;
  suggested_text?: string;
  uncertain?: boolean;
  uncertainty?: string;
  uncertainty_reason?: string;
  warning?: string;
  [key: string]: unknown;
};

export type StudioAudioSettings = {
  keep_ranges: [number, number][];
  gain_db: number;
  normalize: boolean;
  fade_in_seconds: number;
  fade_out_seconds: number;
  voice_position?: "intro" | "outro";
  voice_text?: string;
};

export type StudioClip = {
  id?: string | number;
  title: string;
  start: number;
  end: number;
  selected?: boolean;
  audio_settings?: StudioAudioSettings;
  [key: string]: unknown;
};

export type StudioReview = {
  row_id: string;
  kind: "audio" | "subtitles" | "clips";
  document: {
    cues?: StudioCue[];
    clips?: StudioClip[];
    audio_settings?: StudioAudioSettings;
    duration_seconds?: number;
    warnings?: (string | { reason?: string; message?: string })[];
    [key: string]: unknown;
  };
  media_url: string | null;
  expires_at: string;
};

async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
  const response = await fetch(`/api/studio${path}`, {
    ...options,
    credentials: "include",
    headers: {
      ...(typeof options.body === "string" ? { "Content-Type": "application/json" } : {}),
      ...options.headers,
    },
  });
  if (!response.ok) {
    if (response.status === 401) window.dispatchEvent(new CustomEvent("dars-auth-expired"));
    const payload = await response.json().catch(() => null);
    const detail: unknown = payload?.detail;
    const explanation = typeof detail === "string" ? detail
      : Array.isArray(detail) ? detail.map((item) => typeof item?.msg === "string" ? item.msg : "Paramètre invalide").join(". ")
      : detail && typeof detail === "object" && "message" in detail ? String(detail.message)
      : "La demande n’a pas pu aboutir. Réessayez dans un instant.";
    throw new Error(explanation);
  }
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}

const json = (body: unknown): RequestInit => ({ method: "POST", body: JSON.stringify(body) });
const id = encodeURIComponent;
const serializedOptions = (options: Partial<StudioOptions>) => ({
  ...options,
  ...(options.glossary_terms ? { glossary_terms: options.glossary_terms.map((term) => term.trim()).filter(Boolean) } : {}),
});

export const studioApi = {
  capabilities: () => request<StudioCapabilities>("/capabilities"),
  batches: () => request<StudioBatch[]>("/batches"),
  batch: (batchId: string) => request<StudioBatch>(`/batches/${id(batchId)}`),
  createBatch: (title: string) => request<StudioBatch>("/batches", json({ title })),
  updateBatch: (batchId: string, title: string) => request<StudioBatch>(`/batches/${id(batchId)}`, { ...json({ title }), method: "PATCH" }),
  uploadRow: (batchId: string, source: File, options: StudioOptions, background?: File, transcript?: File) => {
    const body = new FormData();
    body.append("source", source);
    body.append("options", JSON.stringify(serializedOptions(options)));
    if (background) body.append("background", background);
    if (transcript) body.append("transcript", transcript);
    return request<StudioRow>(`/batches/${id(batchId)}/rows`, { method: "POST", body });
  },
  updateRow: (rowId: string, title: string, options: Partial<StudioOptions>) => request<StudioRow>(`/rows/${id(rowId)}`, { ...json({ title, options: serializedOptions(options) }), method: "PATCH" }),
  removeMedia: (rowId: string, role: "background" | "transcript" | "voice") => request<StudioRow>(`/rows/${id(rowId)}`, { ...json({ remove_media: [role] }), method: "PATCH" }),
  uploadMedia: (rowId: string, role: "source" | "background" | "transcript" | "voice", file: File) => {
    const body = new FormData();
    body.append("role", role);
    body.append("file", file);
    return request<StudioRow>(`/rows/${id(rowId)}/media`, { method: "POST", body });
  },
  quote: (batchId: string, rowIds: string[]) => request<StudioQuote>(`/batches/${id(batchId)}/quote`, json({ row_ids: rowIds })),
  launch: (batchId: string, quoteId: string, costConfirmed: boolean) => request<StudioBatch>(`/batches/${id(batchId)}/launch`, json({ quote_id: quoteId, cost_confirmed: costConfirmed })),
  review: (rowId: string) => request<StudioReview>(`/rows/${id(rowId)}/review`),
  continue: (rowId: string, document: StudioReview["document"]) => request<StudioRow>(`/rows/${id(rowId)}/continue`, json({ document })),
  cancel: (rowId: string) => request<StudioRow>(`/rows/${id(rowId)}/cancel`, json({})),
  retry: (rowId: string, costConfirmed = false) => request<StudioRow>(`/rows/${id(rowId)}/retry`, json({ cost_confirmed: costConfirmed })),
  results: (rowId: string) => request<StudioResult[]>(`/rows/${id(rowId)}/results`),
  reuse: (batchId: string, rowId: string, kind: string, options: StudioOptions) => request<StudioRow>(`/batches/${id(batchId)}/reuse`, json({ row_id: rowId, kind, options: serializedOptions(options) })),
  downloadUrl: (batchId: string) => `/api/studio/batches/${id(batchId)}/download`,
  archiveUrl: (batchId: string) => `/api/studio/batches/${id(batchId)}/archive`,
  importArchive: (file: File) => {
    const body = new FormData();
    body.append("file", file);
    return request<StudioBatch>("/archives/import", { method: "POST", body });
  },
};
