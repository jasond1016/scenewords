import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { fetchCatalog, fetchTaskDetail } from "../api";
import { AppLightboxStage } from "./AppLightboxStage";
import { MediaOverlayEditComposer, MediaOverlayExportActions, MediaOverlayGenerationFeedback, MediaOverlayImageActions } from "./MediaOverlayActions";
import { MediaDetailSidebar } from "./MediaDetailSidebar";
import { MediaOverlayFrame } from "./MediaOverlayFrame";
import { useI18n } from "../i18n";
import { buildLightboxItems, resolveInitialLightboxState, type LightboxMediaItem } from "../lightbox";
import {
  buildReuseDraft,
  formatTaskActionErrorMessage,
  formatTaskActionSuccessMessage,
  type EditImagePayload,
  type HighResolutionCandidatePayload,
  type ResizeImagePayload,
  type RetryTaskPayload,
  type ReuseTaskPayload,
  type TaskActionPayload,
  runRetryTask,
  runTaskAction,
  submitHighResolutionCandidate,
  submitImageEdit,
  submitImageResize,
} from "../overlayTaskActions";
import { buildMediaSidebarActions, formatOverlayTaskStatus, providerSupportsSeedRetry } from "../overlayTaskPresentation";
import { useAppSettingsStore } from "../state";
import { useMutationFeedback } from "../useActionFeedback";
import { useEscapeToClose, useOverlayScrollLock } from "../useMediaOverlay";
import type { VideoTaskDetail, VideoTaskResponse } from "../types";
import { errorMessage, formatTime } from "../utils";

interface Props {
  tasks: VideoTaskDetail[];
  initialTaskId: string;
  initialItemKey?: string;
  initialAction?: "edit" | "resize";
  initialDetailsOpen?: boolean;
  onClose: () => void;
  onTaskActionSuccess?: (payload: TaskActionPayload) => void;
  invalidateCostSummary?: boolean;
}

function lightboxIdentity(kind: "image" | "video", item: LightboxMediaItem) {
  return { kind, taskId: item.taskId, imageIndex: item.imageIndex };
}

export function WorkDetailOverlay(props: Props) {
  const { tasks, initialTaskId, initialItemKey, initialAction, onClose, onTaskActionSuccess, invalidateCostSummary = false } = props;
  const { locale, t } = useI18n();
  const settings = useAppSettingsStore();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const imageLightboxItems = useMemo(() => buildLightboxItems(tasks, "image"), [tasks]);
  const videoLightboxItems = useMemo(() => buildLightboxItems(tasks, "video"), [tasks]);
  const [lightboxState, setLightboxState] = useState(() => {
    const initial = resolveInitialLightboxState(initialTaskId, tasks, imageLightboxItems, videoLightboxItems);
    if (!initial) return null;
    const items = initial.kind === "image" ? imageLightboxItems : videoLightboxItems;
    const item = (initialItemKey && items.find((c) => c.taskId === initialTaskId && c.key === initialItemKey)) || items[initial.index];
    return item ? lightboxIdentity(initial.kind, item) : null;
  });
  const initialIdentity = useRef(lightboxState);
  const initialActionMatches = useRef(imageLightboxItems.some((item) => item.taskId === initialTaskId && item.key === initialItemKey));
  const isLightboxOpen = lightboxState !== null;
  const taskById = useMemo(() => new Map(tasks.map((task) => [task.task_id, task])), [tasks]);

  const lightboxItems = lightboxState?.kind === "video" ? videoLightboxItems : imageLightboxItems;
  const lightboxIndex = lightboxState ? lightboxItems.findIndex((item) =>
    item.taskId === lightboxState.taskId && item.imageIndex === lightboxState.imageIndex,
  ) : -1;
  const lightboxItem = lightboxItems[lightboxIndex] ?? null;
  const lightboxKey = lightboxState ? JSON.stringify(lightboxState) : undefined;
  const currentLightboxTask = lightboxItem ? taskById.get(lightboxItem.taskId) ?? null : null;
  const versionTasks = useMemo(
    () => currentLightboxTask?.generation_id
      ? tasks.filter((t) => t.generation_id === currentLightboxTask.generation_id).sort((a, b) => (a.version_number ?? 0) - (b.version_number ?? 0))
      : [],
    [currentLightboxTask?.generation_id, tasks],
  );
  const currentItemScope = useRef({ key: lightboxKey });
  if (currentItemScope.current.key !== lightboxKey) currentItemScope.current = { key: lightboxKey };
  useEffect(() => {
    currentItemScope.current = { key: lightboxKey };
    return () => { currentItemScope.current = { key: undefined }; };
  }, [lightboxKey]);

  const [isEditPromptOpen, setIsEditPromptOpen] = useState(false);
  const [editInstruction, setEditInstruction] = useState("");
  const [isResizeOptionsOpen, setIsResizeOptionsOpen] = useState(false);
  const [validationError, setValidationError] = useState<string | null>(null);

  const catalogQuery = useQuery({
    queryKey: ["catalog", settings.gatewayToken],
    queryFn: () => fetchCatalog(settings.gatewayToken),
    staleTime: 5 * 60_000,
  });

  const taskDetailQuery = useQuery({
    queryKey: ["task-detail", settings.gatewayToken, currentLightboxTask?.asset_type, currentLightboxTask?.task_id],
    queryFn: async () => {
      if (!currentLightboxTask) throw new Error("Missing task context");
      return fetchTaskDetail(currentLightboxTask.task_id, settings.gatewayToken, currentLightboxTask.asset_type);
    },
    enabled: currentLightboxTask?.status === "failed",
    staleTime: 30_000,
  });
  const errorTask = taskDetailQuery.data ?? currentLightboxTask;

  useEffect(() => {
    const isInitialImage = lightboxState?.kind === "image" && lightboxKey === JSON.stringify(initialIdentity.current) && initialActionMatches.current;
    setIsEditPromptOpen(isInitialImage && initialAction === "edit");
    setEditInstruction("");
    setIsResizeOptionsOpen(isInitialImage && initialAction === "resize");
    setValidationError(null);
  }, [lightboxKey, initialAction, initialItemKey]);

  useOverlayScrollLock(isLightboxOpen);
  useEffect(() => { if (lightboxIndex < 0) onClose(); }, [lightboxIndex, onClose]);
  useEscapeToClose(isLightboxOpen, onClose);

  const invalidateTaskQueries = async (sceneId?: string | null) => {
    const invalidations: Promise<void>[] = [queryClient.invalidateQueries({ queryKey: ["tasks", settings.gatewayToken] })];
    if (invalidateCostSummary) invalidations.push(queryClient.invalidateQueries({ queryKey: ["task-cost-summary", settings.gatewayToken] }));
    if (sceneId !== undefined) {
      invalidations.push(
        queryClient.invalidateQueries({ queryKey: ["scenes", settings.gatewayToken] }),
        queryClient.invalidateQueries({ queryKey: ["scene", settings.gatewayToken, sceneId] }),
      );
    }
    await Promise.all(invalidations);
  };

  const deleteMutation = useMutation<unknown, Error, TaskActionPayload, { key: string | undefined }>({
    mutationFn: (payload) => runTaskAction(payload, settings.gatewayToken),
    onMutate: () => currentItemScope.current,
    onSuccess: async (_data, payload, sourceKey) => {
      onTaskActionSuccess?.(payload);
      await invalidateTaskQueries();
      if (payload.action === "delete" && sourceKey === currentItemScope.current) onClose();
    },
  });

  const retryMutation = useMutation<VideoTaskResponse, Error, RetryTaskPayload>({
    mutationFn: (payload) => runRetryTask(payload, settings.gatewayToken),
    onSuccess: (response) => invalidateTaskQueries(response.scene_id),
  });

  const reuseMutation = useMutation({
    mutationFn: (payload: ReuseTaskPayload) => buildReuseDraft(payload, settings.gatewayToken),
    onMutate: () => {
      settings.setPendingReuseDraft(null);
      settings.setPendingReuseError(null);
      settings.setPendingReuseLoading(true);
      navigate("/create");
      onClose();
      return useAppSettingsStore.getState().reuseRevision;
    },
    onSuccess: (draft, _payload, revision) => {
      if (useAppSettingsStore.getState().reuseRevision !== revision) return;
      settings.setPendingReuseDraft(draft);
      settings.setPendingReuseLoading(false);
    },
    onError: (error: Error, _payload, revision) => {
      if (useAppSettingsStore.getState().reuseRevision !== revision) return;
      settings.setPendingReuseLoading(false);
      settings.setPendingReuseError(error.message);
    },
  });

  const editMutation = useMutation<VideoTaskResponse, Error, EditImagePayload, { key: string | undefined }>({
    mutationFn: (payload) => submitImageEdit(payload, settings.gatewayToken),
    onMutate: () => currentItemScope.current,
    onSuccess: async (response, _payload, sourceKey) => {
      await invalidateTaskQueries(response.scene_id);
      if (sourceKey !== currentItemScope.current) return;
      navigate("/create", { state: { returnSessionId: response.scene_id } });
      onClose();
    },
  });

  const highResolutionCandidateMutation = useMutation<VideoTaskResponse, Error, HighResolutionCandidatePayload>({
    mutationFn: (payload) => submitHighResolutionCandidate(payload, settings.gatewayToken),
    onSuccess: (response) => invalidateTaskQueries(response.scene_id),
  });

  const resizeMutation = useMutation<VideoTaskResponse, Error, ResizeImagePayload>({
    mutationFn: (payload) => submitImageResize(payload, settings.gatewayToken),
    onSuccess: (response) => invalidateTaskQueries(response.scene_id),
  });

  useMutationFeedback(deleteMutation, lightboxKey);
  useMutationFeedback(retryMutation, lightboxKey);
  useMutationFeedback(highResolutionCandidateMutation, lightboxKey);
  useMutationFeedback(editMutation, lightboxKey);
  useEffect(() => resizeMutation.reset(), [lightboxKey, resizeMutation.reset]);

  if (!lightboxItem || !currentLightboxTask) return null;

  const sidebarActions = buildMediaSidebarActions({
    task: currentLightboxTask,
    t,
    deleteDisabled: deleteMutation.isPending,
    retryDisabled: retryMutation.isPending,
    showBothRetryActions: settings.showBothRetryActions,
    retryModeDefault: settings.retryModeDefault,
    supportsSeedRetry: providerSupportsSeedRetry(currentLightboxTask.provider),
    onDeleteConfirmed: () => deleteMutation.mutate({ taskId: currentLightboxTask.task_id, assetType: currentLightboxTask.asset_type, action: "delete" }),
    onCancelConfirmed: () => deleteMutation.mutate({ taskId: currentLightboxTask.task_id, assetType: currentLightboxTask.asset_type, action: "cancel" }),
    onRetry: (mode) => retryMutation.mutate({ task: currentLightboxTask, mode }),
  });
  const retryActions = retryMutation.isSuccess && retryMutation.variables?.task.task_id === currentLightboxTask.task_id
    ? { disabled: true, defaultLabel: t("works.retryQueuedSticky"), onDefault: () => undefined }
    : sidebarActions.retryActions;

  const imageIndex = lightboxItem.imageIndex ?? 0;
  const isCompletedImage = lightboxItem.kind === "image" && currentLightboxTask.status === "succeeded";

  const createHighResolutionCandidate = () => {
    if (!catalogQuery.data) { setValidationError(t("works.editOptionsUnavailable")); return; }
    setValidationError(null);
    retryMutation.reset();
    highResolutionCandidateMutation.mutate({ task: currentLightboxTask, imageIndex, catalog: catalogQuery.data });
  };

  return (
    <MediaOverlayFrame
      onClose={onClose}
      initialDetailsOpen={props.initialDetailsOpen}
      closeLabel={t("common.close")}
      detailsLabel={t("works.details")}
      closeDetailsLabel={t("works.closeDetails")}
      mediaToggleLabel={t("works.toggleOverlayActions")}
      isImage={lightboxItem.kind === "image"}
      feedback={(
        <>
          {validationError && !isEditPromptOpen ? <div className="media-overlay-export-toast" role="alert" data-error="true">{validationError}</div> : null}
          {!isCompletedImage && retryMutation.variables ? (
            <MediaOverlayGenerationFeedback kind="regenerate" pending={retryMutation.isPending} queued={retryMutation.isSuccess} error={retryMutation.error?.message} />
          ) : null}
          {deleteMutation.variables ? (
            <div className="media-overlay-export-toast" data-error={deleteMutation.isError} role={deleteMutation.isError ? "alert" : "status"}>
              {deleteMutation.error ? formatTaskActionErrorMessage(deleteMutation.variables, deleteMutation.error, t)
                : deleteMutation.isPending ? t("common.loading") : formatTaskActionSuccessMessage(deleteMutation.variables, t)}
            </div>
          ) : null}
        </>
      )}
      topActions={<MediaOverlayExportActions key={`${lightboxKey}:${lightboxItem.url}`} task={currentLightboxTask} downloadUrl={lightboxItem.url} />}
      bottomActions={isCompletedImage ? (
        <div className="media-overlay-action-stack" data-overlay-scroll="allow">
          <MediaOverlayImageActions
            key={lightboxKey}
            disabled={retryMutation.isPending || reuseMutation.isPending || highResolutionCandidateMutation.isPending || editMutation.isPending || resizeMutation.isPending}
            isEditPromptOpen={isEditPromptOpen}
            isResizeOptionsOpen={isResizeOptionsOpen}
            onCloseResize={() => setIsResizeOptionsOpen(false)}
            resize={{
              task: currentLightboxTask,
              catalog: catalogQuery.data,
              pending: resizeMutation.isPending,
              queued: resizeMutation.isSuccess,
              error: resizeMutation.error?.message,
              onDismissError: resizeMutation.reset,
              onQueued: () => {
                navigate("/create", { state: { returnSessionId: resizeMutation.data?.scene_id } });
                resizeMutation.reset();
                onClose();
              },
              onSubmit: (option) => {
                if (!catalogQuery.data) return;
                resizeMutation.mutate({ task: currentLightboxTask, imageIndex, resolution: option.value, resolutionLabel: option.label, catalog: catalogQuery.data });
              },
            }}
            onEdit={() => { setValidationError(null); setIsResizeOptionsOpen(false); setIsEditPromptOpen((v) => !v); setEditInstruction(""); }}
            onAdjustSize={() => { setIsEditPromptOpen(false); setIsResizeOptionsOpen((v) => !v); }}
            onRegenerate={() => {
              highResolutionCandidateMutation.reset();
              retryMutation.mutate({ task: currentLightboxTask, mode: providerSupportsSeedRetry(currentLightboxTask.provider) ? "new_seed" : "same_seed" });
            }}
            onGenerateHighResolutionCandidate={createHighResolutionCandidate}
          />
          {[{ mutation: retryMutation, kind: "regenerate" as const }, { mutation: highResolutionCandidateMutation, kind: "highResolutionCandidate" as const }].map(({ mutation, kind }) =>
            mutation.variables?.task.task_id === currentLightboxTask.task_id ? (
              <MediaOverlayGenerationFeedback key={kind} kind={kind} pending={mutation.isPending} queued={mutation.isSuccess} error={mutation.error?.message} />
            ) : null,
          )}
          {isEditPromptOpen ? (
            <MediaOverlayEditComposer
              value={editInstruction}
              onChange={setEditInstruction}
              pending={editMutation.isPending}
              error={editMutation.error ? t("works.editImageFailed", { message: editMutation.error.message }) : validationError}
              onSubmit={() => {
                if (!editInstruction.trim()) { setValidationError(t("works.editPromptRequired")); return; }
                if (!catalogQuery.data) { setValidationError(t("works.editOptionsUnavailable")); return; }
                setValidationError(null);
                editMutation.mutate({ task: currentLightboxTask, imageIndex, instruction: editInstruction, catalog: catalogQuery.data });
              }}
            />
          ) : null}
        </div>
      ) : null}
      media={(
        <AppLightboxStage
          items={lightboxItems}
          index={lightboxIndex}
          taskById={taskById}
          onIndexChange={(nextIndex) => {
            const item = lightboxItems[nextIndex];
            if (item && lightboxState) setLightboxState(lightboxIdentity(lightboxState.kind, item));
          }}
          onClose={onClose}
        />
      )}
      sidebar={(
        <MediaDetailSidebar
          key={lightboxKey}
          task={currentLightboxTask}
          catalog={catalogQuery.data}
          versionTasks={versionTasks.filter((v) => lightboxItems.some((item) => item.taskId === v.task_id))}
          onVersionSelect={(taskId) => {
            const item = lightboxItems.find((c) => c.taskId === taskId);
            if (item && lightboxState) setLightboxState(lightboxIdentity(lightboxState.kind, item));
          }}
          statusLabel={formatOverlayTaskStatus(currentLightboxTask, t)}
          updatedAtLabel={formatTime(currentLightboxTask.updated_at, locale === "zh-CN" ? "zh-CN" : "en-US")}
          downloadUrl={lightboxItem.url}
          onReuse={() => reuseMutation.mutate({ task: currentLightboxTask, imageIndex })}
          reuseDisabled={reuseMutation.isPending}
          gatewayToken={settings.gatewayToken}
          onDelete={sidebarActions.onDelete}
          deleteDisabled={sidebarActions.deleteDisabled}
          cancelAction={sidebarActions.cancelAction}
          retryActions={isCompletedImage ? undefined : retryActions}
          errorText={errorTask ? errorMessage(errorTask, { fallbackMessage: t("error.defaultFailure"), providerRetryRecommendedMessage: t("error.providerRetryRecommended") }) : null}
        />
      )}
    />
  );
}
