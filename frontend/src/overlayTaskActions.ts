import {
  cancelVideoTask,
  createImageTask,
  createScene,
  deleteVideoTask,
  importTaskImageAsFile,
  retryVideoTask,
} from "./api";
import type { TranslateFn } from "./i18n";
import { gcd } from "./lightbox";
import type { CreateDraft } from "./state";
import type {
  AssetType,
  ProviderCatalogResponse,
  RetryMode,
  VideoTaskDetail,
  VideoTaskResponse,
} from "./types";
import { sanitizeComposerOptions } from "./composerOptions";

export interface TaskActionPayload {
  taskId: string;
  assetType: AssetType;
  action: "cancel" | "delete";
}

export interface RetryTaskPayload {
  task: VideoTaskDetail;
  mode: RetryMode;
}

export interface ReuseTaskPayload {
  task: VideoTaskDetail;
  imageIndex: number;
}

export interface HighResolutionCandidatePayload {
  task: VideoTaskDetail;
  imageIndex: number;
  catalog: ProviderCatalogResponse;
}

export interface EditImagePayload {
  task: VideoTaskDetail;
  imageIndex: number;
  instruction: string;
  catalog: ProviderCatalogResponse;
}

export interface ResizeImagePayload {
  task: VideoTaskDetail;
  imageIndex: number;
  resolution: string;
  resolutionLabel: string;
  catalog: ProviderCatalogResponse;
}

export function buildVersionEditPrompt(originalPrompt: string, instruction: string): string {
  return [
    "Edit the supplied image while preserving all unspecified subjects, identities, objects, location details, composition, and style.",
    "Original scene request:",
    originalPrompt.trim(),
    "Modification request:",
    instruction.trim(),
  ].join("\n");
}

function toDraft(task: VideoTaskDetail, options: { sourceFileId?: string } = {}): CreateDraft {
  const sourceFileId = options.sourceFileId?.trim() || null;
  return {
    provider: task.provider,
    model: task.model,
    operation: task.operation ?? "generate",
    prompt: task.prompt,
    negativePrompt: task.negative_prompt ?? "",
    durationSec: task.duration_sec,
    resolution: task.resolution ?? "",
    fps: task.fps,
    seed: task.seed,
    providerOptions: sourceFileId
      ? { ...(task.provider_options ?? {}), image_file_ids: [sourceFileId] }
      : task.provider_options ?? {},
    sceneId: task.scene_id,
    generationId: task.generation_id,
    parentVersionId: task.generation_id ? task.task_id : null,
    subjectIds: task.subject_bindings.map((binding) => binding.subject_id),
    editBaseFileId: sourceFileId,
    modificationInstruction: "",
  };
}

function assertEditableImage(task: VideoTaskDetail, message: string) {
  if (task.asset_type !== "image" || task.status !== "succeeded") throw new Error(message);
}

function resolveImageReferenceOperation(task: VideoTaskDetail, catalog: ProviderCatalogResponse) {
  const model = catalog.routing_providers?.find((p) => p.type.includes("image"))?.models[0]
    ?? catalog.providers.find((p) => p.id === task.provider)?.models.find((c) => c.name === task.model);
  for (const id of ["edit", task.operation, "generate"]) {
    for (const operation of model?.operations ?? []) {
      if (operation.id !== id) continue;
      const referenceField = operation.fields.find((f) =>
        f.target === "provider_options" && f.input_type === "file_list" &&
        (f.key === "image_file_ids" || f.key === "input_reference_file_ids"),
      );
      if (referenceField) return { operation, referenceField };
    }
  }
  throw new Error("This model does not support editing with an image reference.");
}

async function prepareReferenceAndScene(
  task: VideoTaskDetail,
  imageIndex: number,
  defaultTitle: string,
  referenceKey: string,
  gatewayToken: string,
) {
  const imported = await importTaskImageAsFile(task.task_id, imageIndex, gatewayToken);
  const scene = task.scene_id
    ? null
    : await createScene({ title: (task.prompt.trim() || defaultTitle).slice(0, 160), description: "" }, gatewayToken);
  const providerOptions = sanitizeComposerOptions(task.routing?.intent?.provider_options ?? task.provider_options ?? {});
  delete providerOptions.image_file_ids;
  delete providerOptions.input_reference_file_ids;
  providerOptions[referenceKey] = [imported.file_id];
  return {
    sceneId: task.scene_id ?? scene?.scene_id ?? null,
    generationId: task.scene_id ? task.generation_id : null,
    providerOptions,
  };
}

export async function submitImageEdit(payload: EditImagePayload, gatewayToken: string): Promise<VideoTaskResponse> {
  const instruction = payload.instruction.trim();
  if (!instruction) throw new Error("Please describe what to change.");
  assertEditableImage(payload.task, "Only completed images can be edited.");
  return submitImageTaskFromReference(
    payload.task, payload.imageIndex, buildVersionEditPrompt(payload.task.prompt, instruction),
    payload.task.resolution, payload.catalog, gatewayToken,
  );
}

export async function submitImageResize(payload: ResizeImagePayload, gatewayToken: string): Promise<VideoTaskResponse> {
  const prompt = [
    "Create a higher-resolution version of the supplied image at the requested output size.",
    "Preserve the original composition, subjects, identity, details, and style without adding or removing content.",
    "Original scene request:",
    payload.task.prompt.trim(),
    `Requested output size: ${payload.resolutionLabel}`,
  ].join("\n");
  return submitImageTaskFromReference(payload.task, payload.imageIndex, prompt, payload.resolution, payload.catalog, gatewayToken);
}

export function getImageResizeOptions(task: VideoTaskDetail, catalog: ProviderCatalogResponse) {
  return resolveImageReferenceOperation(task, catalog).operation.fields.find((f) => f.key === "resolution")?.options ?? [];
}

async function submitImageTaskFromReference(
  task: VideoTaskDetail,
  imageIndex: number,
  prompt: string,
  resolution: string | null,
  catalog: ProviderCatalogResponse,
  gatewayToken: string,
): Promise<VideoTaskResponse> {
  const { operation, referenceField } = resolveImageReferenceOperation(task, catalog);
  const { sceneId, generationId, providerOptions } = await prepareReferenceAndScene(task, imageIndex, "Image edit", referenceField.key, gatewayToken);
  const resolutionField = operation.fields.find((f) => f.key === "resolution");
  const effectiveResolution = resolution ?? (typeof resolutionField?.default === "string" ? resolutionField.default : null);

  return createImageTask({
    provider: "", model: "",
    resolution_tier: task.routing?.goal.resolution_tier,
    operation: operation.id,
    scene_id: sceneId,
    generation_id: generationId,
    parent_version_id: task.scene_id ? task.task_id : null,
    prompt, negative_prompt: task.negative_prompt,
    duration_sec: task.duration_sec, resolution: effectiveResolution,
    fps: task.fps, seed: task.seed,
    provider_options: providerOptions, subject_bindings: task.subject_bindings,
  }, gatewayToken);
}

export async function buildReuseDraft(payload: ReuseTaskPayload, gatewayToken: string) {
  if (payload.task.asset_type !== "image" || payload.task.status !== "succeeded") return toDraft(payload.task);
  const imported = await importTaskImageAsFile(payload.task.task_id, payload.imageIndex, gatewayToken);
  return toDraft(payload.task, { sourceFileId: imported.file_id });
}

export async function submitHighResolutionCandidate(payload: HighResolutionCandidatePayload, gatewayToken: string): Promise<VideoTaskResponse> {
  assertEditableImage(payload.task, "Only completed images can be used to create a high-resolution candidate.");
  const { sceneId, generationId, providerOptions } = await prepareReferenceAndScene(
    payload.task, payload.imageIndex, "High-resolution image candidate", "image_file_ids", gatewayToken,
  );
  const basePrompt = [
    "Create a high-resolution candidate based on the first supplied image. Treat it as the visual reference and preserve its composition, subject identities, overall style, colors, and important details.",
    "Improve rendering clarity, edge quality, texture coherence, and material detail while keeping the image recognizable. Small visual differences may occur; do not claim or force an exact pixel-for-pixel reproduction. Preserve transparency if the source has it.",
  ];
  if (payload.task.prompt.trim()) basePrompt.push(`Original brief for context only; the supplied image takes priority: ${payload.task.prompt.trim()}`);

  return createImageTask({
    provider: "", model: "", operation: "edit", resolution_tier: "4k",
    scene_id: sceneId, generation_id: generationId,
    parent_version_id: payload.task.generation_id ? payload.task.task_id : null,
    prompt: basePrompt.join("\n\n"), negative_prompt: payload.task.negative_prompt,
    seed: payload.task.seed,
    resolution: payload.task.routing?.goal.resolution ?? candidateRatio(payload.task.resolution),
    provider_options: providerOptions, subject_bindings: payload.task.subject_bindings,
  }, gatewayToken);
}

function candidateRatio(resolution: string | null): string | null {
  if (!resolution || resolution.includes(":")) return resolution;
  const [width, height] = resolution.split("x").map(Number);
  if (!width || !height) return null;
  const d = gcd(width, height);
  return `${width / d}:${height / d}`;
}

export async function runTaskAction(payload: TaskActionPayload, gatewayToken: string) {
  return payload.action === "cancel"
    ? cancelVideoTask(payload.taskId, gatewayToken, payload.assetType)
    : deleteVideoTask(payload.taskId, gatewayToken, payload.assetType);
}

export async function runRetryTask(payload: RetryTaskPayload, gatewayToken: string) {
  return retryVideoTask(payload.task.task_id, payload.mode, payload.task.prompt || null, gatewayToken, payload.task.asset_type);
}

export function formatTaskActionSuccessMessage(payload: TaskActionPayload, t: TranslateFn): string {
  const taskId = payload.taskId.slice(0, 8);
  return t(payload.action === "cancel" ? "works.cancelSuccess" : "works.deleteSuccess", { taskId });
}

export function formatTaskActionErrorMessage(payload: TaskActionPayload, error: Error, t: TranslateFn): string {
  return t(payload.action === "cancel" ? "works.cancelFailed" : "works.deleteFailed", { message: error.message });
}
