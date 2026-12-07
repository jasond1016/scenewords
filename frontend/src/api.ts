import type {
  AssetType, ProviderCatalogResponse, RetryMode, Scene, SceneDetail, SubjectAsset,
  SubjectAssetInput, TaskCostSummary, TaskPageResult, UploadedFileResponse,
  VideoGenerationRequest, VideoTaskDetail, VideoTaskResponse,
} from "./types";

export type TasksView = "full" | "summary";

/** Never send gateway credentials to a provider URL or through a redirect. */
export function fetchResultImage(url: string, token: string, signal: AbortSignal): Promise<Response> {
  const target = new URL(url, window.location.href);
  const gatewayAsset = target.origin === window.location.origin && target.pathname.startsWith("/v1/assets/");
  const headers = new Headers();
  if (gatewayAsset && token.trim()) headers.set("Authorization", `Bearer ${token.trim()}`);
  return fetch(target.href, {
    headers, signal, credentials: gatewayAsset ? "same-origin" : "omit", redirect: gatewayAsset ? "error" : "follow",
  });
}

function toErrorMessage(detail: unknown, fallback: string): string {
  if (typeof detail === "string") return detail;
  if (detail && typeof detail === "object") {
    try { return JSON.stringify(detail); } catch { return fallback; }
  }
  return fallback;
}

async function fetchGateway(path: string, init: RequestInit = {}, token = ""): Promise<Response> {
  const headers = new Headers(init.headers);
  if (token.trim()) headers.set("Authorization", `Bearer ${token.trim()}`);
  const response = await fetch(path, { ...init, headers });
  if (!response.ok) {
    let detail: unknown = null;
    try { detail = (await response.json())?.detail; } catch { detail = null; }
    throw new Error(toErrorMessage(detail, `HTTP ${response.status}`));
  }
  return response;
}

async function request<T>(path: string, init: RequestInit = {}, token = ""): Promise<T> {
  const response = await fetchGateway(path, init, token);
  return response.status === 204 ? ({} as T) : ((await response.json()) as T);
}

function sendJson<T>(path: string, method: "POST" | "PUT", payload: unknown, token: string): Promise<T> {
  return request<T>(path, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }, token);
}

const taskPath = (assetType: AssetType, taskId: string, suffix = ""): string =>
  `/v1/${assetType}/tasks/${encodeURIComponent(taskId)}${suffix}`;

export const fetchCatalog = (token: string): Promise<ProviderCatalogResponse> =>
  request("/v1/models", {}, token);

export const createVideoTask = (payload: VideoGenerationRequest, token: string, providerType?: string): Promise<VideoTaskResponse> =>
  sendJson(`/v1/${providerType?.toLowerCase() === "tuzi_image" ? "image" : "video"}/generations`, "POST", payload, token);

export const createImageTask = (payload: VideoGenerationRequest, token: string): Promise<VideoTaskResponse> =>
  sendJson("/v1/image/generations", "POST", payload, token);

export const retryVideoTask = (
  taskId: string, retryMode: RetryMode, prompt: string | null, token: string, assetType: AssetType = "video",
): Promise<VideoTaskResponse> =>
  sendJson(taskPath(assetType, taskId, "/retry"), "POST", { retry_mode: retryMode, routing_mode: "auto", prompt }, token);

export const fetchTasks = (limit: number, token: string, view: TasksView = "summary", offset = 0): Promise<VideoTaskDetail[]> =>
  fetchTaskPage(limit, token, view, offset).then((page) => page.tasks);

export function fetchTaskPage(
  limit: number, token: string, view: TasksView = "summary", offset = 0,
): Promise<TaskPageResult> {
  const query = `limit=${encodeURIComponent(String(limit))}&offset=${encodeURIComponent(String(offset))}&view=${encodeURIComponent(view)}`;
  return Promise.all([
    request<VideoTaskDetail[]>(`/v1/video/tasks?${query}`, {}, token),
    request<VideoTaskDetail[]>(`/v1/image/tasks?${query}`, {}, token),
  ]).then(([videoTasks, imageTasks]) => ({
    tasks: [...videoTasks, ...imageTasks].sort((a, b) => (Date.parse(b.created_at) || 0) - (Date.parse(a.created_at) || 0)),
    has_more: videoTasks.length >= limit || imageTasks.length >= limit,
  }));
}

export const fetchTaskDetail = (taskId: string, token: string, assetType: AssetType): Promise<VideoTaskDetail> =>
  request(taskPath(assetType, taskId), {}, token);

export const fetchTaskCostSummary = (token: string): Promise<TaskCostSummary> =>
  request("/v1/tasks/summary", {}, token);

export const deleteVideoTask = (taskId: string, token: string, assetType: AssetType = "video"): Promise<void> =>
  request(taskPath(assetType, taskId), { method: "DELETE" }, token);

export const cancelVideoTask = (taskId: string, token: string, assetType: AssetType = "video"): Promise<VideoTaskDetail> =>
  request(taskPath(assetType, taskId, "/cancel"), { method: "POST" }, token);

export async function uploadFile(file: File, token: string): Promise<UploadedFileResponse> {
  const formData = new FormData();
  formData.append("file", file);
  return request("/v1/files", { method: "POST", body: formData }, token);
}

export const importTaskImageAsFile = (taskId: string, imageIndex: number, token: string): Promise<UploadedFileResponse> =>
  request(`/v1/image/tasks/${encodeURIComponent(taskId)}/outputs/${imageIndex}/file`, { method: "POST" }, token);

export const fetchSubjects = (token: string): Promise<SubjectAsset[]> => request("/v1/subjects", {}, token);
export const createSubject = (payload: SubjectAssetInput, token: string): Promise<SubjectAsset> => sendJson("/v1/subjects", "POST", payload, token);
export const updateSubject = (subjectId: string, payload: SubjectAssetInput, token: string): Promise<SubjectAsset> =>
  sendJson(`/v1/subjects/${encodeURIComponent(subjectId)}`, "PUT", payload, token);
export const deleteSubject = (subjectId: string, token: string): Promise<void> =>
  request(`/v1/subjects/${encodeURIComponent(subjectId)}`, { method: "DELETE" }, token);
export const addSubjectReferenceFromTask = (
  subjectId: string, payload: { task_id: string; image_index: number; role: string; is_primary: boolean }, token: string,
): Promise<SubjectAsset> => sendJson(`/v1/subjects/${encodeURIComponent(subjectId)}/references/from-task`, "POST", payload, token);

export const fetchScenes = (token: string, signal?: AbortSignal): Promise<Scene[]> => request("/v1/scenes", { signal }, token);
export const fetchScene = (sceneId: string, token: string, signal?: AbortSignal): Promise<SceneDetail> =>
  request(`/v1/scenes/${encodeURIComponent(sceneId)}`, { signal }, token);
export const createScene = (payload: { title: string; description: string }, token: string): Promise<Scene> =>
  sendJson("/v1/scenes", "POST", payload, token);
export const deleteGeneration = (generationId: string, token: string): Promise<void> =>
  request(`/v1/generations/${encodeURIComponent(generationId)}`, { method: "DELETE" }, token);

export async function fetchUploadedFileBinary(
  fileId: string, token: string, options?: { width?: number },
): Promise<{ blob: Blob; fileName: string | null; contentType: string | null }> {
  const width = options?.width && options.width > 0 ? Math.round(options.width) : null;
  const query = width ? `?w=${width}` : "";
  const response = await fetchGateway(`/v1/files/${encodeURIComponent(fileId)}${query}`, {}, token);
  const blob = await response.blob();
  return {
    blob,
    fileName: parseFilenameFromContentDisposition(response.headers.get("content-disposition")),
    contentType: response.headers.get("content-type"),
  };
}

function parseFilenameFromContentDisposition(value: string | null): string | null {
  if (!value) return null;
  const utf8 = value.match(/filename\*=UTF-8''([^;]+)/i)?.[1];
  if (utf8) {
    try { return decodeURIComponent(utf8).trim() || null; } catch { return utf8.trim() || null; }
  }
  return value.match(/filename="?([^";]+)"?/i)?.[1]?.trim() || null;
}
