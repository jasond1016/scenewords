import type { Slide } from "yet-another-react-lightbox";
import type { VideoTaskDetail } from "./types";
import { extractImageOutputs, extractImageUrls, extractVideoUrl } from "./utils";

export type LightboxKind = "image" | "video" | "failed" | "expired";

export interface LightboxMediaItem {
  key: string;
  taskId: string;
  url: string;
  kind: LightboxKind;
  imageIndex?: number;
}

export interface FailedSlide {
  type: "failed";
  taskId: string;
  width: number;
  height: number;
}

export interface ExpiredSlide {
  type: "expired";
  taskId: string;
  width: number;
  height: number;
}

declare module "yet-another-react-lightbox" {
  interface SlideTypes {
    failed: FailedSlide;
    expired: ExpiredSlide;
  }
}

export type AppLightboxSlide = Slide | FailedSlide | ExpiredSlide;

const LANDSCAPE_FALLBACK = { width: 1600, height: 900 };
const PORTRAIT_FALLBACK = { width: 900, height: 1600 };
const VIDEO_POSTER_KEYS = ["local_thumbnail_url", "thumbnail_url", "local_poster_url", "poster_url", "cover_url", "preview_image_url", "first_frame_url"] as const;
const VIDEO_MIME_TYPES: readonly (readonly [string, string])[] = [
  [".webm", "video/webm"],
  [".mov", "video/quicktime"],
  [".ogv", "video/ogg"],
  [".ogg", "video/ogg"],
  [".m3u8", "application/x-mpegURL"],
];

export function gcd(left: number, right: number): number {
  let a = Math.abs(Math.round(left));
  let b = Math.abs(Math.round(right));
  while (b !== 0) [a, b] = [b, a % b];
  return a || 1;
}

export function formatAspectRatio(width: number, height: number): string {
  const divisor = gcd(width, height);
  return `${Math.round(width / divisor)}:${Math.round(height / divisor)}`;
}

export function readProviderNumber(source: Record<string, unknown>, key: string): number | null {
  const value = source[key];
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string") {
    const parsed = Number(value.trim());
    if (Number.isFinite(parsed)) return parsed;
  }
  return null;
}

export function parseDimensionPair(value: string | null): { width: number; height: number; sep: string } | null {
  const match = value?.trim().toLowerCase().match(/(\d+(?:\.\d+)?)\s*([:x/])\s*(\d+(?:\.\d+)?)/);
  if (!match) return null;
  const width = Number(match[1]);
  const height = Number(match[3]);
  return Number.isFinite(width) && Number.isFinite(height) && width > 0 && height > 0
    ? { width, height, sep: match[2] }
    : null;
}

export function buildLightboxItems(tasks: VideoTaskDetail[], kind: "image" | "video"): LightboxMediaItem[] {
  const items: LightboxMediaItem[] = [];
  for (const task of tasks) {
    if (task.asset_type !== kind) continue;
    if (task.status === "failed") {
      items.push({ key: `${task.task_id}_failed`, taskId: task.task_id, url: "", kind: "failed" });
      continue;
    }
    if (kind === "image") {
      const outputs = extractImageOutputs(task);
      if (!outputs.length) items.push({ key: `${task.task_id}_expired`, taskId: task.task_id, url: "", kind: "expired" });
      else for (const { url, index } of outputs) items.push({ key: `${task.task_id}_img_${index}`, taskId: task.task_id, url, kind: "image", imageIndex: index });
      continue;
    }
    const url = extractVideoUrl(task);
    if (!url) items.push({ key: `${task.task_id}_expired`, taskId: task.task_id, url: "", kind: "expired" });
    else items.push({ key: `${task.task_id}_video_${url}`, taskId: task.task_id, url, kind: "video" });
  }
  return items;
}

export function resolveInitialLightboxState(
  taskId: string,
  tasks: VideoTaskDetail[],
  imageItems: LightboxMediaItem[],
  videoItems: LightboxMediaItem[],
): { kind: "image" | "video"; index: number } | null {
  const target = tasks.find((task) => task.task_id === taskId);
  if (!target) return null;
  const kind = target.asset_type === "video" ? "video" : "image";
  const index = (kind === "video" ? videoItems : imageItems).findIndex((item) => item.taskId === taskId);
  return index >= 0 ? { kind, index } : null;
}

export function mapLightboxItemsToSlides(
  items: readonly LightboxMediaItem[],
  taskById: ReadonlyMap<string, VideoTaskDetail>,
): AppLightboxSlide[] {
  return items.map((item) => {
    const task = taskById.get(item.taskId);
    const isPortrait = task ? inferTaskAspectRatio(task, 16 / 9) < 1 : false;
    const dimensions = task ? resolveMediaDimensions(task, isPortrait) : isPortrait ? PORTRAIT_FALLBACK : LANDSCAPE_FALLBACK;

    if (item.kind === "failed" || item.kind === "expired") {
      return { type: item.kind, taskId: item.taskId, ...dimensions };
    }
    if (item.kind === "video") {
      const poster = task ? extractVideoPoster(task) ?? extractImageUrls(task)[0] ?? undefined : undefined;
      return {
        type: "video", ...dimensions, poster, autoPlay: true, controls: true, loop: true, playsInline: true, preload: "metadata",
        sources: [{ src: item.url, type: inferVideoMimeType(item.url) }],
      };
    }
    return { src: item.url, alt: item.taskId, ...dimensions, imageFit: "contain" };
  });
}

export function extractVideoPoster(task: VideoTaskDetail): string | null {
  const result = task.result;
  if (!result || typeof result !== "object") return null;
  for (const key of VIDEO_POSTER_KEYS) {
    const value = (result as Record<string, unknown>)[key];
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  return null;
}

export function hasStoredImageDimensions(task: VideoTaskDetail): boolean {
  const dims = (task.result as Record<string, unknown> | null)?.image_dimensions;
  const first = dims && typeof dims === "object" && !Array.isArray(dims) ? (dims as Record<string, unknown>)["0"] : null;
  if (!first || typeof first !== "object" || Array.isArray(first)) return false;
  const w = (first as { width?: unknown }).width;
  const h = (first as { height?: unknown }).height;
  return typeof w === "number" && typeof h === "number" && Number.isFinite(w) && Number.isFinite(h) && w > 0 && h > 0;
}

export function inferTaskAspectRatio(task: VideoTaskDetail, fallback = task.asset_type === "video" ? 16 / 9 : 4 / 3): number {
  const dims = (task.result as Record<string, unknown> | null)?.image_dimensions;
  const first = dims && typeof dims === "object" && !Array.isArray(dims) ? (dims as Record<string, unknown>)["0"] : null;
  if (first && typeof first === "object" && !Array.isArray(first)) {
    const w = (first as { width?: unknown }).width;
    const h = (first as { height?: unknown }).height;
    if (typeof w === "number" && typeof h === "number" && Number.isFinite(w) && Number.isFinite(h) && w > 0 && h > 0) {
      return w / h;
    }
  }
  const opts = task.provider_options ?? {};
  const w = readProviderNumber(opts, "width");
  const h = readProviderNumber(opts, "height");
  if (w != null && h != null && w > 0 && h > 0) return w / h;
  const ratio = parseRatioValue(task.resolution) ?? readRatioOption(opts, "aspect_ratio") ?? readRatioOption(opts, "size") ?? readRatioOption(opts, "orientation");
  return ratio != null && ratio > 0 ? ratio : fallback;
}

function resolveMediaDimensions(task: VideoTaskDetail, isPortrait: boolean): { width: number; height: number } {
  const opts = task.provider_options ?? {};
  const w = readProviderNumber(opts, "width");
  const h = readProviderNumber(opts, "height");
  if (w != null && h != null && w > 0 && h > 0) return { width: w, height: h };
  const parsed = parseDimensionPair(task.resolution);
  if (parsed) {
    if (parsed.width >= 128 && parsed.height >= 128) return { width: parsed.width, height: parsed.height };
    const scale = 1600 / Math.max(parsed.width, parsed.height);
    return { width: Math.max(1, Math.round(parsed.width * scale)), height: Math.max(1, Math.round(parsed.height * scale)) };
  }
  return isPortrait ? PORTRAIT_FALLBACK : LANDSCAPE_FALLBACK;
}

function parseRatioValue(value: string | null): number | null {
  const parsed = parseDimensionPair(value);
  if (parsed) return parsed.width / parsed.height;
  const normalized = value?.trim().toLowerCase();
  if (!normalized) return null;
  if (normalized.includes("portrait") || normalized.includes("vertical")) return 9 / 16;
  if (normalized.includes("landscape") || normalized.includes("horizontal")) return 16 / 9;
  return null;
}

function readRatioOption(source: Record<string, unknown>, key: string): number | null {
  const value = source[key];
  if (typeof value === "number" && Number.isFinite(value) && value > 0) return value;
  return typeof value === "string" ? parseRatioValue(value) : null;
}

function inferVideoMimeType(url: string): string {
  const clean = url.split("?")[0]?.toLowerCase() ?? "";
  return VIDEO_MIME_TYPES.find(([ext]) => clean.endsWith(ext))?.[1] ?? "video/mp4";
}
