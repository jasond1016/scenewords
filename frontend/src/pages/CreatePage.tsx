import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type ChangeEvent, type DragEvent } from "react";
import { createPortal } from "react-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import { ArrowRight, Check, CircleNotch, CloudArrowUp, Faders, ImageSquare, Images, ClockCounterClockwise, Plus, UploadSimple, VideoCamera, X, CaretDown, Shapes, UsersThree } from "@phosphor-icons/react";
import { createScene, createVideoTask, fetchScene, fetchScenes, fetchSubjects, uploadFile } from "../api";
import { localizeDynamicField, useI18n } from "../i18n";
import { useFeedbackTimeout, useMutationFeedback } from "../useActionFeedback";
import { useAppSettingsStore, type AppSettingsState, type ProviderGenerationDefaults } from "../state";
import type { ProviderCatalogResponse, ProviderInfo, ProviderModelInfo, ProviderModelOperationInfo, ProviderOperationField, SubjectAsset, VideoGenerationRequest, VideoTaskDetail } from "../types";
import { durationOptionsFromField, cleanComposerStorage, errorMessage, extractImageOutputs, extractImageUrls, extractVideoUrl, fieldKey, fieldStorageKey, findField, isFieldEmpty, parseFieldValue, valueToStoredString } from "../utils";
import { CreateTopBar } from "../components/AppTopBar";
import { AttachmentChip, UploadedImage } from "../components/UploadedImage";
import { WorkDetailOverlay } from "../components/WorkDetailOverlay";
import { SessionResultActions, type SessionImageAction } from "../components/SessionResultActions";
import { SessionImage } from "../components/SessionImage";
import { buildLightboxItems, gcd, parseDimensionPair } from "../lightbox";
import { buildVersionEditPrompt, getImageResizeOptions, runRetryTask, runTaskAction, submitHighResolutionCandidate, type HighResolutionCandidatePayload, type TaskActionPayload } from "../overlayTaskActions";
import { buildMediaSidebarActions, describeTaskPrompt, providerSupportsSeedRetry } from "../overlayTaskPresentation";
import { prepareMediaFile, startMediaDownload } from "../mediaExport";
import { isComposerField, sanitizeComposerOptions, sanitizeComposerValues } from "../composerOptions";
import { useComposerDraft } from "../composerDrafts";

interface Props {
  catalog?: ProviderCatalogResponse;
  loading: boolean;
  catalogError?: string;
  onRetryCatalog: () => void;
}

const RECENT_PROMPTS_KEY = "scenewords_recent_prompts_v1";
const COMPOSER_PROMPT_MIN_ROWS = 1;
const COMPOSER_PROMPT_MAX_ROWS = 8;
const ACTIVE_SESSION_POLL_INTERVAL_MS = 4_000;
const IDLE_SESSION_POLL_INTERVAL_MS = 20_000;
const TIER_ORDER = new Map(["1K", "2K", "720P", "1080P", "4K"].map((tier, idx) => [tier, idx]));

export function CreatePage(props: Props) {
  const { catalog, loading, catalogError, onRetryCatalog } = props;
  const { locale, t } = useI18n();
  const navigate = useNavigate();
  const location = useLocation();
  const queryClient = useQueryClient();
  const settings = useAppSettingsStore();
  const providers = catalog?.routing_providers ?? [];

  const [providerId, setProviderId] = useState("");
  const [operationId, setOperationId] = useState("");
  const [currentGenerationKind, setCurrentGenerationKind] = useState<"image" | "video">("image");
  // The URL owns identity before any request or draft hydration can finish.
  const sceneId = new URLSearchParams(location.search).get("sceneId")?.trim()
    || (location.state as { returnSessionId?: string } | null)?.returnSessionId || "";
  const setSceneId = (id: string) => navigate(id ? `/create?sceneId=${encodeURIComponent(id)}` : "/create", { replace: true, state: null });
  const sessionScope = JSON.stringify([settings.gatewayToken, sceneId]);
  const [resolvedSessionScope, setResolvedSessionScope] = useState("");
  const composerDraft = useComposerDraft(settings.gatewayToken, sceneId, currentGenerationKind, settings.restoreLastSession);
  const modelName = composerDraft.draft.routingModel;
  const setModelName = composerDraft.setField("routingModel");
  const { values, files, reusedFileIds, imageSourceFiles, imageSourceReusedFileIds,
    selectedSubjectIds, generationId, parentVersionId, versionEditBasePrompt, modificationInstruction } = composerDraft.draft;
  const setValues = composerDraft.setField("values");
  const setFiles = composerDraft.setField("files");
  const setReusedFileIds = composerDraft.setField("reusedFileIds");
  const setImageSourceFiles = composerDraft.setField("imageSourceFiles");
  const setImageSourceReusedFileIds = composerDraft.setField("imageSourceReusedFileIds");
  const setSelectedSubjectIds = composerDraft.setField("selectedSubjectIds");
  const setGenerationId = composerDraft.setField("generationId");
  const setParentVersionId = composerDraft.setField("parentVersionId");
  const setVersionEditBasePrompt = composerDraft.setField("versionEditBasePrompt");
  const setModificationInstruction = composerDraft.setField("modificationInstruction");
  const [hintFeedback, setHintFeedback] = useState<{ message: string; kind: "info" | "pending" | "error" } | null>(null);
  const hint = hintFeedback?.message ?? "";
  const setHint = useCallback((message: string, kind: "info" | "pending" | "error" = "error") => setHintFeedback(message ? { message, kind } : null), []);
  const clearHint = useCallback(() => setHintFeedback(null), []);
  useFeedbackTimeout(clearHint, hintFeedback, hintFeedback?.kind === "info");
  const maxUploadBytes = catalog?.max_upload_bytes ?? 10 * 1024 * 1024;
  const uploadHelp = t("create.uploadHelp", { size: Number((maxUploadBytes / 1024 / 1024).toFixed(2)) });
  useEffect(cleanComposerStorage, []);
  const [expandedFailureTaskId, setExpandedFailureTaskId] = useState<string | null>(null);
  const skipNextPendingClearHydrationRef = useRef(false);
  const openSessionRequestRef = useRef(0);
  const mountedRef = useRef(false);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      openSessionRequestRef.current += 1;
      // StrictMode remounts effects synchronously. Only a real departure should
      // invalidate a late explicit-reuse import targeted at this composer.
      queueMicrotask(() => {
        if (!mountedRef.current) {
          const store = useAppSettingsStore.getState();
          store.setPendingReuseLoading(false);
          store.setPendingReuseDraft(null);
        }
      });
    };
  }, [settings.gatewayToken]);
  const formRef = useRef<HTMLFormElement | null>(null);
  const addButtonRef = useRef<HTMLButtonElement | null>(null);
  const settingsButtonRef = useRef<HTMLButtonElement | null>(null);
  const addPopoverRef = useRef<HTMLDivElement | null>(null);
  const settingsPopoverRef = useRef<HTMLDivElement | null>(null);
  const [openPopover, setOpenPopover] = useState<"add" | "settings" | null>(null);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const advancedDialogRef = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    if (!showAdvanced) return;
    advancedDialogRef.current?.showModal();
    return () => settingsButtonRef.current?.focus();
  }, [showAdvanced]);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [sessionImagePreview, setSessionImagePreview] = useState<{
    taskId: string;
    itemKey?: string;
    tasks: VideoTaskDetail[];
    initialAction?: "edit" | "resize";
    initialDetailsOpen?: boolean;
  } | null>(null);
  const closeSessionImagePreview = useCallback(() => setSessionImagePreview(null), []);
  const transcriptRef = useRef<HTMLElement | null>(null);
  const shouldStickTranscriptToBottomRef = useRef(true);
  const inlineFileInputRef = useRef<HTMLInputElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  useEffect(() => {
    if (!settings.pendingReuseError) {
      return;
    }
    setHint(t("create.hintReuseFailed", { message: settings.pendingReuseError }));
    settings.setPendingReuseError(null);
  }, [settings.pendingReuseError, settings.setPendingReuseError, t]);
  useEffect(() => {
    if (!historyOpen) {
      return;
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setHistoryOpen(false);
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [historyOpen]);
  const subjectsQuery = useQuery({
    queryKey: ["subjects", settings.gatewayToken],
    queryFn: () => fetchSubjects(settings.gatewayToken),
  });
  const scenesQuery = useQuery({
    queryKey: ["scenes", settings.gatewayToken],
    queryFn: ({ signal }) => fetchScenes(settings.gatewayToken, signal),
    staleTime: 5_000,
    retry: false,
  });
  const sceneQueryKey = (id: string) => ["scene", settings.gatewayToken, id] as const;
  const activeSessionQuery = useQuery({
    queryKey: sceneQueryKey(sceneId),
    queryFn: ({ signal }) => fetchScene(sceneId, settings.gatewayToken, signal),
    enabled: Boolean(sceneId),
    staleTime: 5_000,
    retry: false,
    refetchInterval: (query) => {
      const hasInProgressGeneration = query.state.data?.generations.some((generation) =>
        generation.versions.some(
          (version) => version.status === "queued" || version.status === "running",
        ),
      );
      return hasInProgressGeneration
        ? ACTIVE_SESSION_POLL_INTERVAL_MS
        : IDLE_SESSION_POLL_INTERVAL_MS;
    },
  });
  useLayoutEffect(() => {
    openSessionRequestRef.current += 1;
    setHistoryOpen(false);
    setSessionImagePreview(null);
    setOpenPopover(null);
    setShowAdvanced(false);
    clearHint();
    transcriptRef.current?.focus({ preventScroll: true });
  }, [location.key, settings.gatewayToken]);
  useLayoutEffect(() => {
    if (!sceneId) {
      setResolvedSessionScope("");
      return;
    }
    if (!activeSessionQuery.data || resolvedSessionScope === sessionScope) return;
    const latest = activeSessionQuery.data.generations.flatMap((generation) => generation.versions)
      .sort((left, right) => Date.parse(right.created_at) - Date.parse(left.created_at) || right.task_id.localeCompare(left.task_id))[0];
    setCurrentGenerationKind(latest?.asset_type ?? "image");
    setResolvedSessionScope(sessionScope);
  }, [sceneId, sessionScope, resolvedSessionScope, activeSessionQuery.data]);
  const sessionContextReady = !sceneId || Boolean(activeSessionQuery.data && resolvedSessionScope === sessionScope);
  const sessionUnavailable = Boolean(sceneId) && (activeSessionQuery.isError || activeSessionQuery.fetchStatus === "paused");
  const invalidateSessionQueries = (targetSceneId?: string | null) => Promise.all([
    queryClient.invalidateQueries({ queryKey: ["tasks", settings.gatewayToken] }),
    queryClient.invalidateQueries({ queryKey: ["scenes", settings.gatewayToken] }),
    ...(targetSceneId !== undefined ? [queryClient.invalidateQueries({ queryKey: sceneQueryKey(targetSceneId || "") })] : []),
  ]);
  const retryMutation = useMutation({
    mutationFn: (task: VideoTaskDetail) => runRetryTask({ task, mode: "same_seed" }, settings.gatewayToken),
    onSuccess: (response) => invalidateSessionQueries(response.scene_id ?? ""),
  });
  const sessionActionMutation = useMutation({
    mutationFn: (payload: TaskActionPayload) => runTaskAction(payload, settings.gatewayToken),
    onSuccess: () => invalidateSessionQueries(sceneId),
  });
  const sessionDownloadRequest = useRef<AbortController | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    sessionDownloadRequest.current = controller;
    return () => controller.abort();
  }, [sceneId]);
  const sessionDownloadMutation = useMutation({
    mutationFn: async ({ task, url }: { task: VideoTaskDetail; url: string }) => {
      const signal = sessionDownloadRequest.current!.signal;
      const file = await prepareMediaFile(url, task, signal);
      if (!signal.aborted) startMediaDownload(file);
    },
  });
  const regenerateMutation = useMutation({
    mutationFn: (task: VideoTaskDetail) => runRetryTask({
      task, mode: providerSupportsSeedRetry(task.provider) ? "new_seed" : "same_seed",
    }, settings.gatewayToken),
    onSuccess: (response) => invalidateSessionQueries(response.scene_id ?? ""),
  });
  const highResolutionCandidateMutation = useMutation({
    mutationFn: (payload: HighResolutionCandidatePayload) => submitHighResolutionCandidate(payload, settings.gatewayToken),
    onSuccess: (response) => invalidateSessionQueries(response.scene_id ?? ""),
  });
  useMutationFeedback(retryMutation, sceneId);
  useMutationFeedback(sessionActionMutation, sceneId);
  useMutationFeedback(sessionDownloadMutation, sceneId);
  useMutationFeedback(regenerateMutation, sceneId);
  useMutationFeedback(highResolutionCandidateMutation, sceneId);
  const selectedSubjects = useMemo(
    () =>
      (subjectsQuery.data ?? []).filter((subject) =>
        selectedSubjectIds.includes(subject.subject_id),
      ),
    [selectedSubjectIds, subjectsQuery.data],
  );
  const subjectReferenceFileIds = useMemo(
    () =>
      Array.from(
        new Set(
          selectedSubjects.flatMap((subject) =>
            sceneReferences(subject).map((reference) => reference.file_id),
          ),
        ),
      ),
    [selectedSubjects],
  );

  // Cmd+Enter / Ctrl+Enter to submit
  useEffect(() => {
    const handler = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
        event.preventDefault();
        formRef.current?.requestSubmit();
      }
    };
    document.addEventListener("keydown", handler);
    return () => document.removeEventListener("keydown", handler);
  }, []);

  const selectedProvider = useMemo(
    () => providers.find((provider) => provider.id === providerId) ?? null,
    [providerId, providers],
  );
  const selectedModel = useMemo(
    () => selectedProvider?.models.find((model) => model.name === modelName) ?? null,
    [modelName, selectedProvider],
  );
  const selectedOperation = useMemo(() => {
    if (!selectedModel) {
      return null;
    }
    return (
      selectedModel.operations.find((operation) => operation.id === operationId) ??
      selectedModel.operations.find((operation) => operation.is_default) ??
      selectedModel.operations[0] ??
      null
    );
  }, [operationId, selectedModel]);
  const canCompose = sessionContextReady && composerDraft.ready && Boolean(selectedModel && selectedOperation && selectedProvider
    && isImageProviderType(selectedProvider.type) === (currentGenerationKind === "image"));
  const promptField = useMemo(() => selectedOperation?.fields.find((f) => f.target === "request" && f.key === "prompt") ?? null, [selectedOperation]);
  const durationField = useMemo(() => findField(selectedOperation, "duration_sec"), [selectedOperation]);
  const resolutionField = useMemo(() => findField(selectedOperation, "resolution"), [selectedOperation]);
  const orientationField = useMemo(() => findOptField(selectedOperation, "orientation_mode"), [selectedOperation]);
  const qualityField = useMemo(() => findOptField(selectedOperation, "quality", "resolution_tier"), [selectedOperation]);
  const backgroundField = useMemo(() => findOptField(selectedOperation, "background"), [selectedOperation]);
  const outputFormatField = useMemo(() => findOptField(selectedOperation, "output_format"), [selectedOperation]);
  const usesOfficialGptImage25Parameters = currentGenerationKind === "image" && Boolean(outputFormatField);
  const quickMediaFields = useMemo(() => {
    if (!selectedOperation) return [];
    const excluded = new Set([promptField, durationField, resolutionField, qualityField, orientationField].filter((f): f is ProviderOperationField => f !== null).map(fieldKey));
    const fileFields = selectedOperation.fields.filter((f) => !excluded.has(fieldKey(f)) && (f.input_type === "file" || f.input_type === "file_list"));
    const required = fileFields.filter((f) => f.required);
    return required.length ? required : fileFields.slice(0, 1);
  }, [durationField, orientationField, promptField, qualityField, resolutionField, selectedOperation]);
  const advancedFields = useMemo(() => {
    if (!selectedOperation) return [];
    if (usesOfficialGptImage25Parameters) {
      return selectedOperation.fields.filter((f) => ["output_format", "n", ...(selectedOperation.id === "edit" ? ["input_fidelity"] : [])].includes(f.key));
    }
    if (selectedProvider?.type === "tuzi_veo") {
      const hasStart = (files["provider_options:start_frame_file_id"]?.length ?? 0) > 0 || (reusedFileIds["provider_options:start_frame_file_id"]?.length ?? 0) > 0;
      return selectedOperation.fields.filter((f) => f.key === "input_reference_file_ids" || (f.key === "end_frame_file_id" && hasStart));
    }
    return [];
  }, [files, reusedFileIds, selectedProvider?.type, selectedOperation, usesOfficialGptImage25Parameters]);
  const imageProviders = useMemo(() => listVisibleProvidersByKind(providers, "image"), [providers]);
  const videoProviders = useMemo(() => listVisibleProvidersByKind(providers, "video"), [providers]);
  const providerChoices = useMemo(() => listVisibleProvidersByKind(providers, currentGenerationKind), [currentGenerationKind, providers]);
  const editOperation = useMemo(() => selectedModel?.operations.find((op) => op.id === "edit") ?? null, [selectedModel]);
  const generateOperation = useMemo(() => selectedModel?.operations.find((op) => op.id === "generate") ?? null, [selectedModel]);
  const usesTierPicker = currentGenerationKind === "image" || selectedProvider?.type === "tuzi_veo";
  const tierChoices = useMemo(() => {
    if (!usesTierPicker || !selectedProvider) return [];
    return Array.from(new Set(selectedProvider.models.map((m) => getModelTierLabel(m, currentGenerationKind))))
      .sort((a, b) => (TIER_ORDER.get(a) ?? 99) - (TIER_ORDER.get(b) ?? 99));
  }, [usesTierPicker, selectedProvider, currentGenerationKind]);
  const currentTierLabel = selectedModel
    ? getModelTierLabel(selectedModel, currentGenerationKind)
    : currentGenerationKind === "image" ? "1K" : "";
  useLayoutEffect(() => {
    if (!openPopover) {
      return;
    }

    const anchor = openPopover === "add" ? addButtonRef.current : settingsButtonRef.current;
    const popover = openPopover === "add" ? addPopoverRef.current : settingsPopoverRef.current;
    if (!anchor || !popover) {
      return;
    }

    const positionPopover = () => {
      const anchorRect = anchor.getBoundingClientRect();
      const viewportWidth = document.documentElement.clientWidth;
      const viewportHeight = window.innerHeight;
      const margin = 16;
      const gap = 10;
      const width = Math.min(popover.offsetWidth, viewportWidth - margin * 2);
      const desiredHeight = Math.min(popover.scrollHeight, 460);
      const spaceAbove = Math.max(0, anchorRect.top - gap - margin);
      const spaceBelow = Math.max(0, viewportHeight - anchorRect.bottom - gap - margin);
      const openAbove = desiredHeight <= spaceAbove || spaceAbove >= spaceBelow;
      const availableHeight = openAbove ? spaceAbove : spaceBelow;
      const maxHeight = Math.max(80, Math.min(460, availableHeight));
      const height = Math.min(desiredHeight, maxHeight);
      const preferredLeft =
        openPopover === "add" ? anchorRect.left : anchorRect.right - width;
      const left = Math.max(margin, Math.min(preferredLeft, viewportWidth - width - margin));
      const top = openAbove
        ? anchorRect.top - gap - height
        : anchorRect.bottom + gap;

      popover.style.left = `${left}px`;
      popover.style.top = `${Math.max(margin, top)}px`;
      popover.style.maxHeight = `${maxHeight}px`;
    };

    positionPopover();
    window.addEventListener("resize", positionPopover);
    window.addEventListener("scroll", positionPopover, true);
    const resizeObserver = new ResizeObserver(positionPopover);
    resizeObserver.observe(anchor);
    resizeObserver.observe(popover);

    return () => {
      window.removeEventListener("resize", positionPopover);
      window.removeEventListener("scroll", positionPopover, true);
      resizeObserver.disconnect();
    };
  }, [openPopover, selectedModel?.name, subjectsQuery.data?.length]);
  useEffect(() => {
    if (!openPopover) return;
    const anchor = openPopover === "add" ? addButtonRef.current : settingsButtonRef.current;
    const popover = openPopover === "add" ? addPopoverRef.current : settingsPopoverRef.current;
    popover?.querySelector<HTMLElement>("button,input,select")?.focus({ preventScroll: true });
    const dismiss = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      setOpenPopover(null);
      anchor?.focus({ preventScroll: true });
    };
    document.addEventListener("keydown", dismiss, true);
    return () => document.removeEventListener("keydown", dismiss, true);
  }, [openPopover]);
  const activeSubjectReferenceFileIds = currentGenerationKind === "image" && editOperation ? subjectReferenceFileIds : [];
  const hasImageSourceAttachments = imageSourceFiles.length > 0 || imageSourceReusedFileIds.length > 0 || activeSubjectReferenceFileIds.length > 0;
  const resolutionValue = resolutionField ? values[fieldKey(resolutionField)] ?? "" : "";
  const orientationValue = orientationField ? values[fieldKey(orientationField)] ?? "" : "";
  const qualityValue = qualityField ? values[fieldKey(qualityField)] ?? "" : "";
  const backgroundValue = backgroundField ? values[fieldKey(backgroundField)] ?? "" : "";
  const outputFormatValue = outputFormatField ? values[fieldKey(outputFormatField)] ?? "" : "";
  const durationValue = durationField ? values[fieldKey(durationField)] ?? "" : "";
  useEffect(() => {
    if (backgroundValue === "transparent" && outputFormatValue === "jpeg" && outputFormatField) {
      const key = fieldKey(outputFormatField);
      setValues((current) => ({ ...current, [key]: "png" }));
    }
  }, [backgroundValue, outputFormatField, outputFormatValue]);
  const durationChoices = useMemo(() => (durationField ? durationOptionsFromField(durationField) : []), [durationField]);
  const resolutionChoices = useMemo(() => buildResolutionChoices(resolutionField, resolutionValue), [resolutionField, resolutionValue]);
  const resolutionMeta = useMemo(() => parseResolutionMeta(resolutionValue), [resolutionValue]);
  const ratioChoices = useMemo(() => Array.from(new Set(resolutionChoices.map((i) => i.ratio).filter(Boolean))), [resolutionChoices]);
  const sizeChoices = useMemo(() => Array.from(new Set(resolutionChoices.map((i) => i.size).filter(Boolean))), [resolutionChoices]);
  const qualityChoices = useMemo(() => (qualityField?.options ?? []).map((o) => o.value).filter(Boolean), [qualityField?.options]);
  const orientationChoices = useMemo(() => (orientationField ? localizeDynamicField(orientationField, t).options : []), [orientationField, t]);
  const hasQuickSize = Boolean((qualityField && qualityChoices.length) || sizeChoices.length);
  const hideVideoRatioSelector = currentGenerationKind === "video" && selectedProvider?.type === "tuzi_veo" && orientationChoices.length > 0;
  const currentRatioDisplay = !resolutionField ? "-" : (resolutionMeta.ratio || resolutionValue || "-");
  const currentSizeDisplay = !hasQuickSize ? "-" : qualityField
    ? (qualityValue ? localizeDynamicField(qualityField, t).options.find((o) => o.value === qualityValue)?.label || qualityValue : "-")
    : (resolutionField && resolutionMeta.size ? resolutionMeta.size : "-");
  const promptValue = promptField ? values[fieldKey(promptField)] ?? "" : "";
  const primaryVideoFileField = currentGenerationKind === "video" ? quickMediaFields[0] ?? null : null;
  const canUploadInline = currentGenerationKind === "image" || Boolean(primaryVideoFileField);
  const inlineMultiUpload = currentGenerationKind === "image" || primaryVideoFileField?.input_type === "file_list";
  const attachmentPreviews = useMemo(() => {
    type Item = { field?: ProviderOperationField; source: "local" | "reused"; index: number; file?: File; fileId?: string };
    if (currentGenerationKind === "image") {
      return [
        ...imageSourceReusedFileIds.map<Item>((fileId, index) => ({ source: "reused", index, fileId })),
        ...imageSourceFiles.map<Item>((file, index) => ({ source: "local", index, file })),
      ];
    }
    const items: Item[] = [];
    for (const field of quickMediaFields) {
      const key = fieldKey(field);
      for (const [index, fileId] of (reusedFileIds[key] ?? []).entries()) items.push({ field, source: "reused", index, fileId });
      for (const [index, file] of (files[key] ?? []).entries()) items.push({ field, source: "local", index, file });
    }
    return items;
  }, [currentGenerationKind, files, imageSourceFiles, imageSourceReusedFileIds, quickMediaFields, reusedFileIds]);
  const modelChipLabel = t(currentGenerationKind === "image" ? "create.quickImage" : "create.quickVideo");
  const formatChipLabel = useMemo(() => {
    const parts: string[] = [];
    if (!hideVideoRatioSelector && currentRatioDisplay && currentRatioDisplay !== "-") {
      parts.push(currentRatioDisplay);
    }
    if (usesTierPicker) {
      if (currentTierLabel) parts.push(currentTierLabel);
    } else if (currentSizeDisplay && currentSizeDisplay !== "-") {
      parts.push(currentSizeDisplay);
    }
    return parts.join(" · ") || t("create.quickFormat");
  }, [
    currentRatioDisplay,
    currentSizeDisplay,
    currentTierLabel,
    hideVideoRatioSelector,
    t,
    usesTierPicker,
  ]);
  const keyboardShortcutLabel = useMemo(() => {
    if (typeof navigator === "undefined") {
      return "Ctrl Enter";
    }
    const platform = [navigator.platform, navigator.userAgent].join(" ");
    return /mac|iphone|ipad|ipod/i.test(platform) ? "⌘ Enter" : "Ctrl Enter";
  }, []);
  const submitLabel =
    currentGenerationKind === "image" ? t("create.generateImage") : t("create.generateVideo");

  useEffect(() => {
    if (currentGenerationKind !== "image" || !selectedModel) return;
    const nextOperation = hasImageSourceAttachments && editOperation ? editOperation : generateOperation;
    if (nextOperation && nextOperation.id !== operationId) setOperationId(nextOperation.id);
  }, [currentGenerationKind, editOperation, generateOperation, hasImageSourceAttachments, operationId, selectedModel]);

  useEffect(() => {
    if (currentGenerationKind !== "video" || selectedProvider?.type !== "tuzi_veo" || !currentTierLabel || !resolutionField) return;
    if (currentSizeDisplay === currentTierLabel) return;
    const nextResolution = pickResolutionValue(resolutionField, resolutionValue, { size: currentTierLabel });
    if (nextResolution && nextResolution !== resolutionValue) onFieldChanged(resolutionField, nextResolution);
  }, [currentGenerationKind, currentSizeDisplay, currentTierLabel, resolutionField, resolutionValue, selectedProvider?.type]);

  useEffect(() => {
    if (!providers.length || providerChoices.some((provider) => provider.id === providerId)) {
      return;
    }
    const preferredProviderId =
      currentGenerationKind === "image"
        ? settings.defaultImageProvider
        : settings.defaultVideoProvider;
    const defaultProvider =
      pickProviderByKind(providers, currentGenerationKind, preferredProviderId) ??
      providers[0];
    const defaultKind = isImageProviderType(defaultProvider.type) ? "image" : "video";
    if (!sceneId && defaultKind !== currentGenerationKind) {
      setCurrentGenerationKind(defaultKind);
      return;
    }
    const defaultModel = defaultProvider.models.find((m) => m.is_default) ?? defaultProvider.models[0] ?? null;
    const defaultOperation = pickDefaultOperation(defaultModel);
    setProviderId(defaultProvider.id);
    setModelName(defaultModel?.name ?? "");
    setOperationId(defaultOperation?.id ?? "");
  }, [currentGenerationKind, providerId, providerChoices, providers, sceneId, settings.defaultImageProvider, settings.defaultVideoProvider]);

  useEffect(() => {
    const pending = settings.pendingReuseDraft;
    if (!pending || !providers.length) {
      return;
    }
    const pendingKind = catalog?.providers.find((provider) => provider.id === pending.provider)?.type.includes("image") ? "image" : currentGenerationKind;
    const pendingProvider = providers.find((provider) => provider.id === pending.provider)
      ?? pickProviderByKind(providers, pendingKind, "");
    if (pendingProvider) {
      const pendingKind = isImageProviderType(pendingProvider.type) ? "image" : "video";
      if (pendingKind !== currentGenerationKind) {
        setCurrentGenerationKind(pendingKind);
      }
    }
    if (pendingProvider && providerId !== pendingProvider.id) {
      setProviderId(pendingProvider.id);
    }
    const pendingModel = pendingProvider?.models.find((model) => model.name === pending.model)
      ?? pendingProvider?.models.find((model) => model.is_default);
    if (pendingProvider && pendingModel && (pending.provider !== pendingProvider.id || pending.model !== pendingModel.name)) {
      settings.setPendingReuseDraft({ ...pending, provider: pendingProvider.id, model: pendingModel.name });
      return;
    }
    if (pendingModel && modelName !== pendingModel.name) setModelName(pendingModel.name);
    if (operationId !== pending.operation) setOperationId(pending.operation);
    if (sceneId !== (pending.sceneId ?? "")) setSceneId(pending.sceneId ?? "");
  }, [currentGenerationKind, modelName, operationId, providerId, providers, settings.pendingReuseDraft]);

  useEffect(() => {
    if (!composerDraft.ready) return;
    const params = new URLSearchParams(location.search);
    const subjectId = params.get("subjectId")?.trim() ?? "";
    if (subjectId && subjectsQuery.data?.some((i) => i.subject_id === subjectId)) {
      setSelectedSubjectIds([subjectId]);
      if (currentGenerationKind !== "image") setCurrentGenerationKind("image");
      return;
    }
    const useSubjectId = params.get("useSubject")?.trim() ?? "";
    if (useSubjectId && subjectsQuery.data?.some((i) => i.subject_id === useSubjectId)) {
      setSelectedSubjectIds((ids) => (ids.includes(useSubjectId) ? ids : [...ids, useSubjectId]));
      navigate("/create", { replace: true });
    }
  }, [composerDraft.ready, currentGenerationKind, location.search, navigate, subjectsQuery.data]);

  useEffect(() => {
    if (!selectedProvider || selectedProvider.models.some((m) => m.name === modelName)) return;
    const nextModel = selectedProvider.models.find((m) => m.is_default) ?? selectedProvider.models[0] ?? null;
    setModelName(nextModel?.name ?? "");
    setOperationId(pickDefaultOperation(nextModel)?.id ?? "");
  }, [composerDraft.ready, modelName, selectedProvider]);

  useEffect(() => {
    if (!selectedModel || selectedModel.operations.some((op) => op.id === operationId)) return;
    setOperationId(pickDefaultOperation(selectedModel)?.id ?? "");
  }, [operationId, selectedModel]);

  useEffect(() => {
    if (!selectedOperation || !composerDraft.ready) {
      return;
    }
    if (skipNextPendingClearHydrationRef.current && !settings.pendingReuseDraft) {
      skipNextPendingClearHydrationRef.current = false;
      return;
    }
    // Only the current scene's unsent draft supplies content. Legacy field
    // storage supplies preferences, never a prompt, attachment or edit source.
    const hydrated: Record<string, string> = { ...values };
    for (const field of selectedOperation.fields) {
      if (!isComposerField(field.target, field.key)) continue;
      const key = fieldKey(field);
      if (hydrated[key] !== undefined || field.key === "prompt"
        || field.input_type === "file" || field.input_type === "file_list") continue;
      const stored = localStorage.getItem(
        fieldStorageKey(providerId, modelName, selectedOperation.id, field),
      );
      if (stored != null) {
        hydrated[key] = stored;
      }
    }

    const pending = settings.pendingReuseDraft;
    let pendingImageSourceFileIds: string[] = [];
    if (
      pending &&
      (pending.sceneId ?? "") === sceneId &&
      pending.provider === providerId &&
      pending.model === modelName &&
      pending.operation === selectedOperation.id
    ) {
      const applied = applyDraft(hydrated, selectedOperation, pending);
      setReusedFileIds(applied.reusedFileIds);
      setGenerationId(pending.generationId);
      setParentVersionId(pending.parentVersionId);
      setSelectedSubjectIds(pending.subjectIds ?? []);
      setVersionEditBasePrompt(pending.editBaseFileId ? pending.prompt : null);
      setModificationInstruction(pending.modificationInstruction ?? "");
      pendingImageSourceFileIds = extractDraftImageSourceFileIds(pending.providerOptions);
      skipNextPendingClearHydrationRef.current = true;
      settings.setPendingReuseDraft(null);
      setHint(
        applied.reusedFileCount > 0
          ? t("create.hintReusedDraftWithFiles", { count: applied.reusedFileCount })
          : t("create.hintReusedDraft"),
        "info",
      );
    }

    const launchParams = new URLSearchParams(location.search);
    const launchSubjectId = launchParams.get("subjectId")?.trim() ?? "";
    const launchSubject = subjectsQuery.data?.find(
      (subject) => subject.subject_id === launchSubjectId,
    );
    if (launchSubject && promptField && currentGenerationKind === "image") {
      hydrated[fieldKey(promptField)] = buildSubjectReferencePrompt(
        launchSubject,
        launchParams.get("subjectRole")?.trim() || "anchor",
      );
    }

    applySettingDefaults(hydrated, selectedOperation, settings, providerId);
    for (const field of selectedOperation.fields) {
      if (isComposerField(field.target, field.key) && field.key !== "prompt"
        && field.input_type !== "file" && field.input_type !== "file_list"
        && hydrated[fieldKey(field)] === undefined && field.default != null) {
        hydrated[fieldKey(field)] = valueToStoredString(field.default);
      }
      if (field.input_type !== "select" || !field.options.length) {
        continue;
      }
      const key = fieldKey(field);
      const value = hydrated[key];
      if (!value || field.options.some((option) => option.value === value)) {
        continue;
      }
      const defaultValue = field.default == null ? "" : valueToStoredString(field.default);
      if (defaultValue && field.options.some((option) => option.value === defaultValue)) {
        hydrated[key] = defaultValue;
      } else {
        delete hydrated[key];
      }
    }
    setValues(sanitizeComposerValues(hydrated));
    if (pendingImageSourceFileIds.length) {
      setImageSourceFiles([]);
      setImageSourceReusedFileIds(pendingImageSourceFileIds);
    }
  }, [composerDraft.ready, composerDraft.scope, currentGenerationKind, location.search, modelName, navigate, providerId, selectedOperation, settings.defaultDurationSec, settings.defaultQuality, settings.defaultRatio, settings.historyRetentionDays, settings.pendingReuseDraft, settings.providerDefaults, settings.setPendingReuseDraft, subjectsQuery.data]);

  useEffect(() => {
    if (!settings.savePromptHistory) localStorage.removeItem(RECENT_PROMPTS_KEY);
  }, [settings.savePromptHistory]);

  useEffect(() => {
    if (!selectedProvider || !selectedModel || !selectedOperation || !composerDraft.ready) return;
    const nextDefaults = captureProviderDefaultsFromValues(settings, providerId, selectedOperation, values);
    const isImg = isImageProviderType(selectedProvider.type);
    const cur = settings.providerDefaults[providerId];
    if ((isImg ? providerId === settings.defaultImageProvider : providerId === settings.defaultVideoProvider)
      && cur?.defaultRatio === nextDefaults.defaultRatio && cur?.defaultDurationSec === nextDefaults.defaultDurationSec
      && cur?.defaultQuality === nextDefaults.defaultQuality && cur?.defaultOutputFormat === nextDefaults.defaultOutputFormat) {
      return;
    }
    settings.setSettings({
      providerDefaults: { ...settings.providerDefaults, [providerId]: nextDefaults },
      ...(isImg ? { defaultImageProvider: providerId } : { defaultVideoProvider: providerId }),
    });
  }, [composerDraft.ready, modelName, operationId, providerId, selectedModel, selectedOperation, selectedProvider, settings, values]);

  const submitMutation = useMutation({
    mutationFn: async (_submission: { scope: string; revision: number; prompt: string; navigationRevision: number }) => {
      if (!canCompose || _submission.navigationRevision !== openSessionRequestRef.current) {
        throw new Error(t("common.loading"));
      }
      if (!selectedOperation) {
        throw new Error(t("create.errorNoOperation"));
      }
      const payload: VideoGenerationRequest = {
        provider: "",
        model: "",
        ...selectedModel?.routing_goal,
        operation: selectedOperation.id,
        scene_id: sceneId || null,
        generation_id: sceneId ? generationId : null,
        parent_version_id: sceneId ? parentVersionId : null,
        image_context: currentGenerationKind === "image" && sceneId && !hasImageSourceAttachments
          ? { mode: "latest" } : undefined,
        provider_options: {},
      };
      const requestPayload = payload as unknown as Record<string, unknown>;

      const assignTarget = (field: ProviderOperationField, value: unknown) => {
        if (field.target === "request") requestPayload[field.key] = value;
        else payload.provider_options[field.key] = value;
      };
      for (const field of selectedOperation.fields) {
        if (!isComposerField(field.target, field.key)) continue;
        if (field.key === "end_frame_file_id" && !files["provider_options:start_frame_file_id"]?.length && !reusedFileIds["provider_options:start_frame_file_id"]?.length) continue;
        const key = fieldKey(field);
        if (field.input_type === "file" || field.input_type === "file_list") {
          const isSharedImage = currentGenerationKind === "image" && (field.key === "image_file_ids" || field.key === "input_reference_file_ids");
          const selectedFiles = isSharedImage ? imageSourceFiles : files[key] ?? [];
          const reusableIds = isSharedImage ? Array.from(new Set([...imageSourceReusedFileIds, ...activeSubjectReferenceFileIds])) : reusedFileIds[key] ?? [];
          if (!selectedFiles.length && !reusableIds.length) {
            if (field.required) throw new Error(t("create.errorMissingRequiredFile", { label: localizeDynamicField(field, t).label }));
            continue;
          }
          const uploadedIds: string[] = [];
          for (let i = 0; i < selectedFiles.length; i += 1) {
            if (_submission.navigationRevision === openSessionRequestRef.current && composerDraft.isCurrent(_submission.scope, _submission.revision)) {
              setHint(t("create.hintUploading", { index: i + 1, total: selectedFiles.length }), "pending");
            }
            uploadedIds.push((await uploadFile(selectedFiles[i], settings.gatewayToken)).file_id);
          }
          const merged = selectedFiles.length ? Array.from(new Set([...reusableIds, ...uploadedIds])) : reusableIds;
          assignTarget(field, field.input_type === "file" ? (merged[0] ?? null) : merged);
          continue;
        }
        const inputField = localizeDynamicField(field, t);
        const parsed = parseFieldValue(inputField, values[key] ?? "", {
          numberRequired: (label) => t("error.numberRequired", { label }),
          numberRange: (label, min, max, step) => t("error.numberRange", { label, min: min ?? "—", max: max ?? "—", step: step ?? "—" }),
          invalidJson: (label) => t("error.invalidJson", { label }),
        });
        if (isFieldEmpty(parsed, field)) {
          if (field.required) throw new Error(t("create.errorRequired", { label: inputField.label }));
          continue;
        }
        assignTarget(field, parsed);
      }
      const operationHasFileSource = selectedOperation.fields.some(
        (field) =>
          (field.key === "image_file_ids" || field.key === "input_reference_file_ids") &&
          (field.input_type === "file" || field.input_type === "file_list"),
      );
      if (currentGenerationKind === "image" && !operationHasFileSource && versionEditBasePrompt !== null) {
        throw new Error(
          locale === "zh-CN"
            ? "当前模型不支持带入上一版图片，请切换到支持图片编辑或参考图的模型。"
            : "This model cannot use the previous image. Choose a model with edit or image-reference support.",
        );
      }
      if (versionEditBasePrompt !== null) {
        const instruction = modificationInstruction.trim();
        if (!instruction) {
          throw new Error(
            locale === "zh-CN" ? "请输入这次要修改的内容。" : "Describe what to change in this version.",
          );
        }
        payload.prompt = buildVersionEditPrompt(versionEditBasePrompt, instruction);
      }
      if (selectedSubjects.length > 0) {
        payload.subject_bindings = selectedSubjects.map((subject) => ({
          subject_id: subject.subject_id,
          kind: subject.kind,
          name: subject.name,
          description: subject.description,
          fixed_traits: subject.fixed_traits,
          reference_file_ids: activeSubjectReferenceFileIds.length
            ? sceneReferences(subject).map((reference) => reference.file_id)
            : [],
        }));
        if (versionEditBasePrompt === null) {
          payload.prompt = buildPromptWithSubjects(payload.prompt ?? "", selectedSubjects);
        }
      }
      payload.provider_options = Object.fromEntries(Object.entries(sanitizeComposerOptions(payload.provider_options))
        .filter(([key]) => selectedOperation.fields.some((field) => field.target === "provider_options" && field.key === key)));
      if (!sceneId) {
        const title = (promptValue.trim() || (locale === "zh-CN" ? "新会话" : "New chat")).slice(0, 160);
        const session = await createScene({ title, description: "" }, settings.gatewayToken);
        payload.scene_id = session.scene_id;
        await queryClient.invalidateQueries({ queryKey: ["scenes", settings.gatewayToken] });
      }
      return createVideoTask(payload, settings.gatewayToken, selectedProvider?.type);
    },
    onSuccess: async (response, submission) => {
      const stillCurrent = submission.navigationRevision === openSessionRequestRef.current
        && composerDraft.isCurrent(submission.scope, submission.revision);
      composerDraft.acknowledge(submission.scope, submission.revision);
      if (stillCurrent) {
        if (response.scene_id && response.scene_id !== sceneId) setSceneId(response.scene_id);
        setOpenPopover(null);
        setShowAdvanced(false);
        setHint("");
        requestAnimationFrame(autoResizeTextarea);
      }
      await invalidateSessionQueries(response.scene_id);
    },
    onError: (error: Error, submission) => {
      if (submission.navigationRevision === openSessionRequestRef.current
        && composerDraft.isCurrent(submission.scope, submission.revision)) {
        setHint(t("create.hintSubmitFailed", { message: error.message }));
      }
    },
  });

  const onFileFieldChanged = (field: ProviderOperationField, nextFiles: File[]) => {
    const key = fieldKey(field);
    setFiles((current) => ({ ...current, [key]: nextFiles }));
    if (field.input_type === "file") {
      setReusedFileIds((current) => {
        if (!current[key]) return current;
        const next = { ...current };
        delete next[key];
        return next;
      });
    }
  };

  const onReusedFileIdsChanged = (field: ProviderOperationField, nextFileIds: string[]) => {
    const key = fieldKey(field);
    setReusedFileIds((current) => {
      if (!nextFileIds.length) {
        if (!current[key]) return current;
        const next = { ...current };
        delete next[key];
        return next;
      }
      return { ...current, [key]: nextFileIds };
    });
  };

  const onFieldChanged = (
    field: ProviderOperationField,
    nextValue: string,
  ) => {
    const key = fieldKey(field);
    setValues((current) => ({ ...current, [key]: nextValue }));
    if (field.key === "prompt" || field.input_type === "password" || field.input_type === "file" || field.input_type === "file_list") {
      return;
    }
    localStorage.setItem(
      fieldStorageKey(providerId, modelName, operationId || selectedOperation?.id || "", field),
      nextValue,
    );
  };
  const autoResizeTextarea = () => {
    const el = textareaRef.current;
    if (!el) return;
    const style = window.getComputedStyle(el);
    const lineHeight = Number.parseFloat(style.lineHeight) || 24;
    const paddingTop = Number.parseFloat(style.paddingTop) || 0;
    const paddingBottom = Number.parseFloat(style.paddingBottom) || 0;
    const minHeight = lineHeight * COMPOSER_PROMPT_MIN_ROWS + paddingTop + paddingBottom;
    const viewportHeight = window.visualViewport?.height ?? window.innerHeight;
    const maxHeight = Math.max(minHeight, Math.min(
      lineHeight * COMPOSER_PROMPT_MAX_ROWS + paddingTop + paddingBottom,
      viewportHeight / 4,
    ));
    const isFocused = document.activeElement === el;
    const isCaretAtEnd = el.selectionStart === el.value.length && el.selectionEnd === el.value.length;

    el.style.height = "auto";
    el.style.height = `${Math.min(Math.max(el.scrollHeight, minHeight), maxHeight)}px`;
    el.style.overflowY = el.scrollHeight > maxHeight ? "auto" : "hidden";

    if (el.scrollHeight > maxHeight && (!isFocused || isCaretAtEnd)) {
      el.scrollTop = el.scrollHeight;
    }
    if (isFocused) {
      formRef.current?.scrollIntoView({ block: "nearest" });
    }
  };
  const removeVersionEditBasePrompt = () => {
    if (!promptField) {
      return;
    }

    onFieldChanged(promptField, modificationInstruction);
    setVersionEditBasePrompt(null);
    setModificationInstruction("");
    requestAnimationFrame(autoResizeTextarea);
  };
  const adjustSessionDescription = (task: VideoTaskDetail) => {
    if (!promptField) return;
    setVersionEditBasePrompt(null);
    setModificationInstruction("");
    onFieldChanged(promptField, describeTaskPrompt(task.prompt).text);
    requestAnimationFrame(() => {
      textareaRef.current?.focus();
      autoResizeTextarea();
    });
  };
  // Restore textarea height when the prompt changes on mount / route return.
  useEffect(() => {
    // Defer to next frame so the DOM has rendered the value.
    requestAnimationFrame(autoResizeTextarea);
  }, [modificationInstruction, promptValue]);
  useEffect(() => {
    let frame = 0;
    const resize = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        const stage = formRef.current?.closest<HTMLElement>(".create-stage");
        stage?.style.setProperty("--composer-viewport-height", `${window.visualViewport?.height ?? window.innerHeight}px`);
        autoResizeTextarea();
      });
    };
    resize();
    window.addEventListener("resize", resize);
    window.visualViewport?.addEventListener("resize", resize);
    return () => {
      cancelAnimationFrame(frame);
      window.removeEventListener("resize", resize);
      window.visualViewport?.removeEventListener("resize", resize);
    };
  }, []);
  const removeInlineFile = (item: typeof attachmentPreviews[number]) => {
    if (!item.field) {
      if (item.source === "reused" && item.fileId) {
        const next = imageSourceReusedFileIds.filter((id) => id !== item.fileId);
        setImageSourceReusedFileIds(next);
        if (!next.length && versionEditBasePrompt !== null) removeVersionEditBasePrompt();
      } else {
        setImageSourceFiles(imageSourceFiles.filter((_, i) => i !== item.index));
      }
      return;
    }
    const key = fieldKey(item.field);
    if (item.source === "reused" && item.fileId) {
      onReusedFileIdsChanged(item.field, (reusedFileIds[key] ?? []).filter((id) => id !== item.fileId));
    } else if (item.source === "local") {
      onFileFieldChanged(item.field, (files[key] ?? []).filter((_, i) => i !== item.index));
    }
  };
  const handleInlineFilePick = (event: React.ChangeEvent<HTMLInputElement>) => {
    const picked = Array.from(event.target.files ?? []);
    event.currentTarget.value = "";
    if (!canUploadInline || !picked.length) return;
    if (!isValidImageBatch(picked, maxUploadBytes)) {
      setHint(t("create.uploadInvalid", { help: uploadHelp }));
      return;
    }
    if (currentGenerationKind === "image") {
      if (versionEditBasePrompt !== null) {
        setImageSourceReusedFileIds([]);
        setVersionEditBasePrompt(null);
        setValues((current) => ({ ...current, "request:prompt": modificationInstruction }));
        setModificationInstruction("");
      }
      setImageSourceFiles([...imageSourceFiles, ...picked]);
      return;
    }
    if (!primaryVideoFileField) return;
    const key = fieldKey(primaryVideoFileField);
    const current = files[key] ?? [];
    onFileFieldChanged(primaryVideoFileField, primaryVideoFileField.input_type === "file_list" ? [...current, ...picked] : [picked[0]]);
  };
  const onGenerationKindChanged = (nextKind: "image" | "video") => {
    if (nextKind === currentGenerationKind) {
      return;
    }
    setCurrentGenerationKind(nextKind);
    const preferredProviderId =
      nextKind === "image" ? settings.defaultImageProvider : settings.defaultVideoProvider;
    const nextProvider = pickProviderByKind(providers, nextKind, preferredProviderId);
    if (!nextProvider) {
      return;
    }
    setProviderId(nextProvider.id);
  };
  const selectModelTier = (tierLabel: string) => {
    if (!selectedProvider) return;
    const nextModel = selectedProvider.models.find((m) => getModelTierLabel(m, currentGenerationKind) === tierLabel);
    if (!nextModel) return;
    if (modelName !== nextModel.name) setModelName(nextModel.name);
    if (currentGenerationKind === "video") {
      const nextOp = nextModel.operations.find((op) => op.is_default) ?? nextModel.operations[0] ?? null;
      if (nextOp && operationId !== nextOp.id) setOperationId(nextOp.id);
      if (selectedProvider.type === "tuzi_veo" && resolutionField) {
        const nextResolution = pickResolutionValue(resolutionField, resolutionValue, { size: tierLabel });
        if (nextResolution && nextResolution !== resolutionValue) onFieldChanged(resolutionField, nextResolution);
      }
    }
  };
  const onRatioChanged = (nextRatio: string) => {
    if (!resolutionField) {
      return;
    }
    const nextResolution = pickResolutionValue(resolutionField, resolutionValue, { ratio: nextRatio });
    if (!nextResolution) {
      return;
    }
    onFieldChanged(resolutionField, nextResolution);
  };
  const onOrientationChanged = (nextOrientation: string) => {
    if (!orientationField) {
      return;
    }
    onFieldChanged(orientationField, nextOrientation);
    if (!resolutionField) {
      return;
    }
    if (nextOrientation !== "landscape" && nextOrientation !== "portrait") {
      return;
    }
    const nextResolution = pickResolutionValueByOrientation(
      resolutionField,
      resolutionValue,
      nextOrientation,
    );
    if (!nextResolution) {
      return;
    }
    onFieldChanged(resolutionField, nextResolution);
  };
  const onSizeChanged = (nextSize: string) => {
    if (currentGenerationKind === "video" && selectedProvider?.type === "tuzi_veo") {
      selectModelTier(nextSize);
      return;
    }
    if (qualityField) {
      onFieldChanged(qualityField, nextSize);
      return;
    }
    if (!resolutionField) {
      return;
    }
    const nextResolution = pickResolutionValue(resolutionField, resolutionValue, { size: nextSize });
    if (!nextResolution) {
      return;
    }
    onFieldChanged(resolutionField, nextResolution);
  };
  const statusLabel = (task: VideoTaskDetail): string => {
    const map: Record<string, string> = {
      running: "create.feedbackRunning", succeeded: "create.feedbackSucceeded",
      failed: "create.feedbackFailed", canceled: "create.feedbackCanceled",
    };
    if (task.status === "queued") {
      return task.queue_position && task.queue_position > 0
        ? t("create.feedbackQueuedWithPosition", { position: task.queue_position })
        : t("create.feedbackQueued");
    }
    return map[task.status] ? t(map[task.status]) : task.status;
  };
  const orderedSessions = [...(scenesQuery.data ?? [])].sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at));
  const selectedSession = orderedSessions.find((session) => session.scene_id === sceneId) ?? null;
  const openSessionRoute = (targetUrl: string, resetKind = false) => {
    openSessionRequestRef.current += 1;
    settings.setPendingReuseDraft(null);
    settings.setPendingReuseLoading(false);
    if (resetKind) { clearHint(); setCurrentGenerationKind("image"); }
    setHistoryOpen(false);
    navigate(targetUrl, { state: null });
  };
  const startNewSession = () => openSessionRoute("/create", true);
  const openSession = (sessionId: string) => openSessionRoute(`/create?sceneId=${encodeURIComponent(sessionId)}`);
  const conversationVersions = useMemo(
    () =>
      [...(activeSessionQuery.data?.generations ?? [])]
        .flatMap((generation) => generation.versions)
        .sort((left, right) => Date.parse(left.created_at) - Date.parse(right.created_at)),
    [activeSessionQuery.data?.generations],
  );
  const sessionImageTasks = useMemo(
    () =>
      conversationVersions.filter(
        (version) =>
          version.asset_type === "image" &&
          version.status !== "failed" &&
          extractImageUrls(version).length > 0,
      ),
    [conversationVersions],
  );
  const sessionImageItems = useMemo(
    () => buildLightboxItems(sessionImageTasks, "image"),
    [sessionImageTasks],
  );
  useEffect(() => {
    if (!sceneId) {
      return;
    }
    shouldStickTranscriptToBottomRef.current = true;
    const frame = window.requestAnimationFrame(() => {
      const transcript = transcriptRef.current;
      if (transcript) {
        transcript.scrollTop = transcript.scrollHeight;
      }
    });
    return () => window.cancelAnimationFrame(frame);
  }, [conversationVersions.length, sceneId]);
  const topBar = (
    <CreateTopBar
      returnSessionId={sceneId}
      sidebarVisible={historyOpen}
      breadcrumb={
        <div className="create-header-controls flex min-w-0 items-center gap-2">
          <button
            type="button"
            className="topbar-icon-btn session-history-toggle"
            aria-label={t("create.sessions.toggle")}
            aria-expanded={historyOpen}
            aria-controls="session-history-sidebar"
            title={t("create.sessions.toggle")}
            onClick={() => setHistoryOpen((open) => !open)}
          >
            <ClockCounterClockwise size={19} />
          </button>
          <button
            type="button"
            className="topbar-icon-btn session-new-button"
            aria-label={t("create.sessions.new")}
            title={t("create.sessions.new")}
            onClick={startNewSession}
          >
            <Plus size={18} />
          </button>
        </div>
      }
    />
  );
  const historyDrawer = historyOpen ? (
    <>
      <button
        type="button"
        className="session-sidebar-backdrop"
        aria-label={t("common.close")}
        onClick={() => setHistoryOpen(false)}
      />
      <aside id="session-history-sidebar" className="session-sidebar" aria-label={t("create.sessions.title")}>
        <div className="session-sidebar-heading">
          <span className="wordmark">SceneWords</span>
          <button type="button" className="topbar-icon-btn" aria-label={t("common.close")} onClick={() => setHistoryOpen(false)}>
            <X size={17} />
          </button>
        </div>
        <nav className="session-sidebar-navigation" aria-label={t("nav.primary")}>
          <button
            type="button"
            className="session-sidebar-nav-item"
            onClick={() => {
              setHistoryOpen(false);
              navigate("/works", { state: sceneId ? { returnSessionId: sceneId } : null });
            }}
          >
            <Images size={18} /> {t("nav.works")}
          </button>
          <button
            type="button"
            className="session-sidebar-nav-item"
            onClick={() => {
              setHistoryOpen(false);
              navigate("/subjects", { state: sceneId ? { returnSessionId: sceneId } : null });
            }}
          >
            <UsersThree size={18} /> {t("nav.subjects")}
          </button>
        </nav>
        <div className="session-sidebar-divider" />
        <div className="session-sidebar-section-title">{t("create.sessions.title")}</div>
        {scenesQuery.isError || scenesQuery.fetchStatus === "paused" ? (
          <RetryAlert className="session-sidebar-empty" message={scenesQuery.error?.message ?? t("create.sessions.offline")} retryLabel={t("create.failure.retry")} onRetry={() => void scenesQuery.refetch()} />
        ) : null}
        {scenesQuery.isPending ? (
          scenesQuery.fetchStatus === "paused" ? null : <p className="session-sidebar-empty" role="status">{t("common.loading")}</p>
        ) : orderedSessions.length === 0 && !scenesQuery.isError ? (
          <p className="session-sidebar-empty">{t("create.sessions.empty")}</p>
        ) : (
          <nav className="session-sidebar-list" aria-label={t("create.sessions.title")}>
            {orderedSessions.map((session) => (
              <button
                key={session.scene_id}
                type="button"
                className={`session-sidebar-item ${session.scene_id === sceneId ? "session-sidebar-item-active" : ""}`}
                aria-current={session.scene_id === sceneId ? "page" : undefined}
                onClick={() => void openSession(session.scene_id)}
              >
                <span className="session-sidebar-item-title">{session.title}</span>
                <span className="session-sidebar-item-date">
                  {new Intl.DateTimeFormat(locale, { month: "short", day: "numeric" }).format(new Date(session.updated_at))}
                </span>
              </button>
            ))}
          </nav>
        )}
        <button type="button" className="session-sidebar-new" onClick={startNewSession}>
          <Plus size={16} /> {t("create.sessions.new")}
        </button>
      </aside>
    </>
  ) : null;

  const isPreparingReuse = settings.pendingReuseLoading || Boolean(settings.pendingReuseDraft);
  if (loading || isPreparingReuse) {
    return (
      <div>
        {topBar}
        {historyDrawer}
        <div className="create-stage">
          <div className="composer">
            {isPreparingReuse ? (
              <div
                className="flex min-h-24 items-center justify-center gap-2 rounded-[var(--radius-lg)] border border-[var(--c-border)] bg-[var(--c-surface)] text-sm text-[var(--c-text-secondary)] shadow-[var(--shadow-composer)]"
                role="status"
                aria-live="polite"
              >
                <CircleNotch size={16} className="animate-spin" />
                {t("create.preparingReuse")}
              </div>
            ) : (
              <div className="skeleton h-[90px] w-full rounded-[var(--radius-lg)]" />
            )}
          </div>
        </div>
      </div>
    );
  }
  if (!providers.some((provider) => provider.models.some((model) => model.operations.length))) {
    return (
      <div>
        {topBar}
        {historyDrawer}
        <div className="create-stage">
          {catalogError ? <RetryAlert className="card flex max-w-full flex-wrap items-center gap-3" message={catalogError} retryLabel={t("create.failure.retry")} onRetry={onRetryCatalog} /> : <p className="text-sm text-[var(--c-text-secondary)]">{t("create.noAvailable")}</p>}
        </div>
      </div>
    );
  }

  const hasQuickParams = Boolean(
    (resolutionField && (ratioChoices.length > 0 || resolutionValue)) ||
    (usesTierPicker ? tierChoices.length > 0 : hasQuickSize) ||
    (orientationField && orientationChoices.length > 0) ||
    (durationField && durationChoices.length > 0),
  );
  const subjectReferencesSupported =
    currentGenerationKind === "image" &&
    Boolean(editOperation);
  const toggleSubject = (subjectId: string) => {
    setSelectedSubjectIds((ids) =>
      ids.includes(subjectId) ? ids.filter((id) => id !== subjectId) : [...ids, subjectId],
    );
  };
  return (
    <div>
      {topBar}
      {historyDrawer}
      <div className={`create-stage ${sceneId ? "create-stage-session" : ""}`}>
      {sceneId ? (
        <section
          ref={transcriptRef}
          className="session-transcript"
          tabIndex={-1}
          aria-label={activeSessionQuery.data?.title ?? selectedSession?.title ?? t("create.sessions.title")}
          aria-busy={activeSessionQuery.isPending && !sessionUnavailable}
          onScroll={() => {
            const transcript = transcriptRef.current;
            if (transcript) {
              shouldStickTranscriptToBottomRef.current =
                transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight < 64;
            }
          }}
        >
          {sessionUnavailable ? <RetryAlert className="card flex flex-wrap items-center gap-3" message={activeSessionQuery.error?.message ?? t("create.sessions.offline")} retryLabel={t("create.failure.retry")} onRetry={() => void activeSessionQuery.refetch()} /> : null}
          {activeSessionQuery.isPending && !sessionUnavailable ? (
            <div role="status" aria-label={t("common.loading")} className="session-transcript-loading">
              <span className="mb-4 flex items-center gap-2"><CircleNotch size={16} className="animate-spin" aria-hidden="true" />{t("common.loading")}</span>
              <div className="skeleton h-24 w-2/3 rounded-[var(--radius-lg)]" />
              <div className="skeleton mt-4 h-48 w-full rounded-[var(--radius-lg)]" />
            </div>
          ) : conversationVersions.map((version) => {
            const imageOutputs = version.status === "succeeded" && version.asset_type === "image" ? extractImageOutputs(version) : [];
            const images = imageOutputs.map((output) => output.url);
            const videoUrl = version.status === "succeeded" && version.asset_type === "video" ? extractVideoUrl(version) : null;
            const mediaUrls = videoUrl ? [videoUrl] : images;
            const taskActions = buildMediaSidebarActions({
              task: version, t, showBothRetryActions: false, retryModeDefault: "same_seed",
              onDeleteConfirmed: () => sessionActionMutation.mutate({ taskId: version.task_id, assetType: version.asset_type, action: "delete" }),
              onCancelConfirmed: () => sessionActionMutation.mutate({ taskId: version.task_id, assetType: version.asset_type, action: "cancel" }),
              onRetry: () => retryMutation.mutate(version),
            });
            const isRetrying = retryMutation.isPending && retryMutation.variables?.task_id === version.task_id;
            const retryError = retryMutation.variables?.task_id === version.task_id ? retryMutation.error : null;
            const queuedRetryId = retryMutation.isSuccess && retryMutation.variables?.task_id === version.task_id;
            const imageActions: SessionImageAction[] = [];
            if (images.length && catalog) {
              try {
                const sizes = getImageResizeOptions(version, catalog);
                imageActions.push("edit");
                if (sizes.some((size) => size.value !== "auto")) imageActions.push("resize");
              } catch {
                // Historical models without reference support retain details/download/delete.
              }
              if (catalog.routing_providers?.some((provider) => provider.type.includes("image") && provider.models.some((model) =>
                model.routing_goal?.resolution_tier === "4k" && model.operations.some((operation) => operation.id === "edit")))) {
                imageActions.push("highResolutionCandidate");
              }
            }
            return (
              <article className="session-turn" key={version.task_id} id={`session-task-${version.task_id}`}>
                <div className="session-message-row session-message-row--user">
                  <p className="session-turn-prompt">{describeTaskPrompt(version.prompt).text || t("works.emptyPrompt")}</p>
                </div>
                <div className="session-message-row session-message-row--assistant">
                  <div className="session-message-group session-result-card" data-multiple={images.length > 1}>
                {images.length ? (
                  <div className="session-turn-images">
                    {imageOutputs.map(({ url, index }) => {
                      const item = sessionImageItems.find(
                        (candidate) => candidate.taskId === version.task_id && candidate.imageIndex === index,
                      );
                      return (
                        <SessionImage
                          key={index}
                          task={version}
                          src={url}
                          statusLabel={statusLabel(version)}
                          onOpen={() => {
                            if (item) {
                              setSessionImagePreview({
                                taskId: item.taskId,
                                itemKey: item.key,
                                tasks: conversationVersions,
                              });
                            }
                          }}
                          onLoad={() => {
                            if (shouldStickTranscriptToBottomRef.current) {
                              window.requestAnimationFrame(() => {
                                const transcript = transcriptRef.current;
                                if (transcript) {
                                  transcript.scrollTop = transcript.scrollHeight;
                                }
                              });
                            }
                          }}
                        />
                      );
                    })}
                  </div>
                ) : (
                  <SessionImage key={`${version.task_id}-${videoUrl ?? version.status}`} task={version} src={videoUrl ?? undefined} statusLabel={statusLabel(version)} />
                )}
                  <div className="session-turn-actions">
                    <SessionResultActions
                      images={mediaUrls}
                      imageActions={imageActions}
                      disabled={retryMutation.isPending || regenerateMutation.isPending || highResolutionCandidateMutation.isPending || sessionActionMutation.isPending || sessionDownloadMutation.isPending}
                      morePending={(sessionActionMutation.isPending && sessionActionMutation.variables?.taskId === version.task_id) || (highResolutionCandidateMutation.isPending && highResolutionCandidateMutation.variables?.task.task_id === version.task_id)}
                      downloadPending={sessionDownloadMutation.isPending && sessionDownloadMutation.variables?.task.task_id === version.task_id}
                      regeneratePending={isRetrying || (regenerateMutation.isPending && regenerateMutation.variables?.task_id === version.task_id)}
                      regenerateQueued={version.status === "failed" && Boolean(queuedRetryId)}
                      onAdjustDescription={version.status === "failed" && promptField ? () => adjustSessionDescription(version) : undefined}
                      reasonId={`session-error-${version.task_id}`}
                      reasonExpanded={expandedFailureTaskId === version.task_id}
                      onToggleReason={version.status === "failed" ? () => setExpandedFailureTaskId((previous) => previous === version.task_id ? null : version.task_id) : undefined}
                      onDetails={() => setSessionImagePreview({ taskId: version.task_id, tasks: conversationVersions, initialDetailsOpen: true })}
                      onDelete={taskActions.onDelete}
                      onCancel={taskActions.cancelAction?.onCancel}
                      onDownload={mediaUrls.length ? (index) => sessionDownloadMutation.mutate({ task: version, url: mediaUrls[index] }) : undefined}
                      onRegenerate={version.status === "succeeded" ? () => {
                        highResolutionCandidateMutation.reset();
                        regenerateMutation.mutate(version);
                      } : version.status === "failed" ? () => retryMutation.mutate(version) : undefined}
                      onImageAction={images.length ? (action, position) => {
                        const imageIndex = imageOutputs[position]?.index;
                        if (imageIndex === undefined) return;
                        if (action === "highResolutionCandidate") {
                          if (!catalog) return;
                          regenerateMutation.reset();
                          highResolutionCandidateMutation.mutate({ task: version, imageIndex, catalog });
                          return;
                        }
                        const item = sessionImageItems.find((candidate) => candidate.taskId === version.task_id && candidate.imageIndex === imageIndex);
                        if (item) {
                          setSessionImagePreview({ taskId: version.task_id, itemKey: item.key, tasks: conversationVersions, initialAction: action });
                        }
                      } : undefined}
                    />
                  </div>
                  {version.status === "failed" ? (
                    <>
                      <p id={`session-error-${version.task_id}`} className="session-turn-failure-reason" hidden={expandedFailureTaskId !== version.task_id}
                        role="region" aria-label={t("create.failure.viewReason")} tabIndex={expandedFailureTaskId === version.task_id ? 0 : -1}>
                        {errorMessage(version, {
                          fallbackMessage: t("error.defaultFailure"),
                          providerRetryRecommendedMessage: t("error.providerRetryRecommended"),
                        }) ?? t("error.defaultFailure")}
                      </p>
                      {retryError ? <span className="session-turn-action-feedback" role="alert">{t("works.retryFailed", { message: retryError.message })}</span>
                        : queuedRetryId ? <span className="session-turn-action-feedback" role="status">{t("works.retryQueuedSticky")}</span> : null}
                    </>
                  ) : null}
                    {sessionActionMutation.variables?.taskId === version.task_id && sessionActionMutation.error ? (
                      <span className="session-turn-action-feedback" role="alert">{sessionActionMutation.error.message}</span>
                    ) : null}
                    {sessionDownloadMutation.variables?.task.task_id === version.task_id ? (
                      <span className="session-turn-action-feedback" role={sessionDownloadMutation.error ? "alert" : "status"}>
                        {t(sessionDownloadMutation.isPending ? "works.downloading" : sessionDownloadMutation.error ? "works.downloadFailed" : "works.downloadStarted")}
                      </span>
                    ) : null}
                    {[
                      { mutation: regenerateMutation, taskId: regenerateMutation.variables?.task_id, kind: "regenerate" },
                      { mutation: highResolutionCandidateMutation, taskId: highResolutionCandidateMutation.variables?.task.task_id, kind: "highResolutionCandidate" },
                    ].map(({ mutation, taskId, kind }) => taskId === version.task_id ? (
                      <span key={kind} className="session-turn-action-feedback" role={mutation.error ? "alert" : "status"}>
                        {mutation.error ? t(`works.${kind}Failed`, { message: mutation.error.message })
                          : t(`works.${kind}${mutation.isPending ? "Submitting" : "Queued"}`)}
                      </span>
                    ) : null)}
                  </div>
                </div>
              </article>
            );
          })}
        </section>
      ) : (
        <div className="session-welcome">
          <h1>{t("create.title")}</h1>
        </div>
      )}
      {!canCompose ? (
        sessionContextReady && !providerChoices.length ? <p className="composer text-sm text-[var(--c-text-secondary)]" role="alert">{t("create.noAvailable")}</p>
        : !sessionUnavailable ? <div className="composer" role="status" aria-label={t("common.loading")}>
          <div className="skeleton h-[90px] w-full rounded-[var(--radius-lg)]" />
        </div> : null
      ) : <form
        ref={formRef}
        className="composer"
        onSubmit={(event) => {
          event.preventDefault();
          if (canCompose && !submitMutation.isPending) submitMutation.mutate({ scope: composerDraft.scope, revision: composerDraft.draft.revision, prompt: promptValue, navigationRevision: openSessionRequestRef.current });
        }}
      >
        {openPopover ? (
          <div className="popover-backdrop" onClick={() => setOpenPopover(null)} />
        ) : null}

        <div className="composer-card">
          {canUploadInline ? (
            <input
              ref={inlineFileInputRef}
              type="file"
              accept="image/jpeg,image/png,image/webp"
              multiple={inlineMultiUpload}
              className="hidden"
              onChange={handleInlineFilePick}
            />
          ) : null}

          <div className="composer-body">
            {selectedSubjects.length > 0 || attachmentPreviews.length > 0 ? (
              <div className="composer-refs">
                {selectedSubjects.map((subject) => (
                  <SubjectRefChip
                    key={subject.subject_id}
                    subject={subject}
                    token={settings.gatewayToken}
                    removeLabel={t("create.removeRef")}
                    onRemove={() => toggleSubject(subject.subject_id)}
                  />
                ))}
                {attachmentPreviews.map((item) => (
                  <AttachmentChip
                    key={`${item.field ? fieldKey(item.field) : "img"}_${item.source}_${item.index}`}
                    file={item.file}
                    fileId={item.fileId}
                    token={settings.gatewayToken}
                    previewLabel={t("create.previewRef")}
                    removeLabel={t("create.removeRef")}
                    closeLabel={t("common.close")}
                    onRemove={() => removeInlineFile(item)}
                  />
                ))}
              </div>
            ) : null}

            {promptField ? (
              <>
                {versionEditBasePrompt !== null ? (
                  <div className="composer-base-prompt">
                    <div className="composer-base-prompt__content">
                      <span className="text-[var(--c-text-tertiary)]">
                        {locale === "zh-CN" ? "原始场景（保留）：" : "Original scene (preserved): "}
                      </span>
                      <span className="line-clamp-2 whitespace-pre-wrap">{versionEditBasePrompt}</span>
                    </div>
                    <button type="button" className="composer-base-prompt-remove" aria-label={t("create.removeRef")}
                      title={t("create.removeRef")} onClick={removeVersionEditBasePrompt}>
                      <X size={12} weight="regular" />
                    </button>
                  </div>
                ) : null}
                <textarea
                  ref={textareaRef}
                  className="composer-textarea"
                  rows={COMPOSER_PROMPT_MIN_ROWS}
                  value={versionEditBasePrompt !== null ? modificationInstruction : promptValue}
                  aria-label={t(versionEditBasePrompt !== null ? "works.editInstruction" : "create.field.prompt")}
                  onChange={(e) => {
                    if (versionEditBasePrompt !== null) setModificationInstruction(e.target.value);
                    else onFieldChanged(promptField, e.target.value);
                    autoResizeTextarea();
                  }}
                  onInput={autoResizeTextarea}
                />
              </>
            ) : (
              <div className="py-1 text-[13px] text-[var(--c-text-tertiary)]">{t("create.promptNotSupported")}</div>
            )}
          </div>

          <div className="composer-side">
            <button
              ref={addButtonRef}
              type="button"
              className={`composer-add ${openPopover === "add" ? "composer-add-open" : ""}`}
              onClick={() => setOpenPopover(openPopover === "add" ? null : "add")}
              aria-label={t("create.add.title")}
              aria-expanded={openPopover === "add"}
            >
              <Plus size={18} weight="light" />
            </button>
            <button
              ref={settingsButtonRef}
              type="button"
              className={`composer-mode ${openPopover === "settings" ? "composer-mode-open" : ""}`}
              onClick={() => setOpenPopover(openPopover === "settings" ? null : "settings")}
              aria-expanded={openPopover === "settings"}
              title={`${currentGenerationKind === "image" ? t("create.quickImage") : t("create.quickVideo")} · ${modelChipLabel} · ${formatChipLabel}`}
            >
              <span className="truncate">{modelChipLabel}</span>
              <CaretDown size={11} className="shrink-0" />
            </button>
            <button
              type="submit"
              className="composer-submit"
              disabled={submitMutation.isPending}
              aria-label={submitMutation.isPending ? t("create.submitting") : submitLabel}
              title={`${submitMutation.isPending ? t("create.submitting") : submitLabel} (${keyboardShortcutLabel})`}
            >
              {submitMutation.isPending ? (
                <CircleNotch size={16} className="animate-spin" />
              ) : (
                <ArrowRight size={17} weight="regular" />
              )}
            </button>
          </div>
        </div>

        {openPopover === "add"
          ? createPortal(
          <div
            ref={addPopoverRef}
            className="composer-popover"
            role="dialog"
            aria-label={t("create.add.title")}
          >
            {canUploadInline ? (
              <div className="composer-popover-section">
                <button
                  type="button"
                  className="composer-menu-item"
                  onClick={() => {
                    inlineFileInputRef.current?.click();
                    setOpenPopover(null);
                  }}
                >
                  <span className="composer-menu-item__content">
                    <UploadSimple size={15} />
                    <span>{t("create.add.upload")}</span>
                  </span>
                </button>
                <p className="composer-upload-help">{uploadHelp}</p>
              </div>
            ) : null}
            <div className="composer-popover-section">
              <p className="composer-popover-heading">
                <span>{t("create.add.subjects")}</span>
                <button
                  type="button"
                  className="min-h-11 border-0 bg-transparent px-1 text-xs text-[var(--c-accent-text)]"
                  onClick={() => navigate("/subjects")}
                >
                  {t("create.add.manageSubjects")}
                </button>
              </p>
              {(subjectsQuery.data?.length ?? 0) > 0 ? (
                <div className="composer-subject-grid">
                  {subjectsQuery.data?.map((subject) => {
                    const selected = selectedSubjectIds.includes(subject.subject_id);
                    const primary = subject.references.find((item) => item.is_primary) ?? subject.references[0];
                    return (
                      <button
                        key={subject.subject_id}
                        type="button"
                        className="composer-subject"
                        aria-pressed={selected}
                        onClick={() => toggleSubject(subject.subject_id)}
                        title={`${subject.name} · ${subjectKindLabel(subject, locale === "zh-CN")}`}
                      >
                        <span className={`composer-subject-thumb media-ring ${selected ? "media-ring-active" : ""}`}>
                          {primary ? (
                            <UploadedImage
                              fileId={primary.file_id}
                              token={settings.gatewayToken}
                              alt=""
                              className="h-full w-full object-cover"
                            />
                          ) : (
                            <span className="flex h-full w-full items-center justify-center text-[var(--c-text-tertiary)]">
                              <Shapes size={18} weight="light" />
                            </span>
                          )}
                          {selected ? (
                            <span className="asset-tile-check asset-tile-check-on !left-1 !top-1 !h-4 !w-4">
                              <Check size={9} weight="bold" />
                            </span>
                          ) : null}
                        </span>
                        <span className="composer-subject-name">{subject.name}</span>
                      </button>
                    );
                  })}
                </div>
              ) : (
                <button
                  type="button"
                  className="w-full rounded-[var(--radius-sm)] border border-dashed border-[var(--c-border-strong)] bg-transparent px-4 py-5 text-xs text-[var(--c-text-secondary)]"
                  onClick={() => navigate("/subjects")}
                >
                  {t("create.add.emptySubjects")}
                </button>
              )}
              <p className="m-0 mt-2.5 px-1 text-xs leading-5 text-[var(--c-text-tertiary)]">
                {subjectReferencesSupported
                  ? t("create.add.subjectsWithRefs")
                  : t("create.add.subjectsTextOnly")}
              </p>
            </div>
          </div>,
          document.body,
          )
          : null}

        {openPopover === "settings"
          ? createPortal(
          <div
            ref={settingsPopoverRef}
            className="composer-popover composer-popover-end"
            role="dialog"
            aria-label={t("create.quickType")}
          >
            <div className="composer-popover-section">
              <div className="segment-group w-full" role="group" aria-label={t("create.quickType")}>
                <button
                  type="button"
                  className={`segment-item flex-1 ${currentGenerationKind === "image" ? "segment-active" : ""}`}
                  aria-pressed={currentGenerationKind === "image"}
                  onClick={() => onGenerationKindChanged("image")}
                  disabled={!imageProviders.length}
                >
                  <ImageSquare size={14} />
                  {t("create.quickImage")}
                </button>
                <button
                  type="button"
                  className={`segment-item flex-1 ${currentGenerationKind === "video" ? "segment-active" : ""}`}
                  aria-pressed={currentGenerationKind === "video"}
                  onClick={() => onGenerationKindChanged("video")}
                  disabled={!videoProviders.length}
                >
                  <VideoCamera size={14} />
                  {t("create.quickVideo")}
                </button>
              </div>
            </div>

            {hasQuickParams ? (
              <div className="composer-popover-section flex flex-col gap-3.5">
                {!hideVideoRatioSelector &&
                Boolean(resolutionField && (ratioChoices.length > 0 || resolutionValue)) ? (
                  <div>
                    <p className="composer-popover-heading">{t("create.quickRatio")}</p>
                    <div className="composer-ratio-grid">
                      {(ratioChoices.length ? ratioChoices : [resolutionValue]).filter(Boolean).map((ratio) => (
                        <button
                          type="button"
                          key={`ratio_${ratio}`}
                          className={`composer-ratio-card ${currentRatioDisplay === ratio ? "composer-ratio-card-active" : ""}`}
                          aria-pressed={currentRatioDisplay === ratio}
                          onClick={() => onRatioChanged(ratio)}
                        >
                          <span className="composer-ratio-card__preview">
                            <span
                              className="composer-ratio-card__frame"
                              style={buildRatioPreviewStyle(ratio)}
                            />
                          </span>
                          <span className="composer-ratio-card__label">{ratio}</span>
                        </button>
                      ))}
                    </div>
                  </div>
                ) : null}

                {(usesTierPicker ? tierChoices.length > 0 : hasQuickSize) ? (
                  <div>
                    <p className="composer-popover-heading">
                      {currentGenerationKind === "image"
                        ? t("create.imageResolutionLabel")
                        : t("create.quickSize")}
                    </p>
                    <div className="composer-resolution-grid">
                      {usesTierPicker
                        ? tierChoices.map((tier) => (
                            <button
                              type="button"
                              key={tier}
                              className={`composer-resolution-card ${currentTierLabel === tier ? "composer-resolution-card-active" : ""}`}
                              aria-pressed={currentTierLabel === tier}
                              onClick={() => selectModelTier(tier)}
                            >
                              <span className="composer-resolution-card__label">{tier}</span>
                            </button>
                          ))
                        : (qualityField ? qualityChoices : sizeChoices).map((size) => {
                            const resolvedActive = qualityField ? qualityValue === size : currentSizeDisplay === size;
                            const label = qualityField
                              ? localizeDynamicField(qualityField, t).options.find((option) => option.value === size)?.label ?? size
                              : size;
                            return (
                              <button
                                type="button"
                                key={`size_${size}`}
                                className={`composer-resolution-card ${resolvedActive ? "composer-resolution-card-active" : ""}`}
                                aria-pressed={resolvedActive}
                                onClick={() => onSizeChanged(size)}
                              >
                                <span className="composer-resolution-card__label">{label}</span>
                              </button>
                            );
                          })}
                    </div>
                  </div>
                ) : null}

                {orientationField && orientationChoices.length > 0 ? (
                  <div>
                    <p className="composer-popover-heading">{t("create.quickOrientation")}</p>
                    <div className="composer-choice-grid">
                      {orientationChoices.map((option) => (
                        <button
                          type="button"
                          key={`o_${option.value}`}
                          className={`composer-choice-pill ${orientationValue === option.value ? "composer-choice-pill-active" : ""}`}
                          aria-pressed={orientationValue === option.value}
                          onClick={() => onOrientationChanged(option.value)}
                        >
                          <span className="composer-choice-pill__label">{option.label}</span>
                        </button>
                      ))}
                    </div>
                  </div>
                ) : null}

                {durationField && durationChoices.length > 0 ? (
                  <div>
                    <p className="composer-popover-heading">{t("create.quickDuration")}</p>
                    <div className="composer-choice-strip">
                      {durationChoices.map((seconds) => (
                        <button
                          type="button"
                          key={`d_${seconds}`}
                          className={`composer-choice-pill ${durationValue === String(seconds) ? "composer-choice-pill-active" : ""}`}
                          aria-pressed={durationValue === String(seconds)}
                          onClick={() => onFieldChanged(durationField!, String(seconds))}
                        >
                          <span className="composer-choice-pill__label">{seconds}s</span>
                        </button>
                      ))}
                    </div>
                  </div>
                ) : null}
              </div>
            ) : null}

            {usesOfficialGptImage25Parameters && (qualityField || backgroundField) ? (
              <div className="composer-popover-section">
                <p className="composer-popover-heading">{t("create.quickFormat")}</p>
                <div className="flex flex-col gap-2">
                  {qualityField ? (
                    <select
                      className="input-base py-1.5"
                      value={qualityValue}
                      aria-label={t("works.detail.quality")}
                      title={t("works.detail.quality")}
                      onChange={(event) => onFieldChanged(qualityField, event.target.value)}
                    >
                      {localizeDynamicField(qualityField, t).options.map((option) => (
                        <option key={option.value} value={option.value}>{option.label}</option>
                      ))}
                    </select>
                  ) : null}
                  {backgroundField ? (
                    <label className="flex cursor-pointer select-none items-center gap-2 px-1 text-xs text-[var(--c-text)]">
                      <input
                        type="checkbox"
                        className="accent-[var(--c-accent)]"
                        checked={backgroundValue === "transparent"}
                        onChange={(event) => {
                          const transparent = event.target.checked;
                          onFieldChanged(backgroundField, transparent ? "transparent" : "auto");
                          if (transparent && outputFormatField && outputFormatValue === "jpeg") {
                            onFieldChanged(outputFormatField, "png");
                          }
                        }}
                      />
                      <span>{t("create.transparentBackground")}</span>
                    </label>
                  ) : null}
                </div>
              </div>
            ) : null}

            {advancedFields.length > 0 ? (
              <div className="composer-popover-section">
                <button
                  type="button"
                  className="btn-secondary w-full"
                  onClick={() => {
                    setOpenPopover(null);
                    setShowAdvanced(true);
                  }}
                >
                  <Faders size={13} />
                  {t(selectedProvider?.type === "tuzi_veo" ? "create.videoMaterials" : "create.advancedLabel")}
                </button>
              </div>
            ) : null}
          </div>,
          document.body,
          )
          : null}

        {composerDraft.storageError ? <p className="composer-hint" role="alert">{t("create.draftStorageUnavailable")}</p> : null}
        {hint ? <p className="composer-hint" role={hintFeedback?.kind === "error" ? "alert" : "status"}>{hint}</p> : null}
      </form>}

      </div>

      {/* ── Advanced Panel (slide-up overlay) ────────── */}
      {showAdvanced && advancedFields.length > 0 ? (
        <dialog
          ref={advancedDialogRef}
          className="composer-advanced"
          aria-labelledby="composer-advanced-title"
          onClose={() => setShowAdvanced(false)}
          onClick={(event) => { if (event.target === event.currentTarget) setShowAdvanced(false); }}
        >
          <form noValidate onSubmit={(event) => { event.preventDefault(); if (canCompose && !submitMutation.isPending) submitMutation.mutate({ scope: composerDraft.scope, revision: composerDraft.draft.revision, prompt: promptValue, navigationRevision: openSessionRequestRef.current }); }}>
            <header className="composer-advanced-header">
              <h3 id="composer-advanced-title" className="m-0 text-heading">{t(selectedProvider?.type === "tuzi_veo" ? "create.videoMaterials" : "create.advancedLabel")}</h3>
              <button type="button" className="topbar-icon-btn" aria-label={t("common.close")} onClick={() => setShowAdvanced(false)}>
                <X size={20} />
              </button>
            </header>
            <div className="composer-advanced-body">
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                {advancedFields.map((field) =>
                  renderField(field, values, files, reusedFileIds, onFieldChanged, onFileFieldChanged, onReusedFileIdsChanged, t, maxUploadBytes, (message) => setHint(message), advancedDialogRef.current),
                )}
              </div>
              {selectedProvider?.type === "tuzi_veo" ? <p className="composer-upload-help">{uploadHelp}</p> : null}
              {hint ? <p role={hintFeedback?.kind === "error" ? "alert" : "status"} className="composer-hint">{hint}</p> : null}
            </div>
            <footer className="composer-advanced-footer">
              <button type="submit" className="btn-primary" disabled={!canCompose || submitMutation.isPending || !promptValue.trim()}>
                {t(submitMutation.isPending ? "create.submitting" : currentGenerationKind === "image" ? "create.generateImage" : "create.generateVideo")}
              </button>
            </footer>
          </form>
        </dialog>
      ) : null}

      {sessionImagePreview && sceneId ? (
        <WorkDetailOverlay
          tasks={sessionImagePreview.tasks}
          initialTaskId={sessionImagePreview.taskId}
          initialItemKey={sessionImagePreview.itemKey}
          initialAction={sessionImagePreview.initialAction}
          initialDetailsOpen={sessionImagePreview.initialDetailsOpen}
          onClose={closeSessionImagePreview}
        />
      ) : null}

    </div>
  );
}

function SubjectRefChip({
  subject,
  token,
  removeLabel,
  onRemove,
}: {
  subject: SubjectAsset;
  token: string;
  removeLabel: string;
  onRemove: () => void;
}) {
  const primary = subject.references.find((item) => item.is_primary) ?? subject.references[0];
  return (
    <span className="ref-chip" title={subject.name}>
      <span className="ref-chip-name">{subject.name}</span>
      {primary ? (
        <UploadedImage fileId={primary.file_id} token={token} alt="" className="ref-chip-thumb" />
      ) : null}
      <button type="button" className="ref-chip-remove" onClick={onRemove} aria-label={removeLabel}>
        <X size={10} weight="regular" />
      </button>
    </span>
  );
}

function DynamicInput(props: {
  field: ProviderOperationField;
  value: string;
  onValueChange: (value: string) => void;
  onFileChange: (files: File[]) => void;
  selectedFiles?: File[];
  reusedFileIds?: string[];
  onReusedFileIdsChange?: (fileIds: string[]) => void;
  placeholder?: string;
  maxUploadBytes: number;
  onUploadError: (message: string) => void;
  portalRoot?: HTMLElement | null;
}) {
  const { t } = useI18n();
  const gatewayToken = useAppSettingsStore((state) => state.gatewayToken);
  const { field, value, onValueChange, onFileChange, selectedFiles = [], reusedFileIds = [], onReusedFileIdsChange, placeholder, maxUploadBytes, onUploadError, portalRoot } = props;
  const resolvedPlaceholder = placeholder ?? field.placeholder ?? "";
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [isDragOver, setIsDragOver] = useState(false);

  if (field.input_type === "select") {
    return (
      <select value={value} required={field.required} onChange={(e) => onValueChange(e.target.value)} className="input-base">
        {(field.options ?? []).map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
      </select>
    );
  }
  if (field.input_type === "file" || field.input_type === "file_list") {
    const isMulti = field.input_type === "file_list";
    const hasFiles = selectedFiles.length > 0 || reusedFileIds.length > 0;
    const mergeFiles = (picked: File[]) => {
      if (!picked.length) return;
      if (!isValidImageBatch(picked, maxUploadBytes)) {
        onUploadError(t("create.uploadInvalid", { help: t("create.uploadHelp", { size: Number((maxUploadBytes / 1024 / 1024).toFixed(2)) }) }));
        return;
      }
      onFileChange(isMulti ? [...selectedFiles, ...picked] : [picked[0]]);
    };
    const removeReused = (index: number) => onReusedFileIdsChange?.(reusedFileIds.filter((_, i) => i !== index));
    const handleDragLeave = (e: DragEvent<HTMLDivElement>) => {
      e.preventDefault();
      e.stopPropagation();
      const next = e.relatedTarget as Node | null;
      if (!next || !e.currentTarget.contains(next)) setIsDragOver(false);
    };

    return (
      <div
        className={`min-w-0 rounded-lg transition-colors ${isDragOver ? "bg-accent-bg" : ""}`}
        onDragOver={(e) => { e.preventDefault(); e.stopPropagation(); if (!isDragOver) setIsDragOver(true); }}
        onDragEnter={(e) => { e.preventDefault(); e.stopPropagation(); if (!isDragOver) setIsDragOver(true); }}
        onDragLeave={handleDragLeave}
        onDrop={(e) => { e.preventDefault(); e.stopPropagation(); setIsDragOver(false); mergeFiles(Array.from(e.dataTransfer.files ?? [])); }}
      >
        <input ref={fileInputRef} className="hidden" type="file" accept="image/jpeg,image/png,image/webp" multiple={isMulti}
          onChange={(e: ChangeEvent<HTMLInputElement>) => { mergeFiles(Array.from(e.target.files ?? [])); e.currentTarget.value = ""; }} />
        <div className="mb-2 flex flex-wrap items-center gap-2">
          <button type="button" className="btn-secondary text-xs" onClick={() => fileInputRef.current?.click()}>
            <CloudArrowUp size={14} />
            {!hasFiles ? t("create.fileUploadImage") : isMulti ? t("create.fileAddImage") : t("create.fileReplaceImage")}
          </button>
          {hasFiles ? (
            <span className="text-xs text-[var(--c-text-tertiary)]">
              {reusedFileIds.length && !selectedFiles.length
                ? t("create.fileReusedCount", { count: reusedFileIds.length })
                : t("create.fileSelectedCount", { count: isMulti ? selectedFiles.length + reusedFileIds.length : 1 })}
            </span>
          ) : null}
        </div>
        {hasFiles ? (
          <div className="flex flex-wrap gap-2">
            {reusedFileIds.map((fileId, i) => (
              <AttachmentChip key={`${fileId}_${i}`} fileId={fileId} token={gatewayToken} portalRoot={portalRoot}
                previewLabel={t("create.previewRef")} removeLabel={t("create.fileRemove")} closeLabel={t("common.close")} onRemove={() => removeReused(i)} />
            ))}
            {selectedFiles.map((file, i) => (
              <AttachmentChip key={`${file.name}_${file.size}_${i}`} file={file} token={gatewayToken} portalRoot={portalRoot}
                previewLabel={t("create.previewRef")} removeLabel={t("create.fileRemove")} closeLabel={t("common.close")}
                onRemove={() => onFileChange(selectedFiles.filter((_, idx) => idx !== i))} />
            ))}
          </div>
        ) : null}
      </div>
    );
  }
  if (field.input_type === "number") {
    return (
      <input type="number" value={value} required={field.required} min={field.min ?? undefined} max={field.max ?? undefined} step={field.step ?? undefined}
        placeholder={resolvedPlaceholder} onChange={(e) => onValueChange(e.target.value)} className="input-base font-mono" />
    );
  }
  return <input type={field.input_type === "password" ? "password" : "text"} value={value} required={field.required} placeholder={resolvedPlaceholder}
    onChange={(e) => onValueChange(e.target.value)} className="input-base" />;
}

function isValidImageBatch(files: File[], maxBytes: number): boolean {
  return files.every((f) => ["image/jpeg", "image/png", "image/webp"].includes(f.type) && f.size > 0 && f.size <= maxBytes);
}

function RetryAlert({ className, message, retryLabel, onRetry }: { className: string; message: string; retryLabel: string; onRetry: () => void }) {
  return (
    <div className={className} role="alert">
      <span className="min-w-0 break-words">{message}</span>
      <button type="button" className="btn-secondary" onClick={onRetry}>{retryLabel}</button>
    </div>
  );
}

function findOptField(op: ProviderModelOperationInfo | null, ...keys: string[]) {
  return op?.fields.find((f) => f.target === "provider_options" && keys.includes(f.key)) ?? null;
}

function isImageProviderType(providerType: string): boolean {
  return providerType.toLowerCase().includes("image");
}

function pickProviderByKind(providers: ProviderInfo[], kind: "image" | "video", preferredId: string): ProviderInfo | null {
  const matches = listVisibleProvidersByKind(providers, kind);
  return matches.find((p) => p.id === preferredId) ?? matches[0] ?? null;
}

function listVisibleProvidersByKind(providers: ProviderInfo[], kind: "image" | "video"): ProviderInfo[] {
  return providers.filter((p) => (kind === "image" ? isImageProviderType(p.type) : !isImageProviderType(p.type)));
}

function getModelTierLabel(model: ProviderModelInfo, kind: "image" | "video"): string {
  const goalTier = model.routing_goal?.resolution_tier?.trim();
  if (goalTier) return goalTier.toUpperCase();
  const hay = `${model.name} ${model.display_name}`.toLowerCase();
  if (hay.includes("4k")) return "4K";
  if (kind === "image") return hay.includes("2k") ? "2K" : "1K";
  return hay.includes("1080p") ? "1080P" : "720P";
}

function buildRatioPreviewStyle(ratio: string): CSSProperties {
  const parsed = parseDimensionPair(ratio);
  if (!parsed || parsed.sep !== ":") return { width: "18px", height: "12px" };
  const scale = Math.min(28 / parsed.width, 14 / parsed.height);
  return { width: `${Math.max(8, Math.round(parsed.width * scale))}px`, height: `${Math.max(8, Math.round(parsed.height * scale))}px` };
}

interface ResolutionChoice { value: string; ratio: string; size: string; }
type OrientationMode = "landscape" | "portrait";

function buildResolutionChoices(field: ProviderOperationField | null, currentValue: string): ResolutionChoice[] {
  if (!field) return [];
  const values = (field.options ?? []).map((o) => o.value).filter(Boolean);
  if (!values.length && currentValue.trim()) values.push(currentValue.trim());
  return values.map((value) => ({ value, ...parseResolutionMeta(value) }));
}

function pickResolutionValue(field: ProviderOperationField, currentValue: string, matcher: { ratio?: string; size?: string }): string | null {
  const choices = buildResolutionChoices(field, currentValue);
  if (!choices.length) return null;
  const current = parseResolutionMeta(currentValue);
  const targetRatio = matcher.ratio ?? current.ratio;
  const targetSize = matcher.size ?? current.size;
  return (choices.find((i) => (!targetRatio || i.ratio === targetRatio) && (!targetSize || i.size === targetSize))
    ?? choices.find((i) => !targetRatio || i.ratio === targetRatio)
    ?? choices.find((i) => !targetSize || i.size === targetSize)
    ?? choices[0]).value;
}

function pickResolutionValueByOrientation(field: ProviderOperationField, currentValue: string, orientation: OrientationMode): string | null {
  const choices = buildResolutionChoices(field, currentValue);
  const oriented = choices.filter((item) => inferResolutionOrientation(item.value) === orientation);
  if (!oriented.length) return null;
  const current = parseResolutionMeta(currentValue);
  return (oriented.find((item) => !current.size || item.size === current.size) ?? oriented[0]).value;
}

function parseResolutionMeta(raw: string): { ratio: string; size: string } {
  const normalized = raw.trim().toLowerCase();
  if (!normalized) return { ratio: "", size: "" };
  const ratioMatch = normalized.match(/^(\d+)\s*:\s*(\d+)$/);
  if (ratioMatch) return { ratio: `${Number(ratioMatch[1])}:${Number(ratioMatch[2])}`, size: "" };
  const resMatch = normalized.match(/^(\d+)\s*x\s*(\d+)$/);
  if (resMatch) {
    const w = Number(resMatch[1]);
    const h = Number(resMatch[2]);
    if (Number.isFinite(w) && Number.isFinite(h) && w > 0 && h > 0) {
      const size = Math.max(w, h) >= 3840 || Math.min(w, h) >= 2160 ? "4K" : Math.max(w, h) >= 2560 || Math.min(w, h) >= 1440 ? "2K" : `${Math.min(w, h)}P`;
      return { ratio: normalizeAspectRatio(w, h), size };
    }
  }
  const sizeMatch = normalized.match(/^(\d+)\s*p$/);
  if (sizeMatch) return { ratio: "", size: `${Number(sizeMatch[1])}P` };
  return { ratio: raw.trim(), size: raw.trim() };
}

function inferResolutionOrientation(raw: string): OrientationMode | null {
  const parsed = parseDimensionPair(raw);
  if (!parsed || parsed.sep === "/" || parsed.width === parsed.height) return null;
  return parsed.width > parsed.height ? "landscape" : "portrait";
}

function normalizeAspectRatio(width: number, height: number): string {
  const target = width / height;
  const presets: Array<[string, number]> = [
    ["21:9", 21 / 9], ["16:9", 16 / 9], ["9:16", 9 / 16], ["4:3", 4 / 3], ["3:4", 3 / 4],
    ["1:1", 1], ["3:2", 3 / 2], ["2:3", 2 / 3], ["4:5", 4 / 5], ["5:4", 5 / 4],
  ];
  let best = presets[0];
  let diff = Math.abs(target - best[1]);
  for (let i = 1; i < presets.length; i += 1) {
    const curDiff = Math.abs(target - presets[i][1]);
    if (curDiff < diff) { diff = curDiff; best = presets[i]; }
  }
  if (diff <= 0.12) return best[0];
  const d = gcd(width, height);
  return `${Math.round(width / d)}:${Math.round(height / d)}`;
}

function renderField(
  field: ProviderOperationField, values: Record<string, string>, files: Record<string, File[]>, reusedFileIds: Record<string, string[]>,
  onFieldChanged: (field: ProviderOperationField, nextValue: string) => void, onFileChanged: (field: ProviderOperationField, nextFiles: File[]) => void,
  onReusedFileIdsChanged: (field: ProviderOperationField, nextFileIds: string[]) => void, t: ReturnType<typeof useI18n>["t"],
  maxUploadBytes: number, onUploadError: (message: string) => void, portalRoot?: HTMLElement | null,
) {
  const key = fieldKey(field);
  const localized = localizeDynamicField(field, t);
  const inputField = field.target === "provider_options" && field.key === "output_format" && values["provider_options:background"] === "transparent"
    ? { ...localized, options: localized.options.filter((o) => o.value !== "jpeg") }
    : localized;
  const Wrapper = field.input_type === "file" || field.input_type === "file_list" ? "div" : "label";
  return (
    <Wrapper key={key} className="flex min-w-0 flex-col gap-2">
      <span id={`composer-field-${field.key}`} className="text-label">{inputField.label}</span>
      <DynamicInput field={inputField} value={values[key] ?? ""} selectedFiles={files[key] ?? []} reusedFileIds={reusedFileIds[key] ?? []}
        onReusedFileIdsChange={(ids) => onReusedFileIdsChanged(field, ids)} onValueChange={(v) => onFieldChanged(field, v)}
        onFileChange={(f) => onFileChanged(field, f)} maxUploadBytes={maxUploadBytes} onUploadError={onUploadError} portalRoot={portalRoot} />
      {["end_frame_file_id", "input_reference_file_ids", "input_fidelity"].includes(field.key) ? <small className="text-xs text-[var(--c-text-secondary)]">{t(`create.help.${field.key}`)}</small> : null}
    </Wrapper>
  );
}

function findPrefField(op: ProviderModelOperationInfo, ...keys: string[]) {
  return op.fields.find((f) => keys.includes(f.key) && (f.target === "provider_options" || f.target === "request")) ?? null;
}

function applySettingDefaults(values: Record<string, string>, op: ProviderModelOperationInfo, settings: AppSettingsState, providerId: string): void {
  const defaults = resolveGenerationDefaults(settings, providerId);
  const setIfMissing = (field: ProviderOperationField | null, value: string | undefined, requireOptionMatch = false) => {
    if (!field || !value) return;
    if (requireOptionMatch && field.options.length && !field.options.some((o) => o.value === value)) return;
    const key = fieldKey(field);
    if (values[key] === undefined || (!requireOptionMatch && !values[key])) values[key] = value;
  };
  const formatField = findField(op, "output_format");
  if (formatField && values[fieldKey(formatField)] === undefined && defaults.defaultOutputFormat && formatField.options.some((o) => o.value === defaults.defaultOutputFormat)) {
    values[fieldKey(formatField)] = defaults.defaultOutputFormat;
  }
  setIfMissing(findField(op, "duration_sec"), String(defaults.defaultDurationSec));
  setIfMissing(findPrefField(op, "quality", "resolution_tier"), defaults.defaultQuality, true);
  const resolutionField = findField(op, "resolution");
  if (resolutionField && !values[fieldKey(resolutionField)]) {
    const matched = pickResolutionValue(resolutionField, "", { ratio: defaults.defaultRatio });
    if (matched) values[fieldKey(resolutionField)] = matched;
  }
  setIfMissing(findPrefField(op, "aspect_ratio"), defaults.defaultRatio);
}

function captureProviderDefaultsFromValues(
  settings: AppSettingsState, providerId: string, op: ProviderModelOperationInfo | null, values: Record<string, string>,
): ProviderGenerationDefaults {
  const fallback = resolveGenerationDefaults(settings, providerId);
  if (!op) return fallback;
  const val = (f: ProviderOperationField | null) => (f ? (values[fieldKey(f)] ?? "").trim() : "");
  const durNum = Number(val(findField(op, "duration_sec")));
  const resRatio = normalizeDefaultRatio(val(findField(op, "resolution")));
  const aspectRatio = normalizeDefaultRatio(val(findPrefField(op, "aspect_ratio")));
  const formatField = findField(op, "output_format");
  return {
    defaultRatio: aspectRatio ?? resRatio ?? fallback.defaultRatio,
    defaultDurationSec: Number.isFinite(durNum) && durNum > 0 ? durNum : fallback.defaultDurationSec,
    defaultQuality: val(findPrefField(op, "quality", "resolution_tier")) || fallback.defaultQuality,
    defaultOutputFormat: formatField ? values[fieldKey(formatField)] ?? fallback.defaultOutputFormat : fallback.defaultOutputFormat,
  };
}

function resolveGenerationDefaults(settings: AppSettingsState, providerId: string): ProviderGenerationDefaults {
  const pd = providerId ? settings.providerDefaults[providerId] : undefined;
  return {
    defaultRatio: pd?.defaultRatio ?? settings.defaultRatio,
    defaultDurationSec: pd?.defaultDurationSec ?? settings.defaultDurationSec,
    defaultQuality: pd?.defaultQuality ?? settings.defaultQuality,
    defaultOutputFormat: pd?.defaultOutputFormat,
  };
}

function normalizeDefaultRatio(raw: string): "16:9" | "9:16" | null {
  const norm = raw.trim().toLowerCase();
  if (!norm) return null;
  if (norm.includes("portrait") || norm.includes("vertical")) return "9:16";
  if (norm.includes("landscape") || norm.includes("horizontal")) return "16:9";
  const parsed = parseDimensionPair(norm);
  return parsed ? (parsed.width >= parsed.height ? "16:9" : "9:16") : null;
}

function applyDraft(values: Record<string, string>, operation: ProviderModelOperationInfo, draft: NonNullable<AppSettingsState["pendingReuseDraft"]>) {
  const reusedFileIds: Record<string, string[]> = {};
  const requestMap: Record<string, string | null> = {
    prompt: draft.prompt, negative_prompt: draft.negativePrompt,
    duration_sec: draft.durationSec != null ? String(draft.durationSec) : null,
    resolution: draft.resolution || null, fps: draft.fps != null ? String(draft.fps) : null, seed: draft.seed != null ? String(draft.seed) : null,
  };
  for (const field of operation.fields) {
    if (!isComposerField(field.target, field.key)) continue;
    const key = fieldKey(field);
    if (field.input_type === "file" || field.input_type === "file_list") {
      if (field.target === "provider_options") {
        const list = normalizeUnknownToStringList(draft.providerOptions[field.key]);
        const normalized = list.length && field.input_type === "file" ? [list[0]] : list;
        if (normalized.length) reusedFileIds[key] = normalized;
      }
      continue;
    }
    if (field.target === "request") {
      const mapped = requestMap[field.key];
      if (mapped != null) values[key] = mapped;
    } else if (draft.providerOptions[field.key] != null) {
      values[key] = valueToStoredString(draft.providerOptions[field.key]);
    }
  }
  return { reusedFileIds, reusedFileCount: Object.values(reusedFileIds).reduce((sum, ids) => sum + ids.length, 0) };
}

function normalizeUnknownToStringList(raw: unknown): string[] {
  let list: unknown = raw;
  if (typeof raw === "string") {
    const trimmed = raw.trim();
    if (!trimmed) return [];
    if (!trimmed.startsWith("[")) return [trimmed];
    try { list = JSON.parse(trimmed); } catch { return []; }
  }
  return Array.isArray(list) ? list.filter((i): i is string => typeof i === "string" && i.trim().length > 0).map((i) => i.trim()) : [];
}

function extractDraftImageSourceFileIds(providerOptions: Record<string, unknown>): string[] {
  return normalizeUnknownToStringList(providerOptions.image_file_ids ?? providerOptions.input_reference_file_ids);
}

function pickDefaultOperation(model: ProviderModelInfo | null): ProviderModelOperationInfo | null {
  return model?.operations.find((op) => op.is_default) ?? model?.operations[0] ?? null;
}

function sceneReferences(subject: SubjectAsset) {
  return [...subject.references].sort((a, b) => Number(b.is_primary) - Number(a.is_primary)).slice(0, 3);
}

function buildPromptWithSubjects(scenePrompt: string, subjects: SubjectAsset[]): string {
  const instructions = subjects.map((s) => {
    const details = [s.description.trim(), ...s.fixed_traits].filter(Boolean).join("; ");
    return `- ${s.name} (${s.kind}): ${details || "preserve the supplied reference identity"}`;
  });
  return [
    "Keep the following recurring subjects visually consistent with their supplied references:",
    ...instructions,
    "Do not transfer identity traits, clothing, colors, or distinctive details between subjects.",
    "Scene request:",
    scenePrompt.trim(),
  ].filter(Boolean).join("\n");
}

function buildSubjectReferencePrompt(subject: SubjectAsset, role: string): string {
  const identity = [subject.description, ...subject.fixed_traits].filter(Boolean).join("; ");
  const roleMap: Record<string, string> = {
    anchor: "Create a clean, distinctive identity anchor on a plain neutral background, front three-quarter view, full body visible, no text, no character sheet.",
    front: "Create a clean front-view full-body reference on a plain neutral background. Preserve the supplied identity exactly.",
    threeQuarter: "Create a clean three-quarter full-body reference on a plain neutral background. Preserve the supplied identity exactly.",
    side: "Create a clean side-profile full-body reference on a plain neutral background. Preserve the supplied identity exactly.",
    expression: "Create a close-up expression reference with neutral, happy, surprised, and concerned expressions. Preserve the supplied identity exactly.",
  };
  return [
    `Subject: ${subject.name} (${subject.kind}).`,
    identity ? `Stable identity traits: ${identity}.` : "Design a recognizable, repeatable visual identity.",
    roleMap[role] ?? roleMap.anchor,
    "Use simple even lighting and avoid props or scenery that obscure the subject.",
  ].join("\n");
}

function subjectKindLabel(subject: SubjectAsset, isZh: boolean): string {
  return subject.kind === "character" ? (isZh ? "人物" : "Character") : subject.kind === "object" ? (isZh ? "物品" : "Object") : (isZh ? "场景" : "Location");
}
