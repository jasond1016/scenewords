import { ImageSquare } from "@phosphor-icons/react";
import { useI18n } from "../i18n";

export function EmptyStateWorks({ filtered, onAction }: { filtered: boolean; onAction: () => void }) {
  const { t } = useI18n();
  return (
    <div className="flex min-w-0 flex-col items-center justify-center gap-4 py-16 text-center" role="status">
      <div className="flex h-16 w-16 items-center justify-center rounded-2xl bg-[var(--c-surface-inset)] shadow-[var(--shadow-xs)]">
        <ImageSquare size={28} weight="regular" aria-hidden="true" className="text-[var(--c-text-tertiary)]" />
      </div>
      <p className="m-0 text-sm font-semibold text-[var(--c-text)]">
        {t(filtered ? "works.assetEmpty" : "works.emptyTitle")}
      </p>
      <button type="button" className="btn-secondary" onClick={onAction}>
        {t(filtered ? "works.clearFilters" : "nav.create")}
      </button>
    </div>
  );
}
