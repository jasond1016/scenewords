import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import { Check, CircleNotch, MagnifyingGlass, Play, WarningCircle } from "@phosphor-icons/react";
import { fetchTaskPage } from "../api";
import { HeaderActions } from "../components/AppTopBar";
import { Dropdown, DropdownOption } from "../components/Dropdown";
import { EmptyStateWorks } from "../components/Skeletons";
import { WorkDetailOverlay } from "../components/WorkDetailOverlay";
import { useI18n, type TranslateFn } from "../i18n";
import { extractVideoPoster, hasStoredImageDimensions, inferTaskAspectRatio } from "../lightbox";
import { type TaskActionPayload, runTaskAction } from "../overlayTaskActions";
import { useAppSettingsStore } from "../state";
import { useFeedbackTimeout } from "../useActionFeedback";
import { useEscapeToClose } from "../useMediaOverlay";
import type { VideoTaskDetail } from "../types";
import { extractImageThumbnailUrl, extractImageUrls, toAssetThumbnailUrl } from "../utils";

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

export function WorksPage({ tasks, loading }: Props) {
  const { t } = useI18n();
  const settings = useAppSettingsStore();
  const queryClient = useQueryClient();
  const location = useLocation();
  const navigate = useNavigate();
  const handledTaskDeepLinkRef = useRef("");
  const loadMoreSentinelRef = useRef<HTMLDivElement | null>(null);
  const gatewayRef = useRef({ token: settings.gatewayToken, revision: 0 });
  if (gatewayRef.current.token !== settings.gatewayToken) {
    gatewayRef.current = { token: settings.gatewayToken, revision: gatewayRef.current.revision + 1 };
  }
  const [gatewayRevision, setGatewayRevision] = useState(0);
  const deletedRef = useRef({ gateway: gatewayRef.current, ids: new Set<string>() });
  if (deletedRef.current.gateway !== gatewayRef.current) deletedRef.current = { gateway: gatewayRef.current, ids: new Set() };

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
  const [openTaskId, setOpenTaskId] = useState<string | null>(null);
  const [extraTasks, setExtraTasks] = useState<VideoTaskDetail[]>([]);
  const [extraScope, setExtraScope] = useState(gatewayRef.current);
  const [nextOffset, setNextOffset] = useState(TASK_PAGE_SIZE);
  const [hasMorePages, setHasMorePages] = useState(() => inferHasMorePages(tasks));

  const hint = hintFeedback?.message ?? "";
  const setHint = useCallback((message: string, error = false) => setHintFeedback({ message, error }), []);
  const clearHint = useCallback(() => setHintFeedback(null), []);
  useFeedbackTimeout(clearHint, hintFeedback, !!hintFeedback && !hintFeedback.error);

  const allTasks = useMemo(
    () => mergeTaskLists(extraScope === gatewayRef.current ? extraTasks : [], tasks).filter((task) => !deletedRef.current.ids.has(task.task_id)),
    [extraScope, extraTasks, tasks, settings.gatewayToken, gatewayRevision],
  );

  useEffect(() => {
    setExtraTasks([]);
    setExtraScope(gatewayRef.current);
    setNextOffset(TASK_PAGE_SIZE);
    setHasMorePages(inferHasMorePages(tasks));
    setOpenTaskId(null);
    setCheckedIds(new Set());
    setSelectMode(false);
    clearHint();
    handledTaskDeepLinkRef.current = "";
  }, [settings.gatewayToken, gatewayRevision]);

  useEffect(() => {
    if (nextOffset === TASK_PAGE_SIZE) setHasMorePages(inferHasMorePages(tasks));
  }, [nextOffset, tasks]);

  const completedTasks = useMemo(
    () => allTasks.filter((task) => task.status !== "queued" && task.status !== "running").sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at)),
    [allTasks],
  );
  const providerOptions = useMemo(
    () => Array.from(new Set(completedTasks.map((t) => t.provider).filter(Boolean))).sort((a, b) => a.localeCompare(b)),
    [completedTasks],
  );
  const projectOptions = useMemo(() => {
    const byId = new Map<string, { id: string; title: string; count: number }>();
    for (const task of allTasks) {
      if (!task.scene_id) continue;
      const cur = byId.get(task.scene_id);
      if (cur) cur.count += 1;
      else byId.set(task.scene_id, { id: task.scene_id, title: task.scene_title || task.scene_id.slice(0, 8), count: 1 });
    }
    return Array.from(byId.values()).sort((a, b) => a.title.localeCompare(b.title));
  }, [allTasks]);

  const kindCounts = useMemo(() => ({
    all: completedTasks.length,
    image: completedTasks.filter((task) => task.asset_type === "image").length,
    video: completedTasks.filter((task) => task.asset_type === "video").length,
  }), [completedTasks]);

  const normalizedSearchQuery = searchQuery.trim().toLowerCase();
  const filteredTasks = useMemo(() => {
    const dir = sortOrder === "recent" ? -1 : 1;
    return allTasks
      .filter((task) => {
        if (browseFilter !== "all" && task.asset_type !== browseFilter) return false;
        if (projectFilter === STANDALONE_PROJECT && task.scene_id) return false;
        if (projectFilter !== ALL_PROJECTS && projectFilter !== STANDALONE_PROJECT && task.scene_id !== projectFilter) return false;
        if (providerFilter !== "all" && task.provider !== providerFilter) return false;
        if (!normalizedSearchQuery) return true;
        return [task.task_id, task.provider, task.model, task.scene_title ?? "", task.prompt ?? ""].join(" ").toLowerCase().includes(normalizedSearchQuery);
      })
      .sort((a, b) => dir * (Date.parse(a.created_at) - Date.parse(b.created_at)));
  }, [allTasks, browseFilter, normalizedSearchQuery, projectFilter, providerFilter, sortOrder]);

  const assetList = useMemo(() => filteredTasks.filter((t) => t.status !== "queued" && t.status !== "running"), [filteredTasks]);
  const gridTasks = useMemo(
    () => [...filteredTasks.filter((t) => t.status === "queued" || t.status === "running"), ...assetList],
    [assetList, filteredTasks],
  );

  useEffect(() => {
    if (!assetList.length) { setSelectedTaskId(null); return; }
    if (!selectedTaskId || !assetList.some((task) => task.task_id === selectedTaskId)) setSelectedTaskId(assetList[0].task_id);
  }, [assetList, selectedTaskId]);

  useEffect(() => {
    setCheckedIds((current) => {
      if (!current.size) return current;
      const visible = new Set(assetList.map((t) => t.task_id));
      const next = new Set(Array.from(current).filter((id) => visible.has(id)));
      return next.size === current.size ? current : next;
    });
  }, [assetList]);

  useEscapeToClose(selectMode && !openTaskId, () => exitSelectMode());

  useEffect(() => {
    const taskId = new URLSearchParams(location.search).get("taskId")?.trim() ?? "";
    if (!taskId) { handledTaskDeepLinkRef.current = ""; return; }
    if (handledTaskDeepLinkRef.current === taskId) return;
    if (!completedTasks.some((t) => t.task_id === taskId)) return;
    handledTaskDeepLinkRef.current = taskId;
    setBrowseFilter("all");
    setProjectFilter(ALL_PROJECTS);
    setProviderFilter("all");
    setSearchQuery("");
    setSelectedTaskId(taskId);
    clearHint();
    setOpenTaskId(taskId);
  }, [completedTasks, location.search, settings.gatewayToken, gatewayRevision, clearHint]);

  const handleTaskActionSuccess = useCallback((payload: TaskActionPayload) => {
    setSelectedTaskId((current) => (current === payload.taskId ? null : current));
    setExtraTasks((current) => current.filter((task) => task.task_id !== payload.taskId));
  }, []);

  const cancelTileMutation = useMutation<unknown, Error, TaskActionPayload>({
    mutationFn: (payload) => runTaskAction(payload, settings.gatewayToken),
    onSuccess: async (_data, payload) => {
      handleTaskActionSuccess(payload);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["tasks", settings.gatewayToken] }),
        queryClient.invalidateQueries({ queryKey: ["task-cost-summary", settings.gatewayToken] }),
      ]);
    },
  });

  const bulkDeleteMutation = useMutation({
    mutationFn: async ({ targets, gateway }: { targets: VideoTaskDetail[]; gateway: typeof gatewayRef.current }) => {
      const deleted: string[] = [];
      for (const task of targets) {
        try {
          await runTaskAction({ taskId: task.task_id, assetType: task.asset_type, action: "delete" }, gateway.token);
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
        if (deletedRef.current.gateway !== gatewayRef.current) deletedRef.current = { gateway: gatewayRef.current, ids: new Set() };
        for (const id of removed) deletedRef.current.ids.add(id);
        setExtraTasks((current) => current.filter((task) => !removed.has(task.task_id)));
      }
      if (gateway !== gatewayRef.current) return;
      setCheckedIds((current) => new Set([...current].filter((id) => !removed.has(id))));
      if (error) setHint(`${t("works.deletedCount", { count: deleted.length })} ${t("works.deleteFailed", { message: error })}`, true);
      else { setHint(t("works.deletedCount", { count: deleted.length })); exitSelectMode(); }
    },
    onSettled: async (_data, _error, { gateway }) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["tasks", gateway.token] }),
        queryClient.invalidateQueries({ queryKey: ["task-cost-summary", gateway.token] }),
      ]);
    },
  });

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
      if (gateway === gatewayRef.current) setHint(t("works.loadMoreFailed", { message: error.message }), true);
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
    return () => { unsubscribe(); gatewayRef.current = { ...gatewayRef.current }; };
  }, []);

  useEffect(() => {
    const sentinel = loadMoreSentinelRef.current;
    if (!sentinel || !hasMorePages || loadMoreMutation.isPending) return;
    const gateway = gatewayRef.current;
    const observer = new IntersectionObserver(
      ([entry]) => {
        if (entry?.isIntersecting && !loadMoreMutation.isPending && gateway === gatewayRef.current) {
          loadMoreMutation.mutate({ gateway, offset: nextOffset });
        }
      },
      { rootMargin: "1200px 0px", threshold: 0.01 },
    );
    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [hasMorePages, loadMoreMutation, nextOffset]);

  function exitSelectMode() { setSelectMode(false); setCheckedIds(new Set()); }

  const toggleChecked = (taskId: string) => {
    setCheckedIds((current) => {
      const next = new Set(current);
      if (next.has(taskId)) next.delete(taskId); else next.add(taskId);
      return next;
    });
  };

  const pendingRatiosRef = useRef<Record<string, number>>({});
  const ratioRafRef = useRef<number | null>(null);
  useEffect(() => () => {
    if (ratioRafRef.current != null) cancelAnimationFrame(ratioRafRef.current);
  }, []);
  const recordRatio = useCallback((taskId: string, ratio: number) => {
    if (!Number.isFinite(ratio) || ratio <= 0) return;
    pendingRatiosRef.current[taskId] = ratio;
    if (ratioRafRef.current != null) return;
    ratioRafRef.current = requestAnimationFrame(() => {
      ratioRafRef.current = null;
      const batch = pendingRatiosRef.current;
      pendingRatiosRef.current = {};
      setMeasuredRatios((current) => {
        let next: Record<string, number> | null = null;
        for (const [id, r] of Object.entries(batch)) {
          if (current[id] == null || Math.abs(current[id] - r) >= 0.01) {
            if (!next) next = { ...current };
            next[id] = r;
          }
        }
        return next ?? current;
      });
    });
  }, []);
  const getGridItemKey = useCallback((task: VideoTaskDetail) => task.task_id, []);
  const getGridItemRatio = useCallback((task: VideoTaskDetail) => measuredRatios[task.task_id] ?? inferTaskAspectRatio(task), [measuredRatios]);

  const kindLabels: Record<BrowseFilter, string> = { all: t("works.filter.all"), image: t("works.kindImage"), video: t("works.kindVideo") };
  const projectTriggerLabel = projectFilter === ALL_PROJECTS
    ? (providerFilter !== "all" ? providerFilter : t("works.filter.project"))
    : projectFilter === STANDALONE_PROJECT ? t("works.filter.standalone") : projectOptions.find((o) => o.id === projectFilter)?.title ?? t("works.filter.project");
  const checkedTasks = assetList.filter((task) => checkedIds.has(task.task_id));
  const isFiltered = Boolean(searchQuery || browseFilter !== "all" || projectFilter !== ALL_PROJECTS || providerFilter !== "all");

  return (
    <div className="flex w-full flex-col">
      <HeaderActions mobileMenu>
        <button type="button" className={`btn-outline ${selectMode ? "btn-outline-active" : ""}`}
          onClick={() => (selectMode ? exitSelectMode() : setSelectMode(true))} disabled={!selectMode && !assetList.length}>
          {selectMode ? t("works.selectDone") : t("works.select")}
        </button>
      </HeaderActions>

      <header className="page-header"><h1 className="page-title">{t("works.title")}</h1></header>

      <div className="asset-toolbar">
        <label className="search-field">
          <MagnifyingGlass size={13} weight="regular" className="shrink-0" />
          <input value={searchQuery} onChange={(e) => setSearchQuery(e.target.value)} placeholder={t("works.searchPlaceholder")} aria-label={t("works.searchPlaceholder")} />
        </label>
        <Dropdown label={kindLabels[browseFilter]} highlighted={browseFilter !== "all"}>
          {(close) => (
            <>
              <p className="menu-section-label">{t("works.filter.kind")}</p>
              {(["all", "image", "video"] as BrowseFilter[]).map((value) => (
                <DropdownOption key={value} label={kindLabels[value]} meta={kindCounts[value]} selected={browseFilter === value}
                  onSelect={() => { setBrowseFilter(value); close(); }} />
              ))}
            </>
          )}
        </Dropdown>
        <Dropdown label={sortOrder === "recent" ? t("works.filter.recent") : t("works.filter.oldest")}>
          {(close) => (
            <>
              <p className="menu-section-label">{t("works.filter.sort")}</p>
              {(["recent", "oldest"] as SortOrder[]).map((value) => (
                <DropdownOption key={value} label={value === "recent" ? t("works.filter.recent") : t("works.filter.oldest")}
                  selected={sortOrder === value} onSelect={() => { setSortOrder(value); close(); }} />
              ))}
            </>
          )}
        </Dropdown>
        <Dropdown label={projectTriggerLabel} highlighted={projectFilter !== ALL_PROJECTS || providerFilter !== "all"}>
          {(close) => (
            <>
              <p className="menu-section-label">{t("works.filter.project")}</p>
              <DropdownOption label={t("works.filter.allProjects")} selected={projectFilter === ALL_PROJECTS} onSelect={() => { setProjectFilter(ALL_PROJECTS); close(); }} />
              <DropdownOption label={t("works.filter.standalone")} selected={projectFilter === STANDALONE_PROJECT} onSelect={() => { setProjectFilter(STANDALONE_PROJECT); close(); }} />
              {projectOptions.map((opt) => (
                <DropdownOption key={opt.id} label={opt.title} meta={opt.count} selected={projectFilter === opt.id} onSelect={() => { setProjectFilter(opt.id); close(); }} />
              ))}
              {providerOptions.length > 1 ? (
                <>
                  <div className="menu-divider" />
                  <p className="menu-section-label">{t("works.filter.model")}</p>
                  <DropdownOption label={t("works.allProviders")} selected={providerFilter === "all"} onSelect={() => { setProviderFilter("all"); close(); }} />
                  {providerOptions.map((provider) => (
                    <DropdownOption key={provider} label={provider} selected={providerFilter === provider} onSelect={() => { setProviderFilter(provider); close(); }} />
                  ))}
                </>
              ) : null}
            </>
          )}
        </Dropdown>
      </div>

      {loading ? <MosaicSkeleton /> : gridTasks.length ? (
        <JustifiedGrid items={gridTasks} getKey={getGridItemKey} getRatio={getGridItemRatio}
          renderItem={(task, width, height, grow) => {
            const inProgress = task.status === "queued" || task.status === "running";
            return (
              <AssetTile key={task.task_id} task={task} width={width} height={height} grow={grow} t={t}
                ringed={selectMode ? checkedIds.has(task.task_id) : task.task_id === selectedTaskId}
                selectMode={selectMode && !inProgress} checked={checkedIds.has(task.task_id)}
                onMeasure={hasStoredImageDimensions(task) ? undefined : (ratio) => recordRatio(task.task_id, ratio)} cancelDisabled={cancelTileMutation.isPending}
                onCancel={() => cancelTileMutation.mutate({ taskId: task.task_id, assetType: task.asset_type, action: "cancel" })}
                onClick={() => {
                  if (inProgress) return;
                  if (selectMode) { toggleChecked(task.task_id); return; }
                  setSelectedTaskId(task.task_id);
                  clearHint();
                  setOpenTaskId(task.task_id);
                }} />
            );
          }} />
      ) : (
        <EmptyStateWorks filtered={isFiltered} onAction={() => {
          if (!isFiltered) { navigate("/create"); return; }
          setSearchQuery(""); setBrowseFilter("all"); setProjectFilter(ALL_PROJECTS); setProviderFilter("all");
        }} />
      )}

      {hasMorePages && !loading ? (
        <div ref={loadMoreSentinelRef} className="mt-6 flex justify-center">
          <button type="button" className="btn-outline" onClick={() => loadMoreMutation.mutate({ gateway: gatewayRef.current, offset: nextOffset })} disabled={loadMoreMutation.isPending}>
            {loadMoreMutation.isPending ? t("works.loadingMore") : t("works.loadMore")}
          </button>
        </div>
      ) : null}

      {selectMode ? (
        <div className="select-bar" role="group" aria-label={t("works.select")}>
          {hintFeedback?.error ? <span role="alert">{hint}</span> : null}
          <span className="tabular-nums text-[var(--c-text-secondary)]">{t("works.selectedCount", { count: checkedTasks.length })}</span>
          <button type="button" className="btn-ghost text-xs"
            onClick={() => setCheckedIds(checkedTasks.length === assetList.length ? new Set() : new Set(assetList.map((t) => t.task_id)))}>
            {checkedTasks.length === assetList.length ? t("works.selectNone") : t("works.selectAll")}
          </button>
          <button type="button" className="btn-danger text-xs" disabled={!checkedTasks.length || bulkDeleteMutation.isPending}
            onClick={() => {
              if (window.confirm(t("works.deleteSelectedConfirm", { count: checkedTasks.length }))) {
                bulkDeleteMutation.mutate({ targets: checkedTasks, gateway: gatewayRef.current });
              }
            }}>
            {bulkDeleteMutation.isPending ? t("works.deleting") : t("works.deleteSelected")}
          </button>
        </div>
      ) : hint ? (
        <div className="select-bar pr-[18px]" role={hintFeedback?.error ? "alert" : "status"}>
          <span className="text-[var(--c-text-secondary)]">{hint}</span>
          {hintFeedback?.error ? <button type="button" className="btn-ghost min-h-11 min-w-11" onClick={clearHint}>{t("common.close")}</button> : null}
        </div>
      ) : null}

      {openTaskId ? (
        <WorkDetailOverlay key={openTaskId} tasks={assetList} initialTaskId={openTaskId} onClose={() => setOpenTaskId(null)}
          onTaskActionSuccess={handleTaskActionSuccess} invalidateCostSummary />
      ) : null}
    </div>
  );
}

function useElementWidth<T extends HTMLElement>() {
  const ref = useRef<T | null>(null);
  const [width, setWidth] = useState(0);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    setWidth(el.clientWidth);
    const observer = new ResizeObserver(([entry]) => { if (entry) setWidth(Math.floor(entry.contentRect.width)); });
    observer.observe(el);
    return () => observer.disconnect();
  }, []);
  return [ref, width] as const;
}

function JustifiedGrid<T>({ items, getKey, getRatio, renderItem }: {
  items: T[];
  getKey: (item: T) => string;
  getRatio: (item: T) => number;
  renderItem: (item: T, width: number, height: number, grow: boolean) => ReactNode;
}) {
  const [containerRef, width] = useElementWidth<HTMLDivElement>();
  const rows = useMemo(() => {
    if (!width) return [];
    const target = width >= 1200 ? 230 : width >= 880 ? 200 : width >= 600 ? 170 : 130;
    const result: Array<{ key: string; height: number; full: boolean; cells: Array<{ item: T; width: number }> }> = [];
    let pending: Array<{ item: T; ratio: number }> = [];
    let ratioSum = 0;
    const flush = (full: boolean) => {
      if (!pending.length) return;
      const gaps = GRID_GAP * (pending.length - 1);
      const height = full ? (width - gaps) / ratioSum : Math.min(target, (width - gaps) / ratioSum);
      result.push({ key: getKey(pending[0].item), height, full, cells: pending.map(({ item, ratio }) => ({ item, width: Math.floor(ratio * height) })) });
      pending = [];
      ratioSum = 0;
    };
    for (const item of items) {
      const ratio = Math.min(Math.max(getRatio(item), 0.5), 2.6);
      pending.push({ item, ratio });
      ratioSum += ratio;
      if (ratioSum * target + GRID_GAP * (pending.length - 1) >= width) flush(true);
    }
    flush(false);
    return result;
  }, [getKey, getRatio, items, width]);

  return (
    <div ref={containerRef} className="w-full">
      {rows.map((row) => (
        <div key={row.key} className="asset-row" style={{ height: row.height }}>
          {row.cells.map((cell, index) => renderItem(cell.item, cell.width, row.height, row.full && index === row.cells.length - 1))}
        </div>
      ))}
    </div>
  );
}

function AssetTile({ task, width, height, grow, t, ringed, selectMode, checked, onClick, onMeasure, onCancel, cancelDisabled }: {
  task: VideoTaskDetail; width: number; height: number; grow: boolean; t: TranslateFn; ringed: boolean;
  selectMode: boolean; checked: boolean; onClick: () => void; onMeasure?: (ratio: number) => void; onCancel: () => void; cancelDisabled: boolean;
}) {
  const [hasError, setHasError] = useState(false);
  const inProgress = task.status === "queued" || task.status === "running";
  const isVideo = task.asset_type === "video";
  const rawPoster = isVideo ? (extractVideoPoster(task) ?? extractImageUrls(task)[0] ?? null) : null;
  const poster = isVideo ? (rawPoster ? toAssetThumbnailUrl(rawPoster, 512) : null) : extractImageThumbnailUrl(task, 0, 512);

  let content: ReactNode;
  if (inProgress) {
    content = (
      <div className="asset-tile-state">
        <CircleNotch size={18} className="animate-spin text-[var(--c-accent)]" />
        <span>{task.status === "queued" ? (task.queue_position ? t("works.queuedTileWithPosition", { position: task.queue_position }) : t("works.queuedTile")) : t("works.runningTile")}</span>
        <button type="button" disabled={cancelDisabled} className={`btn-outline mt-1 ${cancelDisabled ? "pointer-events-none opacity-40" : ""}`}
          onClick={(e) => { e.stopPropagation(); onCancel(); }}>{t("works.cancelInProgress")}</button>
      </div>
    );
  } else if (task.status === "failed") {
    content = <div className="asset-tile-state bg-[var(--c-error-bg)] text-[var(--c-error-text)]"><WarningCircle size={18} /><span>{t("works.generationFailed")}</span></div>;
  } else if (poster && !hasError) {
    content = <img src={poster} alt={task.prompt?.slice(0, 80) || task.task_id} loading="lazy" decoding="async" draggable={false}
      onLoad={onMeasure ? (e) => { const img = e.currentTarget; if (img.naturalWidth && img.naturalHeight) onMeasure(img.naturalWidth / img.naturalHeight); } : undefined}
      onError={() => setHasError(true)} />;
  } else if (isVideo) {
    content = <div className="asset-tile-state"><Play size={18} weight="fill" /><span>{t("works.kindVideo")}</span></div>;
  } else {
    content = <div className="asset-tile-state bg-[var(--c-warning-bg)] text-[var(--c-warning-text)]"><WarningCircle size={18} /><span>{t("works.resourceExpired")}</span></div>;
  }

  const Tile = inProgress ? "div" : "button";
  return (
    <Tile type={inProgress ? undefined : "button"} role={inProgress ? "group" : undefined}
      className={`asset-tile media-ring ${ringed ? "media-ring-active" : ""} ${inProgress ? "cursor-default" : ""}`}
      style={{ ...(grow ? { flex: "1 1 0", minWidth: 0 } : { width }), minHeight: height, height: "100%" }}
      onClick={inProgress ? undefined : onClick} aria-label={task.prompt?.slice(0, 80) || task.task_id} aria-pressed={selectMode ? checked : undefined}>
      <div className="asset-tile-media">{content}</div>
      {isVideo && !inProgress && task.status !== "failed" ? <span className="asset-tile-badge"><Play size={11} weight="fill" /></span> : null}
      {selectMode ? <span className={`asset-tile-check ${checked ? "asset-tile-check-on" : ""}`}>{checked ? <Check size={11} weight="bold" /> : null}</span> : null}
    </Tile>
  );
}

function MosaicSkeleton() {
  const rows = [[1.7, 1.4, 1.45], [1.1, 1.3, 0.8, 1.6], [1.4, 1.1, 1.2]];
  return (
    <div className="flex flex-col gap-2" aria-hidden="true">
      {rows.map((row, i) => (
        <div key={i} className="flex h-[180px] gap-2">
          {row.map((grow, j) => <div key={j} className="skeleton h-full" style={{ flex: `${grow} 1 0` }} />)}
        </div>
      ))}
    </div>
  );
}

function mergeTaskLists(baseTasks: VideoTaskDetail[], nextTasks: VideoTaskDetail[]): VideoTaskDetail[] {
  const byId = new Map<string, VideoTaskDetail>();
  for (const task of [...baseTasks, ...nextTasks]) byId.set(task.task_id, task);
  return Array.from(byId.values()).sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at));
}

function inferHasMorePages(tasks: VideoTaskDetail[]): boolean {
  return tasks.filter((t) => t.asset_type === "image").length >= TASK_PAGE_SIZE || tasks.filter((t) => t.asset_type === "video").length >= TASK_PAGE_SIZE;
}
