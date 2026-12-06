import type { VideoTaskDetail } from "./types";

const MIME_EXTENSIONS: readonly (readonly [string, string])[] = [
  ["png", "png"], ["webp", "webp"], ["gif", "gif"], ["jpeg", "jpg"], ["jpg", "jpg"],
  ["quicktime", "mov"], ["webm", "webm"], ["mp4", "mp4"],
];

export async function prepareMediaFile(url: string, task: VideoTaskDetail, signal: AbortSignal): Promise<File> {
  const response = await fetch(url, { signal });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const blob = await response.blob();
  const base = `${task.provider || "scenewords"}_${task.task_id.slice(0, 8)}`;
  const type = blob.type.toLowerCase();
  const ext = MIME_EXTENSIONS.find(([needle]) => type.includes(needle))?.[1] ?? (task.asset_type === "image" ? "jpg" : "mp4");
  return new File([blob], `${base}.${ext}`, { type: blob.type });
}

/** A browser download request, not confirmation that a file was saved to Photos or disk. */
export function startMediaDownload(file: File): void {
  const url = URL.createObjectURL(file);
  const link = document.createElement("a");
  link.href = url;
  link.download = file.name;
  try {
    document.body.append(link);
    link.click();
  } finally {
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 60_000);
  }
}

export async function shareMedia(
  url: string,
  title: string,
  file: File | null,
  onHandoff: () => void,
): Promise<"shared" | "copied" | "canceled"> {
  const absoluteUrl = new URL(url, window.location.href).href;
  if (typeof navigator.share === "function") {
    const data: ShareData = file && navigator.canShare?.({ files: [file] }) ? { files: [file], title } : { url: absoluteUrl, title };
    if (!navigator.canShare || navigator.canShare(data)) {
      try {
        const result = navigator.share(data);
        onHandoff();
        await result;
        return "shared";
      } catch (error) {
        if (error instanceof Error && error.name === "AbortError") return "canceled";
        throw error;
      }
    }
  }
  await navigator.clipboard.writeText(absoluteUrl);
  return "copied";
}
