import { create } from "zustand";
import { persist } from "zustand/middleware";
import type { RetryMode } from "./types";
import { sanitizeComposerOptions } from "./composerOptions";

export type LanguagePreference = "system" | "zh-CN" | "en";

export interface ProviderGenerationDefaults {
  defaultRatio: "16:9" | "9:16";
  defaultDurationSec: number;
  defaultQuality: string;
  defaultOutputFormat?: string;
}

export interface CreateDraft {
  provider: string;
  model: string;
  operation: string;
  prompt: string;
  negativePrompt: string;
  durationSec: number | null;
  resolution: string;
  fps: number | null;
  seed: number | null;
  providerOptions: Record<string, unknown>;
  sceneId: string | null;
  generationId: string | null;
  parentVersionId: string | null;
  subjectIds?: string[];
  editBaseFileId?: string | null;
  modificationInstruction?: string;
}

export const PERSISTED_DEFAULTS = {
  gatewayToken: "",
  defaultImageProvider: "",
  defaultVideoProvider: "",
  defaultRatio: "16:9" as "16:9" | "9:16",
  defaultDurationSec: 8,
  defaultQuality: "standard",
  restoreLastSession: true,
  retryModeDefault: "same_seed" as RetryMode,
  showBothRetryActions: true,
  currency: "USD",
  savePromptHistory: true,
  historyRetentionDays: 90,
  providerDefaults: {} as Record<string, ProviderGenerationDefaults>,
  language: "system" as LanguagePreference,
  theme: "system" as "light" | "dark" | "system",
};

export interface AppSettingsState {
  gatewayToken: string;
  defaultImageProvider: string;
  defaultVideoProvider: string;
  defaultRatio: "16:9" | "9:16";
  defaultDurationSec: number;
  defaultQuality: string;
  restoreLastSession: boolean;
  retryModeDefault: RetryMode;
  showBothRetryActions: boolean;
  currency: string;
  savePromptHistory: boolean;
  historyRetentionDays: number;
  providerDefaults: Record<string, ProviderGenerationDefaults>;
  language: LanguagePreference;
  theme: "light" | "dark" | "system";
  pendingReuseDraft: CreateDraft | null;
  pendingReuseLoading: boolean;
  pendingReuseError: string | null;
  reuseRevision: number;
  setSettings: (partial: Partial<AppSettingsState>) => void;
  setPendingReuseDraft: (draft: CreateDraft | null) => void;
  setPendingReuseLoading: (loading: boolean) => void;
  setPendingReuseError: (error: string | null) => void;
}

const LEGACY_KEYS = [
  "notifyOnSuccess", "notifyOnFailure", "notifySound", "notifyBadge", "costMode",
  "showEstimatedCostPreSubmit", "showActualCostPostDone", "pricingVersion",
  "defaultNegativePrompt", "pendingReuseDraft",
];

function stripLegacyNotificationSettings(state: Record<string, unknown>): Record<string, unknown> {
  const rest = { ...state };
  for (const key of LEGACY_KEYS) delete rest[key];
  if (rest.providerDefaults && typeof rest.providerDefaults === "object") {
    rest.providerDefaults = Object.fromEntries(
      Object.entries(rest.providerDefaults).map(([id, value]) => {
        const { defaultNegativePrompt: _, ...defaults } = value as Record<string, unknown>;
        return [id, defaults];
      }),
    );
  }
  return rest;
}

export function isDarkTheme(theme: AppSettingsState["theme"]): boolean {
  return theme === "dark" || (theme === "system" && typeof window !== "undefined" && window.matchMedia("(prefers-color-scheme: dark)").matches);
}

export const useAppSettingsStore = create<AppSettingsState>()(
  persist(
    (set) => ({
      ...PERSISTED_DEFAULTS,
      pendingReuseDraft: null,
      pendingReuseLoading: false,
      pendingReuseError: null,
      reuseRevision: 0,
      setSettings: (partial) =>
        set((state) => ({
          ...state,
          ...partial,
          ...(partial.gatewayToken !== undefined && partial.gatewayToken !== state.gatewayToken
            ? { reuseRevision: state.reuseRevision + 1, pendingReuseDraft: null, pendingReuseLoading: false, pendingReuseError: null }
            : {}),
        })),
      setPendingReuseDraft: (draft) => set(() => ({
        pendingReuseDraft: draft
          ? { ...draft, negativePrompt: "", fps: null, seed: null, providerOptions: sanitizeComposerOptions(draft.providerOptions) }
          : null,
      })),
      setPendingReuseLoading: (loading) => set((state) => ({ pendingReuseLoading: loading, reuseRevision: state.reuseRevision + 1 })),
      setPendingReuseError: (error) => set(() => ({ pendingReuseError: error })),
    }),
    {
      name: "scenewords_gateway_settings_v1",
      version: 4,
      migrate: (persisted) =>
        persisted && typeof persisted === "object"
          ? (stripLegacyNotificationSettings(persisted as Record<string, unknown>) as unknown as AppSettingsState)
          : (persisted as unknown as AppSettingsState),
      partialize: (state) =>
        Object.fromEntries(Object.keys(PERSISTED_DEFAULTS).map((k) => [k, state[k as keyof typeof PERSISTED_DEFAULTS]])) as unknown as AppSettingsState,
    },
  ),
);
