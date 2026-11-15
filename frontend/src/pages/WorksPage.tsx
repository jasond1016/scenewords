import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import {
  Check,
  CircleNotch,
  MagnifyingGlass,
  Play,
  WarningCircle,
} from "@phosphor-icons/react";
import { fetchCatalog, fetchTaskDetail, fetchTaskPage } from "../api";
import { AppLightboxStage } from "../components/AppLightboxStage";
import { HeaderActions } from "../components/AppTopBar";
import { Dropdown, DropdownOption } from "../components/Dropdown";
import { EmptyStateWorks } from "../components/Skeletons";
import { MediaOverlayEditComposer, MediaOverlayExportActions, MediaOverlayGenerationFeedback, MediaOverlayImageActions } from "../components/MediaOverlayActions";
import { MediaDetailSidebar } from "../components/MediaDetailSidebar";
import { MediaOverlayFrame } from "../components/MediaOverlayFrame";
import { useI18n, type TranslateFn } from "../i18n";
import {
  buildLightboxItems,
  extractVideoPoster,
  inferTaskAspectRatio,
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
import { useFeedbackTimeout, useMutationFeedback } from "../useActionFeedback";
import {
  useEscapeToClose,
  useOverlayScrollLock,
} from "../useMediaOverlay";
import type { VideoTaskDetail, VideoTaskResponse } from "../types";
import {
  errorMessage,
  extractImageUrls,
  formatTime,
} from "../utils";

interface Props {
  tasks: VideoTaskDetail[];
  loading: boolean;
}

type BrowseFilter = "all" | "image" | "video";
type SortOrder = "recent" | "oldest";
const TASK_PAGE_SIZE = 50;
const ALL_PROJECTS = "__all__";
const STANDALONE_PROJECT = "__standalone__";
const GRID_GAP = 8;

function lightboxIdentity(kind: "image" | "video", item: LightboxMediaItem) {
  return { kind, taskId: item.taskId, imageIndex: item.imageIndex };
}

export function WorksPage(props: Props) {
  const { tasks, loading } = props;
  const { locale, t } = useI18n();
  const settings = useAppSettingsStore();
  const queryClient = useQueryClient();
  const location = useLocation();
  const navigate = useNavigate();
  const handledTaskDeepLinkRef = useRef<string>("");
  const loadMoreSentinelRef = useRef<HTMLDivElement | null>(null);
  const gatewayRef = useRef({ token: settings.gatewayToken, revision: 0 });
  if (gatewayRef.current.token !== settings.gatewayToken) {
    gatewayRef.current = { token: settings.gatewayToken, revision: gatewayRef.current.revision + 1 };
  }
  const [gatewayRevision, setGatewayRevision] = useState(0);
  const deletedRef = useRef({ gateway: gatewayRef.current, ids: new Set<string>() });
  if (deletedRef.current.gateway !== gatewayRef.current) {
    deletedRef.current = { gateway: gatewayRef.current, ids: new Set() };
  }

  const [browseFilter, setBrowseFilter] = useState<BrowseFilter>("all");
  const [sortOrder, setSortOrder] = useState<SortOrder>("recent");
  const [projectFilter, setProjectFilter] = useState(ALL_PROJECTS);
  const [searchQuery, setSearchQuery] = useState("");
  const [providerFilter, setProviderFilter] = useState("all");
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const [selectMode, setSelectMode] = useState(false);
  const [checkedIds, setCheckedIds] = useState<Set<string>>(() => new Set());
  const [measuredRatios, setMeasuredRatios] = useState<Record<string, number>>({});
  const [hintFeedback, setHintFeedback] = useState<{ message: string; error: boolean } | null>(null);
  const hint = hintFeedback?.message ?? "";
  const setHint = useCallback((message: string, error = false) => setHintFeedback({ message, error }), []);
  const clearHint = useCallback(() => setHintFeedback(null), []);
  useFeedbackTimeout(clearHint, hintFeedback, !!hintFeedback && !hintFeedback.error);
  const [lightboxState, setLightboxState] = useState<{ kind: "image" | "video"; taskId: string; imageIndex: number | undefined } | null>(null);
  const [extraTasks, setExtraTasks] = useState<VideoTaskDetail[]>([]);
  const [extraScope, setExtraScope] = useState(gatewayRef.current);
  const [nextOffset, setNextOffset] = useState(TASK_PAGE_SIZE);
  const [hasMorePages, setHasMorePages] = useState(() => inferHasMorePages(tasks));
  const isLightboxOpen = lightboxState !== null;
  const allTasks = useMemo(() => mergeTaskLists(extraScope === gatewayRef.current ? extraTasks : [], tasks)
    .filter((task) => !deletedRef.current.ids.has(task.task_id)), [extraScope, extraTasks, tasks, settings.gatewayToken, gatewayRevision]);
  const taskById = useMemo(
    () => new Map(allTasks.map((task) => [task.task_id, task])),
    [allTasks],
  );

  useEffect(() => {
    setExtraTasks([]);
    setExtraScope(gatewayRef.current);
    setNextOffset(TASK_PAGE_SIZE);
    setHasMorePages(inferHasMorePages(tasks));
    setLightboxState(null);
    setCheckedIds(new Set());
    setSelectMode(false);
    clearHint();
    handledTaskDeepLinkRef.current = "";
  }, [settings.gatewayToken, gatewayRevision]);

  useEffect(() => {
    if (nextOffset === TASK_PAGE_SIZE) {
      setHasMorePages(inferHasMorePages(tasks));
    }
  }, [nextOffset, tasks]);

  const completedTasks = useMemo(
    () =>
      allTasks
        .filter((task) => task.status !== "queued" && task.status !== "running")
        .sort((left, right) => Date.parse(right.created_at) - Date.parse(left.created_at)),
    [allTasks],
  );

  const providerOptions = useMemo(
    () =>
      Array.from(
        new Set(
          completedTasks
            .map((task) => task.provider)
            .filter((provider): provider is string => Boolean(provider)),
        ),
      ).sort((left, right) => left.localeCompare(right)),
    [completedTasks],
  );
  const projectOptions = useMemo(() => {
    const byId = new Map<string, { id: string; title: string; count: number }>();
    for (const task of allTasks) {
      if (!task.scene_id) {
        continue;
      }
      const current = byId.get(task.scene_id);
      if (current) {
        current.count += 1;
      } else {
        byId.set(task.scene_id, {
          id: task.scene_id,
          title: task.scene_title || task.scene_id.slice(0, 8),
          count: 1,
        });
      }
    }
    return Array.from(byId.values()).sort((left, right) => left.title.localeCompare(right.title));
  }, [allTasks]);
  const kindCounts = useMemo(
    () => ({
      all: completedTasks.length,
      image: completedTasks.filter((task) => task.asset_type === "image").length,
      video: completedTasks.filter((task) => task.asset_type === "video").length,
    }),
    [completedTasks],
  );

  const normalizedSearchQuery = searchQuery.trim().toLowerCase();
  const filteredTasks = useMemo(() => {
    let nextList = allTasks;
    if (browseFilter !== "all") {
      nextList = nextList.filter((task) => task.asset_type === browseFilter);
    }
    if (projectFilter === STANDALONE_PROJECT) {
      nextList = nextList.filter((task) => !task.scene_id);
    } else if (projectFilter !== ALL_PROJECTS) {
      nextList = nextList.filter((task) => task.scene_id === projectFilter);
    }
    if (providerFilter !== "all") {
      nextList = nextList.filter((task) => task.provider === providerFilter);
    }
    if (normalizedSearchQuery) {
      nextList = nextList.filter((task) => {
        const searchable = [
          task.task_id,
          task.provider,
          task.model,
          task.scene_title ?? "",
          task.prompt ?? "",
        ]
          .join(" ")
          .toLowerCase();
        return searchable.includes(normalizedSearchQuery);
      });
    }
    const direction = sortOrder === "recent" ? -1 : 1;
    return [...nextList].sort(
      (left, right) => direction * (Date.parse(left.created_at) - Date.parse(right.created_at)),
    );
  }, [allTasks, browseFilter, normalizedSearchQuery, projectFilter, providerFilter, sortOrder]);
  const assetList = useMemo(
    () => filteredTasks.filter((task) => task.status !== "queued" && task.status !== "running"),
    [filteredTasks],
  );
  const inProgressList = useMemo(
    () => filteredTasks.filter((task) => task.status === "queued" || task.status === "running"),
    [filteredTasks],
  );
  const gridTasks = useMemo(() => [...inProgressList, ...assetList], [assetList, inProgressList]);

  useEffect(() => {
    if (!assetList.length) {
      setSelectedTaskId(null);
      return;
    }
    if (!selectedTaskId || !assetList.some((task) => task.task_id === selectedTaskId)) {
      setSelectedTaskId(assetList[0].task_id);
    }
  }, [assetList, selectedTaskId]);

  useEffect(() => {
    setCheckedIds((current) => {
      if (!current.size) {
        return current;
      }
      const visible = new Set(assetList.map((task) => task.task_id));
      const next = new Set(Array.from(current).filter((id) => visible.has(id)));
      return next.size === current.size ? current : next;
    });
  }, [assetList]);

  const imageLightboxItems = useMemo(() => buildLightboxItems(assetList, "image"), [assetList]);
  const videoLightboxItems = useMemo(() => buildLightboxItems(assetList, "video"), [assetList]);
  const allImageLightboxItems = useMemo(
    () => buildLightboxItems(completedTasks, "image"),
    [completedTasks],
  );
  const allVideoLightboxItems = useMemo(
    () => buildLightboxItems(completedTasks, "video"),
    [completedTasks],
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
    () => currentLightboxTask?.generation_id
      ? allTasks
          .filter((task) => task.generation_id === currentLightboxTask.generation_id)
          .sort((left, right) => (left.version_number ?? 0) - (right.version_number ?? 0))
      : [],
    [allTasks, currentLightboxTask?.generation_id],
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
    setIsEditPromptOpen(false);
    setEditInstruction("");
    setIsResizeOptionsOpen(false);
    setValidationError(null);
    clearHint();
  }, [lightboxKey, clearHint]);

  useOverlayScrollLock(isLightboxOpen);

  useEffect(() => {
    if (lightboxState && lightboxIndex < 0) {
      setLightboxState(null);
    }
  }, [lightboxIndex, lightboxState]);

  useEscapeToClose(isLightboxOpen, () => setLightboxState(null));
  useEscapeToClose(selectMode && !isLightboxOpen, () => exitSelectMode());

  const openImageLightbox = (taskId: string, imageUrl?: string) => {
    const item = imageLightboxItems.find(
      (item) => item.taskId === taskId && (!imageUrl || item.url === imageUrl),
    );
    if (item) {
      setLightboxState(lightboxIdentity("image", item));
    }
  };

  const openVideoLightbox = (taskId: string, videoUrl?: string) => {
    const item = videoLightboxItems.find(
      (item) => item.taskId === taskId && (!videoUrl || item.url === videoUrl),
    );
    if (item) {
      setLightboxState(lightboxIdentity("video", item));
    }
  };

  useEffect(() => {
    const taskId = new URLSearchParams(location.search).get("taskId")?.trim() ?? "";
    if (!taskId) {
      handledTaskDeepLinkRef.current = "";
      return;
    }
    if (handledTaskDeepLinkRef.current === taskId) {
      return;
    }
    const targetTask = completedTasks.find((task) => task.task_id === taskId);
    if (!targetTask) {
      return;
    }

    handledTaskDeepLinkRef.current = taskId;
    setBrowseFilter("all");
    setProjectFilter(ALL_PROJECTS);
    setProviderFilter("all");
    setSearchQuery("");
    setSelectedTaskId(taskId);

    if (targetTask.asset_type === "video") {
      const item = allVideoLightboxItems.find((item) => item.taskId === taskId);
      if (item) {
        setLightboxState(lightboxIdentity("video", item));
      }
      return;
    }
    const item = allImageLightboxItems.find((item) => item.taskId === taskId);
    if (item) {
      setLightboxState(lightboxIdentity("image", item));
    }
  }, [allImageLightboxItems, allVideoLightboxItems, completedTasks, location.search, settings.gatewayToken, gatewayRevision]);

  const deleteMutation = useMutation<unknown, Error, TaskActionPayload, { key: string | undefined }>({
    mutationFn: (payload) => runTaskAction(payload, settings.gatewayToken),
    onMutate: () => currentItemScope.current,
    onSuccess: async (_data, payload, sourceKey) => {
      setSelectedTaskId((current) => (current === payload.taskId ? null : current));
      setExtraTasks((current) => current.filter((task) => task.task_id !== payload.taskId));
      await queryClient.invalidateQueries({ queryKey: ["tasks", settings.gatewayToken] });
      await queryClient.invalidateQueries({ queryKey: ["task-cost-summary", settings.gatewayToken] });
      if (payload.action === "delete" && sourceKey === currentItemScope.current) setLightboxState(null);
    },
  });

  const bulkDeleteMutation = useMutation({
    mutationFn: async ({ targets, gateway }: { targets: VideoTaskDetail[]; gateway: typeof gatewayRef.current }) => {
      const deleted: string[] = [];
      for (const task of targets) {
        try {
          await runTaskAction(
            { taskId: task.task_id, assetType: task.asset_type, action: "delete" },
            gateway.token,
          );
          deleted.push(task.task_id);
        } catch (error) {
          return { deleted, error: error instanceof Error ? error.message : String(error) };
        }
      }
      return { deleted, error: null };
    },
    onSuccess: async ({ deleted, error }, { gateway }) => {
      const removed = new Set(deleted);
      if (gateway.token === gatewayRef.current.token && removed.size) {
        if (deletedRef.current.gateway !== gatewayRef.current) {
          deletedRef.current = { gateway: gatewayRef.current, ids: new Set() };
        }
        for (const id of removed) deletedRef.current.ids.add(id);
        setExtraTasks((current) => current.filter((task) => !removed.has(task.task_id)));
      }
      if (gateway !== gatewayRef.current) return;
      setCheckedIds((current) => new Set([...current].filter((id) => !removed.has(id))));
      if (error) {
        setHint(`${t("works.deletedCount", { count: deleted.length })} ${t("works.deleteFailed", { message: error })}`, true);
      } else {
        setHint(t("works.deletedCount", { count: deleted.length }));
        exitSelectMode();
      }
    },
    onSettled: async (_data, _error, { gateway }) => {
      await queryClient.invalidateQueries({ queryKey: ["tasks", gateway.token] });
      await queryClient.invalidateQueries({ queryKey: ["task-cost-summary", gateway.token] });
    },
  });

  const retryMutation = useMutation<VideoTaskResponse, Error, RetryTaskPayload>({
    mutationFn: (payload) => runRetryTask(payload, settings.gatewayToken),
    onSuccess: async (response) => {
      await queryClient.invalidateQueries({ queryKey: ["tasks", settings.gatewayToken] });
      await queryClient.invalidateQueries({ queryKey: ["task-cost-summary", settings.gatewayToken] });
      await queryClient.invalidateQueries({ queryKey: ["scenes", settings.gatewayToken] });
      await queryClient.invalidateQueries({ queryKey: ["scene", settings.gatewayToken, response.scene_id] });
    },
  });
  const reuseMutation = useMutation({
    mutationFn: (payload: ReuseTaskPayload) => buildReuseDraft(payload, settings.gatewayToken),
    onMutate: () => {
      settings.setPendingReuseDraft(null);
      settings.setPendingReuseError(null);
      settings.setPendingReuseLoading(true);
      navigate("/create");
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
  const highResolutionCandidateMutation = useMutation({
    mutationFn: (payload: HighResolutionCandidatePayload) =>
      submitHighResolutionCandidate(payload, settings.gatewayToken),
    onSuccess: async (response) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["tasks", settings.gatewayToken] }),
        queryClient.invalidateQueries({ queryKey: ["task-cost-summary", settings.gatewayToken] }),
        queryClient.invalidateQueries({ queryKey: ["scenes", settings.gatewayToken] }),
        queryClient.invalidateQueries({
          queryKey: ["scene", settings.gatewayToken, response.scene_id],
        }),
      ]);
    },
  });
  const editMutation = useMutation<VideoTaskResponse, Error, EditImagePayload, { key: string | undefined }>({
    mutationFn: (payload) => submitImageEdit(payload, settings.gatewayToken),
    onMutate: () => currentItemScope.current,
    onSuccess: async (response, _payload, sourceKey) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["tasks", settings.gatewayToken] }),
        queryClient.invalidateQueries({ queryKey: ["task-cost-summary", settings.gatewayToken] }),
        queryClient.invalidateQueries({ queryKey: ["scenes", settings.gatewayToken] }),
        queryClient.invalidateQueries({
          queryKey: ["scene", settings.gatewayToken, response.scene_id],
        }),
      ]);
      if (sourceKey !== currentItemScope.current) return;
      setLightboxState(null);
      navigate("/create", { state: { returnSessionId: response.scene_id } });
    },
  });
  const resizeMutation = useMutation<VideoTaskResponse, Error, ResizeImagePayload>({
    mutationFn: (payload) => submitImageResize(payload, settings.gatewayToken),
    onSuccess: async (response) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["tasks", settings.gatewayToken] }),
        queryClient.invalidateQueries({ queryKey: ["task-cost-summary", settings.gatewayToken] }),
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
  const loadMoreMutation = useMutation({
    mutationFn: ({ gateway, offset }: { gateway: typeof gatewayRef.current; offset: number }) =>
      fetchTaskPage(TASK_PAGE_SIZE, gateway.token, "summary", offset),
    onSuccess: (page, { gateway }) => {
      if (gateway !== gatewayRef.current) return;
      setExtraTasks((current) => mergeTaskLists(current, page.tasks));
      setNextOffset((current) => current + TASK_PAGE_SIZE);
      setHasMorePages(page.has_more);
    },
    onError: (error: Error, { gateway }) => {
      if (gateway !== gatewayRef.current) return;
      setHint(t("works.loadMoreFailed", { message: error.message }), true);
    },
  });

  useEffect(() => {
    loadMoreMutation.reset();
    bulkDeleteMutation.reset();
  }, [settings.gatewayToken, gatewayRevision, loadMoreMutation.reset, bulkDeleteMutation.reset]);

  useEffect(() => {
    const unsubscribe = useAppSettingsStore.subscribe((state, previous) => {
      if (state.gatewayToken === previous.gatewayToken) return;
      gatewayRef.current = { token: state.gatewayToken, revision: gatewayRef.current.revision + 1 };
      setGatewayRevision(gatewayRef.current.revision);
    });
    return () => {
      unsubscribe();
      gatewayRef.current = { ...gatewayRef.current };
    };
  }, []);

  useEffect(() => {
    const sentinel = loadMoreSentinelRef.current;
    if (!sentinel || !hasMorePages || loadMoreMutation.isPending) {
      return;
    }

    const gateway = gatewayRef.current;
    const observer = new IntersectionObserver(
      ([entry]) => {
        if (entry?.isIntersecting && !loadMoreMutation.isPending && gateway === gatewayRef.current) {
          loadMoreMutation.mutate({ gateway, offset: nextOffset });
        }
      },
      {
        rootMargin: "1200px 0px",
        threshold: 0.01,
      },
    );

    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [hasMorePages, loadMoreMutation, nextOffset]);

  function exitSelectMode() {
    setSelectMode(false);
    setCheckedIds(new Set());
  }

  const toggleChecked = (taskId: string) => {
    setCheckedIds((current) => {
      const next = new Set(current);
      if (next.has(taskId)) {
        next.delete(taskId);
      } else {
        next.add(taskId);
      }
      return next;
    });
  };

  const recordRatio = (taskId: string, ratio: number) => {
    if (!Number.isFinite(ratio) || ratio <= 0) {
      return;
    }
    setMeasuredRatios((current) => {
      const previous = current[taskId];
      if (previous != null && Math.abs(previous - ratio) < 0.01) {
        return current;
      }
      return { ...current, [taskId]: ratio };
    });
  };

  const sidebarActions = currentLightboxTask
    ? buildMediaSidebarActions({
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
      })
    : null;
  const retryActions =
    currentLightboxTask && retryMutation.isSuccess && retryMutation.variables?.task.task_id === currentLightboxTask.task_id
      ? {
          disabled: true,
          defaultLabel: t("works.retryQueuedSticky"),
          onDefault: () => undefined,
        }
      : sidebarActions?.retryActions;

  const reuseCurrentImage = () => {
    if (!currentLightboxTask || !lightboxItem) {
      return;
    }
    reuseMutation.mutate({
      task: currentLightboxTask,
      imageIndex: lightboxItem.imageIndex ?? 0,
    });
  };

  const submitHighResolutionCandidateForImage = () => {
    if (!currentLightboxTask || !lightboxItem) {
      return;
    }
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

  const kindLabels: Record<BrowseFilter, string> = {
    all: t("works.filter.all"),
    image: t("works.kindImage"),
    video: t("works.kindVideo"),
  };
  const kindTriggerLabel =
    browseFilter !== "all"
      ? kindLabels[browseFilter]
      : kindLabels.all;
  const projectTriggerLabel =
    projectFilter === ALL_PROJECTS
      ? providerFilter !== "all"
        ? providerFilter
        : t("works.filter.project")
      : projectFilter === STANDALONE_PROJECT
        ? t("works.filter.standalone")
        : projectOptions.find((option) => option.id === projectFilter)?.title ?? t("works.filter.project");
  const checkedTasks = assetList.filter((task) => checkedIds.has(task.task_id));

  return (
    <div className="flex w-full flex-col">
      <HeaderActions mobileMenu>
        <button
          type="button"
          className={`btn-outline ${selectMode ? "btn-outline-active" : ""}`}
          onClick={() => (selectMode ? exitSelectMode() : setSelectMode(true))}
          disabled={!selectMode && !assetList.length}
        >
          {selectMode ? t("works.selectDone") : t("works.select")}
        </button>
      </HeaderActions>

      <header className="page-header">
        <h1 className="page-title">{t("works.title")}</h1>
      </header>

      <div className="asset-toolbar">
        <label className="search-field">
          <MagnifyingGlass size={13} weight="regular" className="shrink-0" />
          <input
            value={searchQuery}
            onChange={(event) => setSearchQuery(event.target.value)}
            placeholder={t("works.searchPlaceholder")}
            aria-label={t("works.searchPlaceholder")}
          />
        </label>
        <Dropdown label={kindTriggerLabel} highlighted={browseFilter !== "all"}>
          {(close) => (
            <>
              <p className="menu-section-label">{t("works.filter.kind")}</p>
              {(["all", "image", "video"] as BrowseFilter[]).map((value) => (
                <DropdownOption
                  key={value}
                  label={kindLabels[value]}
                  meta={kindCounts[value]}
                  selected={browseFilter === value}
                  onSelect={() => {
                    setBrowseFilter(value);
                    close();
                  }}
                />
              ))}
            </>
          )}
        </Dropdown>
        <Dropdown label={sortOrder === "recent" ? t("works.filter.recent") : t("works.filter.oldest")}>
          {(close) => (
            <>
              <p className="menu-section-label">{t("works.filter.sort")}</p>
              {(["recent", "oldest"] as SortOrder[]).map((value) => (
                <DropdownOption
                  key={value}
                  label={value === "recent" ? t("works.filter.recent") : t("works.filter.oldest")}
                  selected={sortOrder === value}
                  onSelect={() => {
                    setSortOrder(value);
                    close();
                  }}
                />
              ))}
            </>
          )}
        </Dropdown>
        <Dropdown
          label={projectTriggerLabel}
          highlighted={projectFilter !== ALL_PROJECTS || providerFilter !== "all"}
        >
          {(close) => (
            <>
              <p className="menu-section-label">{t("works.filter.project")}</p>
              <DropdownOption
                label={t("works.filter.allProjects")}
                selected={projectFilter === ALL_PROJECTS}
                onSelect={() => {
                  setProjectFilter(ALL_PROJECTS);
                  close();
                }}
              />
              <DropdownOption
                label={t("works.filter.standalone")}
                selected={projectFilter === STANDALONE_PROJECT}
                onSelect={() => {
                  setProjectFilter(STANDALONE_PROJECT);
                  close();
                }}
              />
              {projectOptions.map((option) => (
                <DropdownOption
                  key={option.id}
                  label={option.title}
                  meta={option.count}
                  selected={projectFilter === option.id}
                  onSelect={() => {
                    setProjectFilter(option.id);
                    close();
                  }}
                />
              ))}
              {providerOptions.length > 1 ? (
                <>
                  <div className="menu-divider" />
                  <p className="menu-section-label">{t("works.filter.model")}</p>
                  <DropdownOption
                    label={t("works.allProviders")}
                    selected={providerFilter === "all"}
                    onSelect={() => {
                      setProviderFilter("all");
                      close();
                    }}
                  />
                  {providerOptions.map((provider) => (
                    <DropdownOption
                      key={provider}
                      label={provider}
                      selected={providerFilter === provider}
                      onSelect={() => {
                        setProviderFilter(provider);
                        close();
                      }}
                    />
                  ))}
                </>
              ) : null}
            </>
          )}
        </Dropdown>
      </div>

      {loading ? (
        <MosaicSkeleton />
      ) : gridTasks.length ? (
        <JustifiedGrid
          items={gridTasks}
          getKey={(task) => task.task_id}
          getRatio={(task) => measuredRatios[task.task_id] ?? inferTaskAspectRatio(task)}
          renderItem={(task, width, height, grow) => {
            const inProgress = task.status === "queued" || task.status === "running";
            return (
              <AssetTile
                key={task.task_id}
                task={task}
                width={width}
                height={height}
                grow={grow}
                t={t}
                ringed={selectMode ? checkedIds.has(task.task_id) : task.task_id === selectedTaskId}
                selectMode={selectMode && !inProgress}
                checked={checkedIds.has(task.task_id)}
                onMeasure={(ratio) => recordRatio(task.task_id, ratio)}
                cancelDisabled={deleteMutation.isPending}
                onCancel={() =>
                  deleteMutation.mutate({
                    taskId: task.task_id,
                    assetType: task.asset_type,
                    action: "cancel",
                  })
                }
                onClick={() => {
                  if (inProgress) {
                    return;
                  }
                  if (selectMode) {
                    toggleChecked(task.task_id);
                    return;
                  }
                  setSelectedTaskId(task.task_id);
                  if (task.asset_type === "video") {
                    openVideoLightbox(task.task_id);
                  } else {
                    openImageLightbox(task.task_id);
                  }
                }}
              />
            );
          }}
        />
      ) : (
        <EmptyStateWorks filtered={Boolean(searchQuery || browseFilter !== "all" || projectFilter !== ALL_PROJECTS || providerFilter !== "all")}
          onAction={() => {
            if (!searchQuery && browseFilter === "all" && projectFilter === ALL_PROJECTS && providerFilter === "all") {
              navigate("/create");
              return;
            }
            setSearchQuery("");
            setBrowseFilter("all");
            setProjectFilter(ALL_PROJECTS);
            setProviderFilter("all");
          }} />
      )}

      {hasMorePages && !loading ? (
        <div ref={loadMoreSentinelRef} className="mt-6 flex justify-center">
          <button
            type="button"
            className="btn-outline"
            onClick={() => loadMoreMutation.mutate({ gateway: gatewayRef.current, offset: nextOffset })}
            disabled={loadMoreMutation.isPending}
          >
            {loadMoreMutation.isPending ? t("works.loadingMore") : t("works.loadMore")}
          </button>
        </div>
      ) : null}

      {selectMode ? (
        <div className="select-bar" role="group" aria-label={t("works.select")}>
          {hintFeedback?.error ? <span role="alert">{hint}</span> : null}
          <span className="tabular-nums text-[var(--c-text-secondary)]">
            {t("works.selectedCount", { count: checkedTasks.length })}
          </span>
          <button
            type="button"
            className="btn-ghost text-xs"
            onClick={() =>
              setCheckedIds(
                checkedTasks.length === assetList.length
                  ? new Set()
                  : new Set(assetList.map((task) => task.task_id)),
              )
            }
          >
            {checkedTasks.length === assetList.length ? t("works.selectNone") : t("works.selectAll")}
          </button>
          <button
            type="button"
            className="btn-danger text-xs"
            disabled={!checkedTasks.length || bulkDeleteMutation.isPending}
            onClick={() => {
              if (window.confirm(t("works.deleteSelectedConfirm", { count: checkedTasks.length }))) {
                bulkDeleteMutation.mutate({ targets: checkedTasks, gateway: gatewayRef.current });
              }
            }}
          >
            {bulkDeleteMutation.isPending ? t("works.deleting") : t("works.deleteSelected")}
          </button>
        </div>
      ) : hint ? (
        <div className="select-bar pr-[18px]" role={hintFeedback?.error ? "alert" : "status"}>
          <span className="text-[var(--c-text-secondary)]">{hint}</span>
          {hintFeedback?.error ? <button type="button" className="btn-ghost min-h-11 min-w-11" onClick={clearHint}>{t("common.close")}</button> : null}
        </div>
      ) : null}

      {lightboxItem && currentLightboxTask ? (
        <>
          <MediaOverlayFrame
            onClose={() => setLightboxState(null)}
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
                        setLightboxState(null);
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
                    onGenerateHighResolutionCandidate={submitHighResolutionCandidateForImage}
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
                onClose={() => setLightboxState(null)}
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
                reuseDisabled={reuseMutation.isPending || highResolutionCandidateMutation.isPending}
                gatewayToken={settings.gatewayToken}
                onDelete={sidebarActions?.onDelete ?? (() => undefined)}
                deleteDisabled={sidebarActions?.deleteDisabled}
                cancelAction={sidebarActions?.cancelAction}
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
      ) : null}
    </div>
  );
}

/* ── Justified mosaic ───────────────────────────────── */

function useElementWidth<T extends HTMLElement>() {
  const ref = useRef<T | null>(null);
  const [width, setWidth] = useState(0);

  useEffect(() => {
    const element = ref.current;
    if (!element) {
      return;
    }
    setWidth(element.clientWidth);
    const observer = new ResizeObserver(([entry]) => {
      if (entry) {
        setWidth(Math.floor(entry.contentRect.width));
      }
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  return [ref, width] as const;
}

function targetRowHeight(width: number): number {
  if (width >= 1200) return 230;
  if (width >= 880) return 200;
  if (width >= 600) return 170;
  return 130;
}

function JustifiedGrid<T>({
  items,
  getKey,
  getRatio,
  renderItem,
}: {
  items: T[];
  getKey: (item: T) => string;
  getRatio: (item: T) => number;
  renderItem: (item: T, width: number, height: number, grow: boolean) => ReactNode;
}) {
  const [containerRef, width] = useElementWidth<HTMLDivElement>();

  const rows = useMemo(() => {
    if (!width) {
      return [];
    }
    const target = targetRowHeight(width);
    const result: Array<{ key: string; height: number; full: boolean; cells: Array<{ item: T; width: number }> }> = [];
    let pending: Array<{ item: T; ratio: number }> = [];
    let ratioSum = 0;

    const flush = (full: boolean) => {
      if (!pending.length) {
        return;
      }
      const gaps = GRID_GAP * (pending.length - 1);
      const height = full ? (width - gaps) / ratioSum : Math.min(target, (width - gaps) / ratioSum);
      result.push({
        key: getKey(pending[0].item),
        height,
        full,
        cells: pending.map(({ item, ratio }) => ({ item, width: Math.floor(ratio * height) })),
      });
      pending = [];
      ratioSum = 0;
    };

    for (const item of items) {
      const ratio = Math.min(Math.max(getRatio(item), 0.5), 2.6);
      pending.push({ item, ratio });
      ratioSum += ratio;
      if (ratioSum * target + GRID_GAP * (pending.length - 1) >= width) {
        flush(true);
      }
    }
    flush(false);
    return result;
  }, [getKey, getRatio, items, width]);

  return (
    <div ref={containerRef} className="w-full">
      {rows.map((row) => (
        <div key={row.key} className="asset-row" style={{ height: row.height }}>
          {row.cells.map((cell, index) =>
            renderItem(cell.item, cell.width, row.height, row.full && index === row.cells.length - 1),
          )}
        </div>
      ))}
    </div>
  );
}

function AssetTile({
  task,
  width,
  height,
  grow,
  t,
  ringed,
  selectMode,
  checked,
  onClick,
  onMeasure,
  onCancel,
  cancelDisabled,
}: {
  task: VideoTaskDetail;
  width: number;
  height: number;
  grow: boolean;
  t: TranslateFn;
  ringed: boolean;
  selectMode: boolean;
  checked: boolean;
  onClick: () => void;
  onMeasure: (ratio: number) => void;
  onCancel: () => void;
  cancelDisabled: boolean;
}) {
  const [hasError, setHasError] = useState(false);
  const inProgress = task.status === "queued" || task.status === "running";
  const isVideo = task.asset_type === "video";
  const thumb = extractImageUrls(task)[0] ?? null;
  const poster = isVideo ? extractVideoPoster(task) ?? thumb : thumb;

  let content: ReactNode;
  if (inProgress) {
    content = (
      <div className="asset-tile-state">
        <CircleNotch size={18} className="animate-spin text-[var(--c-accent)]" />
        <span>
          {task.status === "queued"
            ? task.queue_position
              ? t("works.queuedTileWithPosition", { position: task.queue_position })
              : t("works.queuedTile")
            : t("works.runningTile")}
        </span>
        <button
          type="button"
          disabled={cancelDisabled}
          className={`btn-outline mt-1 ${cancelDisabled ? "pointer-events-none opacity-40" : ""}`}
          onClick={(event) => {
            event.stopPropagation();
            onCancel();
          }}
        >
          {t("works.cancelInProgress")}
        </button>
      </div>
    );
  } else if (task.status === "failed") {
    content = (
      <div className="asset-tile-state bg-[var(--c-error-bg)] text-[var(--c-error-text)]">
        <WarningCircle size={18} />
        <span>{t("works.generationFailed")}</span>
      </div>
    );
  } else if (poster && !hasError) {
    content = (
      <img
        src={poster}
        alt={task.prompt?.slice(0, 80) || task.task_id}
        loading="lazy"
        decoding="async"
        draggable={false}
        onLoad={(event) => {
          const image = event.currentTarget;
          if (image.naturalWidth && image.naturalHeight) {
            onMeasure(image.naturalWidth / image.naturalHeight);
          }
        }}
        onError={() => setHasError(true)}
      />
    );
  } else if (isVideo) {
    content = (
      <div className="asset-tile-state">
        <Play size={18} weight="fill" />
        <span>{t("works.kindVideo")}</span>
      </div>
    );
  } else {
    content = (
      <div className="asset-tile-state bg-[var(--c-warning-bg)] text-[var(--c-warning-text)]">
        <WarningCircle size={18} />
        <span>{t("works.resourceExpired")}</span>
      </div>
    );
  }

  const Tile = inProgress ? "div" : "button";
  return (
    <Tile
      type={inProgress ? undefined : "button"}
      role={inProgress ? "group" : undefined}
      className={`asset-tile media-ring ${ringed ? "media-ring-active" : ""} ${inProgress ? "cursor-default" : ""}`}
      style={{ ...(grow ? { flex: "1 1 0", minWidth: 0 } : { width }), minHeight: height, height: "100%" }}
      onClick={inProgress ? undefined : onClick}
      aria-label={task.prompt?.slice(0, 80) || task.task_id}
      aria-pressed={selectMode ? checked : undefined}
    >
      <div className="asset-tile-media">{content}</div>
      {isVideo && !inProgress && task.status !== "failed" ? (
        <span className="asset-tile-badge">
          <Play size={11} weight="fill" />
        </span>
      ) : null}
      {selectMode ? (
        <span className={`asset-tile-check ${checked ? "asset-tile-check-on" : ""}`}>
          {checked ? <Check size={11} weight="bold" /> : null}
        </span>
      ) : null}
    </Tile>
  );
}

function MosaicSkeleton() {
  const rows = [
    [1.7, 1.4, 1.45],
    [1.1, 1.3, 0.8, 1.6],
    [1.4, 1.1, 1.2],
  ];
  return (
    <div className="flex flex-col gap-2" aria-hidden="true">
      {rows.map((row, rowIndex) => (
        <div key={rowIndex} className="flex h-[180px] gap-2">
          {row.map((grow, index) => (
            <div key={index} className="skeleton h-full" style={{ flex: `${grow} 1 0` }} />
          ))}
        </div>
      ))}
    </div>
  );
}

function mergeTaskLists(
  baseTasks: VideoTaskDetail[],
  nextTasks: VideoTaskDetail[],
): VideoTaskDetail[] {
  const byId = new Map<string, VideoTaskDetail>();
  for (const task of [...baseTasks, ...nextTasks]) {
    byId.set(task.task_id, task);
  }
  return Array.from(byId.values()).sort(
    (left, right) => Date.parse(right.created_at) - Date.parse(left.created_at),
  );
}

function inferHasMorePages(tasks: VideoTaskDetail[]): boolean {
  const imageCount = tasks.filter((task) => task.asset_type === "image").length;
  const videoCount = tasks.filter((task) => task.asset_type === "video").length;
  return imageCount >= TASK_PAGE_SIZE || videoCount >= TASK_PAGE_SIZE;
}
