import type { ProviderModelOperationInfo, ProviderOperationField, VideoTaskDetail } from "./types";
import { isComposerField, sanitizeComposerValues } from "./composerOptions";

export const SESSION_STORAGE_KEY = "scenewords_last_session_v3";
export const FIELD_STORAGE_PREFIX = "scenewords_field_v3";
export type SessionKind = "image" | "video";

export interface SessionSnapshot {
  provider: string;
  model: string;
  operation: string;
  values: Record<string, string>;
}

type SessionSnapshotMap = Partial<Record<SessionKind, SessionSnapshot>>;

export const fieldKey = (field: ProviderOperationField): string => `${field.target}:${field.key}`;

export const fieldStorageKey = (
  providerId: string, modelName: string, operationId: string, field: ProviderOperationField,
): string => `${FIELD_STORAGE_PREFIX}__${providerId}__${modelName}__${operationId}__${field.target}__${field.key}`;

export function parseFieldValue(
  field: ProviderOperationField,
  raw: string,
  texts?: {
    numberRequired?: (label: string) => string;
    numberRange?: (label: string, min: number | null, max: number | null, step: number | null) => string;
    invalidJson?: (label: string) => string;
  },
): unknown {
  if (field.input_type === "boolean") return raw === "true";
  if (field.input_type === "number") {
    if (!raw.trim()) return null;
    const parsed = Number(raw);
    if (!Number.isFinite(parsed)) throw new Error(texts?.numberRequired?.(field.label) ?? `${field.label} must be a number`);
    const steps = field.step ? (parsed - (field.min ?? 0)) / field.step : 0;
    if ((field.min != null && parsed < field.min) || (field.max != null && parsed > field.max) || (field.step != null && Math.abs(steps - Math.round(steps)) > 1e-9)) {
      throw new Error(texts?.numberRange?.(field.label, field.min, field.max, field.step) ?? `${field.label}: min ${field.min}, max ${field.max}, step ${field.step}`);
    }
    return parsed;
  }
  if (field.input_type === "json") {
    if (!raw.trim()) return null;
    try { return JSON.parse(raw); }
    catch { throw new Error(texts?.invalidJson?.(field.label) ?? `${field.label} is not valid JSON`); }
  }
  if (field.input_type === "string_list") {
    return raw.trim() ? raw.replace(/\r/g, "").split(/\n|,/).map((s) => s.trim()).filter(Boolean) : [];
  }
  return raw.trim() || null;
}

export function isFieldEmpty(value: unknown, field: ProviderOperationField): boolean {
  if (field.input_type === "boolean") return false;
  if (value == null) return true;
  if (typeof value === "string") return value.trim().length === 0;
  return Array.isArray(value) && value.length === 0;
}

export function valueToStoredString(value: unknown): string {
  if (typeof value === "string") return value;
  if (typeof value === "number") return String(value);
  if (typeof value === "boolean") return value ? "true" : "false";
  return JSON.stringify(value);
}

export const isDurationField = (field: ProviderOperationField): boolean =>
  field.target === "request" && field.key === "duration_sec";

export function durationOptionsFromField(field: ProviderOperationField): number[] {
  if (!isDurationField(field)) return [];
  const sortUnique = (vals: number[]) => Array.from(new Set(vals)).sort((a, b) => a - b);
  const fromOptions = (field.options ?? []).map((o) => Number(o.value)).filter((v) => Number.isFinite(v) && v > 0);
  if (fromOptions.length) return sortUnique(fromOptions);
  const min = field.min ?? 1, max = field.max ?? min, step = field.step ?? 1;
  if (!Number.isFinite(min) || !Number.isFinite(max) || !Number.isFinite(step) || step <= 0 || max < min) return [];
  const count = Math.floor((max - min) / step) + 1;
  if (count <= 0 || count > 200) return [];
  return sortUnique(
    Array.from({ length: count }, (_, i) => Number((min + step * i).toFixed(6))).filter((v) => v > 0),
  );
}

export function extractVideoUrl(task: VideoTaskDetail): string | null {
  const r = task.result;
  if (!r || typeof r !== "object") return null;
  for (const candidate of [r.local_video_url, r.video_url, r.url, r.download_url]) {
    if (typeof candidate === "string" && candidate.trim()) return candidate;
  }
  return null;
}

export function toAssetThumbnailUrl(url: string, width: 256 | 512 | 1024 = 512): string {
  if (!url.startsWith("/v1/assets/")) return url;
  const [pathPart, queryPart] = url.split("?", 2);
  if (/\/thumb_\d+\.webp$/i.test(pathPart) || pathPart.toLowerCase().endsWith(".svg")) return url;
  if (queryPart && new URLSearchParams(queryPart).has("w")) return url;
  return queryPart ? `${pathPart}?${queryPart}&w=${width}` : `${pathPart}?w=${width}`;
}

export function extractImageThumbnailUrl(
  task: VideoTaskDetail,
  imageIndex = 0,
  width: 256 | 512 | 1024 = 512,
): string | null {
  const result = task.result as Record<string, unknown> | null;
  const thumbs = result?.image_thumbnails;
  if (thumbs && typeof thumbs === "object" && !Array.isArray(thumbs)) {
    const precomputed = (thumbs as Record<string, unknown>)[String(imageIndex)];
    if (typeof precomputed === "string" && precomputed.trim()) return precomputed.trim();
  }
  const outputs = extractImageOutputs(task);
  const target = outputs.find((item) => item.index === imageIndex) ?? outputs[0];
  return target ? toAssetThumbnailUrl(target.url, width) : null;
}

export const extractImageUrls = (task: VideoTaskDetail): string[] =>
  extractImageOutputs(task).map((output) => output.url);

export function extractImageOutputs(task: VideoTaskDetail): Array<{ index: number; url: string }> {
  const r = task.result as Record<string, unknown> | null;
  if (!r || typeof r !== "object") return [];
  if (Array.isArray(r.image_outputs)) {
    return r.image_outputs.flatMap((item) => {
      if (!item || typeof item !== "object") return [];
      const e = item as Record<string, unknown>;
      const url = [e.local_url, e.url].find((v): v is string => typeof v === "string" && Boolean(v.trim()));
      return Number.isInteger(e.index) && typeof e.index === "number" && e.index >= 0 && url ? [{ index: e.index, url: url.trim() }] : [];
    });
  }
  const collect = (list: unknown[]) =>
    Array.from(new Set(list.filter((v): v is string => typeof v === "string" && Boolean(v.trim())).map((v) => v.trim())))
      .map((url, index) => ({ index, url }));
  if (Array.isArray(r.local_image_urls)) {
    const local = collect(r.local_image_urls);
    if (local.length) return local;
  }
  const raw: unknown[] = [...(Array.isArray(r.image_urls) ? r.image_urls : [])];
  if (Array.isArray(r.images)) raw.push(...r.images.map((i) => (i && typeof i === "object" ? (i as Record<string, unknown>).url : null)));
  if (!raw.length) raw.push(r.url, r.download_url);
  return collect(raw);
}

export const findField = (operation: ProviderModelOperationInfo | null, key: string): ProviderOperationField | null =>
  operation?.fields.find((field) => field.key === key) ?? null;

export function formatTime(value: string, locale = "en-US"): string {
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString(locale);
}

export type TaskCostStateKind = "charged" | "estimated" | "not_charged" | "unavailable";
export interface TaskCostState { kind: TaskCostStateKind; amount: number | null; currency: string | null; }

export function resolveTaskCostState(task: VideoTaskDetail): TaskCostState {
  const currency = typeof task.currency === "string" && task.currency.trim() ? task.currency.trim() : null;
  if (typeof task.actual_cost === "number" && Number.isFinite(task.actual_cost)) {
    return { kind: "charged", amount: task.actual_cost, currency };
  }
  if (typeof task.estimated_cost === "number" && Number.isFinite(task.estimated_cost) && (task.status === "queued" || task.status === "running" || task.status === "succeeded")) {
    return { kind: "estimated", amount: task.estimated_cost, currency };
  }
  return { kind: task.status === "failed" || task.status === "canceled" ? "not_charged" : "unavailable", amount: null, currency };
}

export function formatCostAmount(amount: number, currency: string | null, locale = "en-US"): string {
  const abs = Math.abs(amount);
  const formatted = new Intl.NumberFormat(locale, {
    minimumFractionDigits: 0,
    maximumFractionDigits: abs >= 100 ? 2 : abs >= 1 ? 3 : 4,
  }).format(amount);
  const norm = currency?.trim() ?? "";
  return norm ? `${formatted} ${norm}` : formatted;
}

export function errorMessage(
  task: VideoTaskDetail,
  options?: { fallbackMessage?: string; providerRetryRecommendedMessage?: string },
): string | null {
  if (!task.error) return null;
  const rawErr = task.error.raw_error;
  const rawMsg = typeof (rawErr as { error?: { message?: unknown } } | null)?.error?.message === "string"
    ? (rawErr as { error: { message: string } }).error.message.trim() : "";
  const retryMsg = options?.providerRetryRecommendedMessage?.trim();
  if (retryMsg && (rawMsg.toLowerCase().includes("recaptcha evaluation failed") || (typeof rawErr === "string" && rawErr.toLowerCase().includes("all connection attempts failed")))) {
    return retryMsg;
  }
  return rawMsg || options?.fallbackMessage || "Generation failed. Please try again later.";
}

export function saveSession(kind: SessionKind, snapshot: SessionSnapshot): void {
  const current = readSessionSnapshotMap();
  current[kind] = { ...snapshot, values: sanitizeComposerValues(snapshot.values) };
  localStorage.setItem(SESSION_STORAGE_KEY, JSON.stringify(current));
}

export function cleanComposerStorage(): void {
  const keys = Array.from({ length: localStorage.length }, (_, i) => localStorage.key(i))
    .filter((k): k is string => k != null && k.startsWith(`${FIELD_STORAGE_PREFIX}__`));
  for (const key of keys) {
    const parts = key.split("__");
    if (!isComposerField(parts[parts.length - 2] ?? "", parts[parts.length - 1] ?? "")) localStorage.removeItem(key);
  }
  const sessions = readSessionSnapshotMap();
  for (const s of Object.values(sessions)) {
    if (isSessionSnapshot(s)) s.values = sanitizeComposerValues(s.values ?? {});
  }
  if (localStorage.getItem(SESSION_STORAGE_KEY)) localStorage.setItem(SESSION_STORAGE_KEY, JSON.stringify(sessions));
}

export function restoreSession(enabled: boolean, kind: SessionKind): SessionSnapshot | null {
  if (!enabled) return null;
  const snapshot = readSessionSnapshotMap()[kind];
  return isSessionSnapshot(snapshot) ? { ...snapshot, values: sanitizeComposerValues(snapshot.values ?? {}) } : null;
}

function readSessionSnapshotMap(): SessionSnapshotMap {
  const raw = localStorage.getItem(SESSION_STORAGE_KEY);
  if (!raw) return {};
  try {
    const parsed = JSON.parse(raw) as SessionSnapshotMap | SessionSnapshot;
    return isSessionSnapshot(parsed) ? { image: parsed, video: parsed } : parsed;
  } catch {
    return {};
  }
}

function isSessionSnapshot(value: unknown): value is SessionSnapshot {
  const c = value as SessionSnapshot | null;
  return Boolean(c && typeof c === "object" && c.provider && c.model && c.operation);
}

export async function copyText(text: string): Promise<void> {
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    await navigator.clipboard.writeText(text);
    return;
  }
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);
  textarea.select();
  try {
    if (!document.execCommand("copy")) throw new Error("copy command failed");
  } finally {
    document.body.removeChild(textarea);
  }
}
