import type { TranslateFn } from "./i18n";
import { formatAspectRatio, readProviderNumber } from "./lightbox";
import type { RetryMode, VideoTaskDetail } from "./types";
import type { SidebarCancelAction, SidebarRetryActions } from "./components/MediaDetailSidebar";

export function formatOverlayTaskStatus(task: VideoTaskDetail, t: TranslateFn): string {
  const prefix = task.asset_type === "image" ? "works.imageStatus" : task.asset_type === "video" ? "works.videoStatus" : "";
  if (prefix) {
    if (task.status === "queued") {
      return task.queue_position != null ? t(`${prefix}QueuedWithPosition`, { position: task.queue_position }) : t(`${prefix}Queued`);
    }
    if (task.status === "running") return t(`${prefix}Running`);
    if (task.status === "succeeded") return t(`${prefix}Succeeded`);
  }
  if (task.status === "queued" && task.queue_position != null) return t("works.statusQueuedWithPosition", { position: task.queue_position });
  const key = `status.${task.status}`;
  const translated = t(key);
  return translated === key ? task.status : translated;
}

interface BuildSidebarTaskActionsOptions {
  task: VideoTaskDetail;
  t: TranslateFn;
  deleteDisabled?: boolean;
  retryDisabled?: boolean;
  showBothRetryActions: boolean;
  retryModeDefault: RetryMode;
  supportsSeedRetry?: boolean;
  onDeleteConfirmed: () => void;
  onCancelConfirmed: () => void;
  onRetry: (mode: RetryMode) => void;
}

export function buildMediaSidebarActions(options: BuildSidebarTaskActionsOptions): {
  onDelete: () => void;
  deleteDisabled?: boolean;
  cancelAction?: SidebarCancelAction;
  retryActions?: SidebarRetryActions;
} {
  const {
    task, t, deleteDisabled, retryDisabled, showBothRetryActions, retryModeDefault,
    supportsSeedRetry = true, onDeleteConfirmed, onCancelConfirmed, onRetry,
  } = options;
  const shortTaskId = task.task_id.slice(0, 8);
  const isInProgress = task.status === "queued" || task.status === "running";

  const onDelete = () => {
    if (window.confirm(t("works.deleteConfirm", { taskId: shortTaskId }))) onDeleteConfirmed();
  };

  const cancelAction = isInProgress ? {
    disabled: deleteDisabled ?? false,
    onCancel: () => { if (window.confirm(t("works.cancelConfirm", { taskId: shortTaskId }))) onCancelConfirmed(); },
  } : undefined;

  const seedLabel = (mode: RetryMode) => t(mode === "same_seed" ? "common.retrySameSeed" : "common.retryNewSeed");
  const retryActions: SidebarRetryActions | undefined = isInProgress ? undefined : !supportsSeedRetry
    ? { disabled: retryDisabled ?? false, defaultLabel: t("works.generateAgain"), onDefault: () => onRetry("same_seed") }
    : showBothRetryActions
      ? {
          disabled: retryDisabled ?? false,
          sameSeedLabel: t("works.retry", { mode: seedLabel("same_seed") }),
          newSeedLabel: t("works.retry", { mode: seedLabel("new_seed") }),
          onSameSeed: () => onRetry("same_seed"),
          onNewSeed: () => onRetry("new_seed"),
        }
      : {
          disabled: retryDisabled ?? false,
          defaultLabel: t("works.retry", { mode: seedLabel(retryModeDefault) }),
          onDefault: () => onRetry(retryModeDefault),
        };

  return { onDelete, deleteDisabled, cancelAction, retryActions };
}

const SEEDLESS_PROVIDER_IDS = new Set(["nano_banana2", "veo31"]);

export function providerSupportsSeedRetry(providerId: string): boolean {
  return !SEEDLESS_PROVIDER_IDS.has(providerId);
}

export function deriveTaskFormatMeta(task: VideoTaskDetail): { ratio: string | null; resolution: string | null } {
  const fromResolution = parseResolutionMeta(task.resolution);
  const opts = task.provider_options ?? {};
  const w = readProviderNumber(opts, "width");
  const h = readProviderNumber(opts, "height");
  const hasProviderDims = w != null && h != null && w > 0 && h > 0;
  return {
    ratio: (fromResolution.ratio || (hasProviderDims ? formatAspectRatio(w, h) : "")) || null,
    resolution: (fromResolution.size || (hasProviderDims ? `${w} × ${h}` : "")) || null,
  };
}

function parseResolutionMeta(raw: string | null): { ratio: string; size: string } {
  const normalized = raw?.trim().toLowerCase() ?? "";
  const match = normalized.match(/^(\d+)\s*([:x])\s*(\d+)$/);
  if (!match) return { ratio: "", size: "" };
  const w = Number(match[1]);
  const h = Number(match[3]);
  if (!Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0) return { ratio: "", size: "" };
  return match[2] === ":" ? { ratio: `${w}:${h}`, size: "" } : { ratio: formatAspectRatio(w, h), size: `${w} × ${h}` };
}

export function describeTaskPrompt(prompt: string): { text: string; modification: boolean } {
  const text = prompt.trim();
  const modificationMarker = "\nModification request:\n";
  if (text.startsWith("Edit the supplied image while preserving") && text.includes(modificationMarker)) {
    return { text: text.slice(text.lastIndexOf(modificationMarker) + modificationMarker.length).trim(), modification: true };
  }
  if (text.startsWith("Create a higher-resolution version of the supplied image")) {
    const original = text.indexOf("\nOriginal scene request:\n");
    const size = text.lastIndexOf("\nRequested output size:");
    if (original >= 0 && size > original) return describeTaskPrompt(text.slice(original + "\nOriginal scene request:\n".length, size));
  }
  if (text.startsWith("Create a high-resolution candidate based on the first supplied image")) {
    const marker = "Original brief for context only; the supplied image takes priority: ";
    const original = text.indexOf(marker);
    if (original >= 0) return describeTaskPrompt(text.slice(original + marker.length));
  }
  return { text, modification: false };
}
