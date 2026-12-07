import { useEffect, useMemo, useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { ArrowCounterClockwise, Trash } from "@phosphor-icons/react";
import { fetchTaskCostSummary } from "../api";
import { useI18n } from "../i18n";
import { PERSISTED_DEFAULTS, useAppSettingsStore, type LanguagePreference } from "../state";
import { clearComposerDrafts } from "../composerDrafts";
import { clearUploadedImageCache } from "../components/UploadedImage";
import { FIELD_STORAGE_PREFIX, SESSION_STORAGE_KEY, formatCostAmount } from "../utils";
import type { ProviderInfo, RetryMode } from "../types";

interface Props {
  providers: ProviderInfo[] | undefined;
}

const SETTINGS_STORE_KEY = "scenewords_gateway_settings_v1";
const SCENEWORDS_CACHE_PREFIX = "scenewords_";

export function SettingsPage({ providers }: Props) {
  const { locale, t } = useI18n();
  const isZh = locale === "zh-CN";
  const settings = useAppSettingsStore();
  const [hint, setHint] = useState("");
  const [showGatewayToken, setShowGatewayToken] = useState(false);
  const [cacheRevision, setCacheRevision] = useState(0);
  const [confirmRestore, setConfirmRestore] = useState(false);
  const costSummaryQuery = useQuery({
    queryKey: ["task-cost-summary", settings.gatewayToken],
    queryFn: () => fetchTaskCostSummary(settings.gatewayToken),
    staleTime: 30_000,
  });

  useEffect(() => {
    if (providers === undefined) return;
    const isImage = (p: ProviderInfo) => p.type.toLowerCase().includes("image");
    const next: Partial<{ defaultImageProvider: string; defaultVideoProvider: string }> = {};
    if (settings.defaultImageProvider && !providers.some((p) => isImage(p) && p.id === settings.defaultImageProvider)) next.defaultImageProvider = "";
    if (settings.defaultVideoProvider && !providers.some((p) => !isImage(p) && p.id === settings.defaultVideoProvider)) next.defaultVideoProvider = "";
    if (next.defaultImageProvider !== undefined || next.defaultVideoProvider !== undefined) settings.setSettings(next);
  }, [providers, settings.defaultImageProvider, settings.defaultVideoProvider, settings.setSettings]);

  const cacheStats = useMemo(() => collectSceneWordsCacheStats(), [cacheRevision]);

  const handleRestoreDefaults = () => {
    if (!confirmRestore) { setConfirmRestore(true); return; }
    setConfirmRestore(false);
    const { gatewayToken: _, ...resetDefaults } = PERSISTED_DEFAULTS;
    settings.setSettings(resetDefaults);
    setHint(isZh ? "已恢复默认设置（Token 保留）。" : "Defaults restored (token kept).");
  };

  const clearLocalCache = async () => {
    if (!window.confirm(t("settings.clearLocalCacheConfirm"))) return;
    try {
      await clearComposerDrafts();
      clearUploadedImageCache();
      clearSceneWordsCache();
      setCacheRevision((c) => c + 1);
      setHint(t("settings.clearedLocalCache"));
    } catch {
      setHint(t("settings.clearLocalCacheFailed"));
    }
  };

  const costCurrency = costSummaryQuery.data?.currency || settings.currency;
  const costLocale = isZh ? "zh-CN" : "en-US";
  const languages: Array<{ value: LanguagePreference; label: string }> = [
    { value: "system", label: t("settings.languageSystem") },
    { value: "zh-CN", label: t("settings.languageZhCN") },
    { value: "en", label: t("settings.languageEn") },
  ];

  return (
    <div className="mx-auto flex w-full min-w-0 max-w-4xl flex-col gap-6">
      <header className="page-header mb-0"><h1 className="page-title">{t("settings.title")}</h1></header>

      <section aria-labelledby="settings-costs-title" className="card grid min-w-0 gap-4 sm:grid-cols-[auto_minmax(0,1fr)_minmax(0,1fr)] sm:items-center">
        <h2 id="settings-costs-title" className="m-0 text-heading">{t("settings.costs")}</h2>
        <div className="flex min-w-0 flex-col gap-1 break-words">
          <span className="text-label">{t("works.totalCharged")}</span>
          <strong className="text-xl font-semibold tabular-nums text-[var(--c-text)]">
            {costSummaryQuery.data ? formatCostAmount(costSummaryQuery.data.charged_cost_total, costCurrency, costLocale) : "—"}
          </strong>
        </div>
        <div className="flex min-w-0 flex-col gap-1 break-words">
          <span className="text-label">{t("works.pendingEstimated")}</span>
          <strong className="text-xl font-semibold tabular-nums text-[var(--c-text-secondary)]">
            {costSummaryQuery.data ? formatCostAmount(costSummaryQuery.data.pending_estimated_cost_total, costCurrency, costLocale) : "—"}{" "}
            <span className="text-xs font-normal">{t("works.estimatedSuffix")}</span>
          </strong>
        </div>
        {costSummaryQuery.isError ? (
          <div className="flex flex-wrap items-center gap-2 sm:col-span-3" role="alert">
            <span>{costSummaryQuery.error.message}</span>
            <button type="button" className="btn-secondary" onClick={() => void costSummaryQuery.refetch()}>{t("create.failure.retry")}</button>
          </div>
        ) : null}
      </section>

      <div className="flex flex-wrap items-center justify-end gap-3">
        <div className="flex flex-wrap items-center gap-2">
          {confirmRestore ? (
            <>
              <button type="button" onClick={handleRestoreDefaults} className="btn-danger text-xs">{isZh ? "确认恢复默认设置" : "Confirm restore defaults"}</button>
              <button type="button" onClick={() => setConfirmRestore(false)} className="btn-ghost text-xs">{t("common.close")}</button>
            </>
          ) : (
            <button type="button" onClick={handleRestoreDefaults} className="btn-ghost text-xs">
              <ArrowCounterClockwise size={13} />{isZh ? "恢复默认" : "Restore defaults"}
            </button>
          )}
        </div>
      </div>

      <section className="flex flex-col gap-4">
        <div className="flex min-w-0 flex-col gap-4">
          <section id="settings_language_gateway" aria-labelledby="settings-language-title" className="card min-w-0">
            <h2 id="settings-language-title" className="m-0 text-heading">{isZh ? "语言与网关" : "Language & Gateway"}</h2>
            <div className="mt-3 flex flex-col gap-3">
              <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl bg-surface-raised px-3 py-2">
                <span className="text-sm font-medium text-[var(--c-text)]">{t("settings.language")}</span>
                <div className="segment-group min-w-0 flex-wrap" role="group" aria-label={t("settings.language")}>
                  {languages.map((opt) => (
                    <button type="button" key={opt.value} onClick={() => settings.setSettings({ language: opt.value })} aria-pressed={settings.language === opt.value}
                      className={`segment-item ${settings.language === opt.value ? "segment-active" : ""}`}>{opt.label}</button>
                  ))}
                </div>
              </div>

              <div className="rounded-xl bg-surface-raised p-4">
                <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2">
                  <label htmlFor="settings-gateway-token" className="text-label">Gateway · Bearer Token</label>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className={`rounded-full px-2.5 py-1 text-xs font-semibold ${settings.gatewayToken.trim() ? "bg-success-bg text-success-text" : "bg-[var(--c-surface-inset)] text-[var(--c-text-secondary)]"}`}>
                      {settings.gatewayToken.trim() ? (isZh ? "已配置" : "Configured") : (isZh ? "未配置" : "Not Set")}
                    </span>
                    <button type="button" aria-controls="settings-gateway-token" aria-pressed={showGatewayToken}
                      aria-label={showGatewayToken ? (isZh ? "隐藏网关 Token" : "Hide gateway token") : (isZh ? "显示网关 Token" : "Show gateway token")}
                      onClick={() => setShowGatewayToken((c) => !c)}
                      className="min-h-11 min-w-11 rounded-full bg-[var(--c-surface-inset)] px-2.5 py-1 text-xs font-semibold text-[var(--c-text-secondary)] transition-colors hover:bg-[var(--c-border)]">
                      {showGatewayToken ? (isZh ? "隐藏" : "Hide") : (isZh ? "显示" : "Show")}
                    </button>
                  </div>
                </div>
                <input id="settings-gateway-token" type={showGatewayToken ? "text" : "password"} value={settings.gatewayToken}
                  onChange={(e) => settings.setSettings({ gatewayToken: e.target.value })} placeholder={t("settings.gatewayTokenPlaceholder")} className="input-base" />
              </div>
            </div>
          </section>

          <details className="card">
            <summary className="cursor-pointer text-sm font-semibold text-[var(--c-text-secondary)]">{isZh ? "高级偏好（重试）" : "Advanced Preferences (Retry)"}</summary>
            <div className="mt-3 grid gap-3 sm:grid-cols-2">
              <SettingField label={t("settings.retryDefault")}>
                <select value={settings.retryModeDefault} onChange={(e) => settings.setSettings({ retryModeDefault: e.target.value as RetryMode })} className="input-base w-full">
                  <option value="same_seed">{t("settings.sameSeed")}</option>
                  <option value="new_seed">{t("settings.newSeed")}</option>
                </select>
              </SettingField>
              <SettingField label={t("settings.currency")}>
                <input value={settings.currency} onChange={(e) => settings.setSettings({ currency: e.target.value })} className="input-base w-full" />
              </SettingField>
            </div>
            <div className="mt-3">
              <ToggleRow label={t("settings.showBothRetryActions")} checked={settings.showBothRetryActions} onChange={(checked) => settings.setSettings({ showBothRetryActions: checked })} isZh={isZh} />
            </div>
          </details>
        </div>

        <section id="settings_privacy_storage" aria-labelledby="settings-privacy-title" className="card min-w-0">
          <h2 id="settings-privacy-title" className="m-0 text-heading">{t("settings.privacyStorage")}</h2>
          <div className="mt-3 flex flex-col gap-2">
            <ToggleRow label={t("settings.restoreLastSession")} checked={settings.restoreLastSession} onChange={(checked) => settings.setSettings({ restoreLastSession: checked })} isZh={isZh} />
            <ToggleRow label={t("settings.savePromptHistory")} checked={settings.savePromptHistory} onChange={(checked) => settings.setSettings({ savePromptHistory: checked })} isZh={isZh} />

            <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl bg-surface-raised px-3 py-2">
              <label htmlFor="settings-history-retention" className="text-sm font-medium text-[var(--c-text)]">{t("settings.historyRetentionDays")}</label>
              <input id="settings-history-retention" type="number" min={1} step={1} value={settings.historyRetentionDays}
                onChange={(e) => settings.setSettings({ historyRetentionDays: Number(e.target.value) || 90 })} className="input-base w-20 text-right" />
            </div>

            <div className="rounded-xl border border-border bg-warning-bg p-3">
              <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                <span className="text-sm font-semibold text-warning-text">{isZh ? "本地缓存摘要" : "Local Cache Summary"}</span>
              </div>
              <p className="m-0 text-xs text-warning-text">{isZh ? "缓存键数量" : "Cache keys"}: {cacheStats.keyCount}</p>
              <p className="mb-0 mt-0.5 text-xs text-warning-text">{isZh ? "缓存占用" : "Cache size"}: {formatBytes(cacheStats.sizeBytes)}</p>
              <button type="button" onClick={clearLocalCache} className="btn-danger mt-2 text-xs"><Trash size={13} />{t("settings.clearLocalCache")}</button>
            </div>
          </div>
        </section>
      </section>

      {hint ? <p role="status" className="m-0 text-xs text-[var(--c-text-secondary)]">{hint}</p> : null}
    </div>
  );
}

function SettingField({ label, children }: { label: string; children: ReactNode }) {
  return <label className="min-w-0"><span className="text-label mb-1.5 block">{label}</span>{children}</label>;
}

function ToggleRow({ label, checked, onChange, isZh }: { label: string; checked: boolean; onChange: (checked: boolean) => void; isZh: boolean }) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl bg-surface-raised px-4 py-3">
      <span className="text-sm text-[var(--c-text)]">{label}</span>
      <button type="button" role="switch" aria-label={label} aria-checked={checked} onClick={() => onChange(!checked)}
        className={`min-h-11 min-w-11 rounded-full px-3 py-1 text-xs font-semibold transition-all duration-200 ${
          checked ? "bg-success-bg text-success-text hover:opacity-80" : "bg-[var(--c-surface-inset)] text-[var(--c-text-secondary)] hover:bg-[var(--c-border)]"
        }`}>
        {checked ? (isZh ? "开启" : "On") : (isZh ? "关闭" : "Off")}
      </button>
    </div>
  );
}

function collectSceneWordsCacheStats(): { keyCount: number; sizeBytes: number } {
  let keyCount = 0;
  let sizeBytes = 0;
  for (let i = 0; i < localStorage.length; i += 1) {
    const key = localStorage.key(i);
    if (key && key.startsWith(SCENEWORDS_CACHE_PREFIX) && key !== SETTINGS_STORE_KEY) {
      keyCount += 1;
      sizeBytes += key.length + (localStorage.getItem(key) ?? "").length;
    }
  }
  return { keyCount, sizeBytes };
}

function clearSceneWordsCache(): void {
  const remove: string[] = [];
  for (let i = 0; i < localStorage.length; i += 1) {
    const key = localStorage.key(i);
    if (!key) continue;
    if (key.startsWith(FIELD_STORAGE_PREFIX) || key === SESSION_STORAGE_KEY || (key.startsWith(SCENEWORDS_CACHE_PREFIX) && key !== SETTINGS_STORE_KEY)) {
      remove.push(key);
    }
  }
  remove.forEach((key) => localStorage.removeItem(key));
}

function formatBytes(value: number): string {
  if (!Number.isFinite(value) || value <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let size = value;
  let idx = 0;
  while (size >= 1024 && idx < units.length - 1) { size /= 1024; idx += 1; }
  return `${size.toFixed(size >= 10 || idx === 0 ? 0 : 1)} ${units[idx]}`;
}
