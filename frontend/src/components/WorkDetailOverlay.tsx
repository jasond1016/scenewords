import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { fetchCatalog, fetchTaskDetail } from "../api";
import { AppLightboxStage } from "./AppLightboxStage";
import { MediaOverlayEditComposer, MediaOverlayExportActions, MediaOverlayGenerationFeedback, MediaOverlayImageActions } from "./MediaOverlayActions";
import { MediaDetailSidebar } from "./MediaDetailSidebar";
import { MediaOverlayFrame } from "./MediaOverlayFrame";
import { useI18n } from "../i18n";
import {
  buildLightboxItems,
  resolveInitialLightboxState,
  type LightboxMediaItem,
} from "../lightbox";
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
import {
  buildMediaSidebarActions,
  formatOverlayTaskStatus,
  providerSupportsSeedRetry,
} from "../overlayTaskPresentation";
import { useAppSettingsStore } from "../state";
import { useMutationFeedback } from "../useActionFeedback";
import {
  useEscapeToClose,
  useOverlayScrollLock,
} from "../useMediaOverlay";
import type { VideoTaskDetail, VideoTaskResponse } from "../types";
import {
  errorMessage,
  formatTime,
} from "../utils";
interface Props {
  tasks: VideoTaskDetail[];
  initialTaskId: string;
  initialItemKey?: string;
  initialAction?: "edit" | "resize";
  initialDetailsOpen?: boolean;
  onClose: () => void;
}

function lightboxIdentity(kind: "image" | "video", item: LightboxMediaItem) {
  return { kind, taskId: item.taskId, imageIndex: item.imageIndex };
}

export function WorkDetailOverlay(props: Props) {
  const { tasks, initialTaskId, initialItemKey, initialAction, onClose } = props;
  const { locale, t } = useI18n();
  const settings = useAppSettingsStore();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const imageLightboxItems = useMemo(() => buildLightboxItems(tasks, "image"), [tasks]);
  const videoLightboxItems = useMemo(() => buildLightboxItems(tasks, "video"), [tasks]);
  const [lightboxState, setLightboxState] = useState(() => {
    const initialState = resolveInitialLightboxState(
      initialTaskId,
      tasks,
      imageLightboxItems,
      videoLightboxItems,
    );
    if (!initialState) return null;
    const items = initialState.kind === "image" ? imageLightboxItems : videoLightboxItems;
    const item = (initialItemKey && items.find((candidate) => candidate.taskId === initialTaskId && candidate.key === initialItemKey)) || items[initialState.index];
    return item ? lightboxIdentity(initialState.kind, item) : null;
  });
  const initialIdentity = useRef(lightboxState);
  const initialActionMatches = useRef(imageLightboxItems.some((item) => item.taskId === initialTaskId && item.key === initialItemKey));
  const isLightboxOpen = lightboxState !== null;
  const taskById = useMemo(
    () => new Map(tasks.map((task) => [task.task_id, task])),
    [tasks],
  );

  const lightboxItems = lightboxState?.kind === "video" ? videoLightboxItems : imageLightboxItems;
  const lightboxIndex = lightboxState ? lightboxItems.findIndex((item) =>
    item.taskId === lightboxState.taskId && item.imageIndex === lightboxState.imageIndex,
  ) : -1;
  const lightboxItem = lightboxItems[lightboxIndex] ?? null;
  const lightboxKey = lightboxState ? JSON.stringify(lightboxState) : undefined;
  const currentLightboxTask = lightboxItem
    ? taskById.get(lightboxItem.taskId) ?? null
    : null;
  const versionTasks = useMemo(
    () =>
      currentLightboxTask?.generation_id
        ? tasks
            .filter((task) => task.generation_id === currentLightboxTask.generation_id)
            .sort((left, right) => (left.version_number ?? 0) - (right.version_number ?? 0))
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
    queryKey: [
      "task-detail",
      settings.gatewayToken,
      currentLightboxTask?.asset_type,
      currentLightboxTask?.task_id,
    ],
    queryFn: async () => {
      if (!currentLightboxTask) {
        throw new Error("Missing task context");
      }
      return fetchTaskDetail(
        currentLightboxTask.task_id,
        settings.gatewayToken,
        currentLightboxTask.asset_type,
      );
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

  useEffect(() => {
    if (lightboxIndex < 0) {
      onClose();
    }
  }, [lightboxIndex, onClose]);

  useEscapeToClose(isLightboxOpen, onClose);

  const deleteMutation = useMutation<unknown, Error, TaskActionPayload, { key: string | undefined }>({
    mutationFn: (payload) => runTaskAction(payload, settings.gatewayToken),
    onMutate: () => currentItemScope.current,
    onSuccess: async (_data, payload, sourceKey) => {
      await queryClient.invalidateQueries({ queryKey: ["tasks", settings.gatewayToken] });
      if (payload.action === "delete" && sourceKey === currentItemScope.current) onClose();
    },
  });

  const retryMutation = useMutation<VideoTaskResponse, Error, RetryTaskPayload>({
    mutationFn: (payload) => runRetryTask(payload, settings.gatewayToken),
    onSuccess: async (response) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["tasks", settings.gatewayToken] }),
        queryClient.invalidateQueries({ queryKey: ["scenes", settings.gatewayToken] }),
        queryClient.invalidateQueries({ queryKey: ["scene", settings.gatewayToken, response.scene_id] }),
      ]);
    },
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
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["tasks", settings.gatewayToken] }),
        queryClient.invalidateQueries({ queryKey: ["scenes", settings.gatewayToken] }),
        queryClient.invalidateQueries({
          queryKey: ["scene", settings.gatewayToken, response.scene_id],
        }),
      ]);
      if (sourceKey !== currentItemScope.current) return;
      navigate("/create", { state: { returnSessionId: response.scene_id } });
      onClose();
    },
  });

  const highResolutionCandidateMutation = useMutation<VideoTaskResponse, Error, HighResolutionCandidatePayload>({
    mutationFn: (payload) => submitHighResolutionCandidate(payload, settings.gatewayToken),
    onSuccess: async (response) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["tasks", settings.gatewayToken] }),
        queryClient.invalidateQueries({ queryKey: ["scenes", settings.gatewayToken] }),
        queryClient.invalidateQueries({
          queryKey: ["scene", settings.gatewayToken, response.scene_id],
        }),
      ]);
    },
  });

  const resizeMutation = useMutation<VideoTaskResponse, Error, ResizeImagePayload>({
    mutationFn: (payload) => submitImageResize(payload, settings.gatewayToken),
    onSuccess: async (response) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["tasks", settings.gatewayToken] }),
        queryClient.invalidateQueries({ queryKey: ["scenes", settings.gatewayToken] }),
        queryClient.invalidateQueries({
          queryKey: ["scene", settings.gatewayToken, response.scene_id],
        }),
      ]);
    },
  });
  useMutationFeedback(deleteMutation, lightboxKey);
  useMutationFeedback(retryMutation, lightboxKey);
  useMutationFeedback(highResolutionCandidateMutation, lightboxKey);
  useMutationFeedback(editMutation, lightboxKey);
  useEffect(() => resizeMutation.reset(), [lightboxKey, resizeMutation.reset]);

  if (!lightboxItem || !currentLightboxTask) {
    return null;
  }

  const sidebarActions = buildMediaSidebarActions({
    task: currentLightboxTask,
    t,
    deleteDisabled: deleteMutation.isPending,
    retryDisabled: retryMutation.isPending,
    showBothRetryActions: settings.showBothRetryActions,
    retryModeDefault: settings.retryModeDefault,
    supportsSeedRetry: providerSupportsSeedRetry(currentLightboxTask.provider),
    onDeleteConfirmed: () => {
      deleteMutation.mutate({
        taskId: currentLightboxTask.task_id,
        assetType: currentLightboxTask.asset_type,
        action: "delete",
      });
    },
    onCancelConfirmed: () => {
      deleteMutation.mutate({
        taskId: currentLightboxTask.task_id,
        assetType: currentLightboxTask.asset_type,
        action: "cancel",
      });
    },
    onRetry: (mode) =>
      retryMutation.mutate({
        task: currentLightboxTask,
        mode,
      }),
  });
  const retryActions =
    retryMutation.isSuccess && retryMutation.variables?.task.task_id === currentLightboxTask.task_id
      ? {
          disabled: true,
          defaultLabel: t("works.retryQueuedSticky"),
          onDefault: () => undefined,
        }
      : sidebarActions.retryActions;

  const reuseCurrentImage = () => {
    reuseMutation.mutate({
      task: currentLightboxTask,
      imageIndex: lightboxItem.imageIndex ?? 0,
    });
  };

  const createHighResolutionCandidate = () => {
    if (!catalogQuery.data) {
      setValidationError(t("works.editOptionsUnavailable"));
      return;
    }
    setValidationError(null);
    retryMutation.reset();
    highResolutionCandidateMutation.mutate({
      task: currentLightboxTask,
      imageIndex: lightboxItem.imageIndex ?? 0,
      catalog: catalogQuery.data,
    });
  };

  return (
    <>
      <MediaOverlayFrame
        onClose={onClose}
        initialDetailsOpen={props.initialDetailsOpen}
        closeLabel={t("common.close")}
        detailsLabel={t("works.details")}
        closeDetailsLabel={t("works.closeDetails")}
        mediaToggleLabel={t("works.toggleOverlayActions")}
        isImage={lightboxItem.kind === "image"}
        feedback={<>
          {validationError && !isEditPromptOpen ? <div className="media-overlay-export-toast" role="alert" data-error="true">{validationError}</div> : null}
          {!(lightboxItem.kind === "image" && currentLightboxTask.status === "succeeded") && retryMutation.variables ? (
            <MediaOverlayGenerationFeedback kind="regenerate" pending={retryMutation.isPending} queued={retryMutation.isSuccess} error={retryMutation.error?.message} />
          ) : null}
          {deleteMutation.variables ? (
            <div className="media-overlay-export-toast" data-error={deleteMutation.isError} role={deleteMutation.isError ? "alert" : "status"}>
              {deleteMutation.error ? formatTaskActionErrorMessage(deleteMutation.variables, deleteMutation.error, t)
                : deleteMutation.isPending ? t("common.loading") : formatTaskActionSuccessMessage(deleteMutation.variables, t)}
            </div>
          ) : null}
        </>}
        topActions={
          <MediaOverlayExportActions key={`${lightboxKey}:${lightboxItem.url}`} task={currentLightboxTask} downloadUrl={lightboxItem.url} />
        }
        bottomActions={
          lightboxItem.kind === "image" && currentLightboxTask.status === "succeeded" ? (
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
                    resizeMutation.mutate({
                      task: currentLightboxTask,
                      imageIndex: lightboxItem.imageIndex ?? 0,
                      resolution: option.value,
                      resolutionLabel: option.label,
                      catalog: catalogQuery.data,
                    });
                  },
                }}
                onEdit={() => {
                  setValidationError(null);
                  setIsResizeOptionsOpen(false);
                  setIsEditPromptOpen((open) => !open);
                  setEditInstruction("");
                }}
                onAdjustSize={() => {
                  setIsEditPromptOpen(false);
                  setIsResizeOptionsOpen((open) => !open);
                }}
                onRegenerate={() => {
                  highResolutionCandidateMutation.reset();
                  retryMutation.mutate({
                    task: currentLightboxTask,
                    mode: providerSupportsSeedRetry(currentLightboxTask.provider) ? "new_seed" : "same_seed",
                  });
                }}
                onGenerateHighResolutionCandidate={createHighResolutionCandidate}
              />
              {[{ mutation: retryMutation, kind: "regenerate" as const }, { mutation: highResolutionCandidateMutation, kind: "highResolutionCandidate" as const }].map(({ mutation, kind }) =>
                mutation.variables?.task.task_id === currentLightboxTask.task_id ? (
                  <MediaOverlayGenerationFeedback
                    key={kind}
                    kind={kind}
                    pending={mutation.isPending}
                    queued={mutation.isSuccess}
                    error={mutation.error?.message}
                  />
                ) : null,
              )}
              {isEditPromptOpen ? (
                <MediaOverlayEditComposer
                  value={editInstruction}
                  onChange={setEditInstruction}
                  pending={editMutation.isPending}
                  error={editMutation.error ? t("works.editImageFailed", { message: editMutation.error.message }) : validationError}
                  onSubmit={() => {
                    if (!editInstruction.trim()) {
                      setValidationError(t("works.editPromptRequired"));
                      return;
                    }
                    if (!catalogQuery.data) {
                      setValidationError(t("works.editOptionsUnavailable"));
                      return;
                    }
                    setValidationError(null);
                    editMutation.mutate({
                      task: currentLightboxTask,
                      imageIndex: lightboxItem.imageIndex ?? 0,
                      instruction: editInstruction,
                      catalog: catalogQuery.data,
                    });
                  }}
                />
              ) : null}
            </div>
          ) : null
        }
        media={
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
        }
        sidebar={
          <MediaDetailSidebar
            key={lightboxKey}
            task={currentLightboxTask}
            catalog={catalogQuery.data}
            versionTasks={versionTasks.filter((version) => lightboxItems.some((item) => item.taskId === version.task_id))}
            onVersionSelect={(taskId) => {
              const item = lightboxItems.find((item) => item.taskId === taskId);
              if (item && lightboxState) {
                setLightboxState(lightboxIdentity(lightboxState.kind, item));
              }
            }}
            statusLabel={formatOverlayTaskStatus(currentLightboxTask, t)}
            updatedAtLabel={formatTime(currentLightboxTask.updated_at, locale === "zh-CN" ? "zh-CN" : "en-US")}
            downloadUrl={lightboxItem.url}
            onReuse={reuseCurrentImage}
            reuseDisabled={reuseMutation.isPending}
            gatewayToken={settings.gatewayToken}
            onDelete={sidebarActions.onDelete}
            deleteDisabled={sidebarActions.deleteDisabled}
            cancelAction={sidebarActions.cancelAction}
            retryActions={currentLightboxTask.asset_type === "image" && currentLightboxTask.status === "succeeded" ? undefined : retryActions}
            errorText={
              errorTask
                ? errorMessage(errorTask, {
                    fallbackMessage: t("error.defaultFailure"),
                    providerRetryRecommendedMessage: t("error.providerRetryRecommended"),
                  })
                : null
            }
          />
        }
      />
    </>
  );
}
