import { createContext, useContext, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { NavLink, useLocation, useNavigate } from "react-router-dom";
import { ArrowLeft, DotsThree } from "@phosphor-icons/react";
import { useI18n } from "../i18n";
import { isDarkTheme, useAppSettingsStore } from "../state";

const HeaderSlotContext = createContext<{ header: HTMLElement | null; mobileMenu: HTMLElement | null }>({
  header: null, mobileMenu: null,
});

export const HeaderSlotProvider = HeaderSlotContext.Provider;

/** Renders its children into the right side of the standard top bar. */
export function HeaderActions({ children, mobileMenu = false }: { children: ReactNode; mobileMenu?: boolean }) {
  const slots = useContext(HeaderSlotContext);
  const slot = mobileMenu ? slots.mobileMenu ?? slots.header : slots.header;
  return slot ? createPortal(mobileMenu ? <div className="app-topbar-menu-action">{children}</div> : children, slot) : null;
}

function PrimaryNavigation({ sidebarVisible = false, inProgressCount = 0, returnSessionId }: {
  sidebarVisible?: boolean; inProgressCount?: number; returnSessionId?: string;
}) {
  const { t } = useI18n();
  const location = useLocation();
  const navRef = useRef<HTMLElement | null>(null);
  const [fits, setFits] = useState(false);
  const visible = fits && !sidebarVisible;
  const state = returnSessionId === undefined ? location.state : returnSessionId ? { returnSessionId } : null;

  useLayoutEffect(() => {
    const nav = navRef.current;
    const header = nav?.closest<HTMLElement>(".topbar-inner");
    const leading = header?.querySelector<HTMLElement>(".app-topbar-leading");
    const trailing = header?.querySelector<HTMLElement>(".app-topbar-trailing");
    if (!nav || !header || !leading || !trailing) return;
    const measure = () => {
      const b = header.getBoundingClientRect();
      const center = (b.left + b.right) / 2;
      const gap = parseFloat(getComputedStyle(header).columnGap);
      const avail = 2 * Math.min(center - leading.getBoundingClientRect().right - gap, trailing.getBoundingClientRect().left - center - gap);
      setFits(nav.getClientRects().length > 0 && nav.getBoundingClientRect().width <= avail);
    };
    const observer = new ResizeObserver(measure);
    for (const el of [header, nav, leading, trailing]) observer.observe(el);
    measure();
    return () => observer.disconnect();
  }, []);

  return (
    <nav ref={navRef} className="topbar-nav" data-visible={visible} aria-hidden={!visible} aria-label={t("nav.primary")}>
      {[
        { to: "/create", label: t("nav.create") },
        { to: "/works", label: t("nav.works") },
        { to: "/subjects", label: t("nav.subjects") },
      ].map((item) => (
        <NavLink key={item.to} to={item.to} state={state} tabIndex={visible ? 0 : -1} className="topbar-nav-link">
          {item.label}
          {item.to === "/works" && !location.pathname.startsWith("/works") && inProgressCount > 0 ? (
            <span className="topbar-queue-dot tabular-nums">{inProgressCount}</span>
          ) : null}
        </NavLink>
      ))}
    </nav>
  );
}

function TopBarOverflowMenu({ mode, navState, anchorClassName, onMenuSlotChange }: {
  mode: "menu" | "dialog"; navState: unknown; anchorClassName?: string; onMenuSlotChange?: (el: HTMLDivElement | null) => void;
}) {
  const { t } = useI18n();
  const navigate = useNavigate();
  const theme = useAppSettingsStore((s) => s.theme);
  const setSettings = useAppSettingsStore((s) => s.setSettings);
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement | null>(null);
  const isDark = isDarkTheme(theme);

  useEffect(() => {
    if (!open) return;
    if (mode === "dialog") ref.current?.querySelector<HTMLElement>(".menu-popover button")?.focus();
    const onPointer = (e: PointerEvent) => { if (!ref.current?.contains(e.target as Node)) setOpen(false); };
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      if (mode === "dialog") e.preventDefault();
      setOpen(false);
      if (mode === "dialog") ref.current?.querySelector<HTMLButtonElement>(":scope > button")?.focus();
    };
    document.addEventListener("pointerdown", onPointer);
    document.addEventListener("keydown", onKey);
    return () => { document.removeEventListener("pointerdown", onPointer); document.removeEventListener("keydown", onKey); };
  }, [open, mode]);

  const itemRole = mode === "menu" ? "menuitem" : undefined;
  return (
    <div className={`dropdown-anchor ${anchorClassName ?? ""}`.trim()} ref={ref}>
      <button type="button" className="topbar-icon-btn" aria-label={t("create.header.more")} aria-haspopup={mode} aria-expanded={open}
        onClick={() => setOpen((v) => !v)}>
        <DotsThree size={20} weight="regular" />
      </button>
      {open ? (
        <div
          className="menu-popover"
          role={mode}
          aria-label={mode === "dialog" ? t("create.header.more") : undefined}
          onClick={mode === "menu" ? (e) => {
            if (e.target instanceof Element && e.target.closest(".app-topbar-menu-action button")) setOpen(false);
          } : undefined}
        >
          {onMenuSlotChange ? <><div className="app-topbar-menu-actions" ref={onMenuSlotChange} /><div className="menu-divider app-topbar-action-divider" /></> : null}
          <button type="button" role={itemRole} className="menu-item" onClick={() => { setOpen(false); navigate("/settings", { state: navState }); }}>
            <span className="menu-item-label">{t("nav.settings")}</span>
          </button>
          {mode === "dialog" ? (
            <details className="conversation-help">
              <summary>{t("create.sessions.helpTitle")}</summary>
              <p>{t("create.sessions.helpBody")}</p>
            </details>
          ) : null}
          <div className="menu-divider" />
          <button type="button" role={itemRole} className="menu-item"
            onClick={() => { setSettings({ theme: isDark ? "light" : "dark" }); setOpen(false); }}>
            <span className="menu-item-label">{isDark ? t("create.header.lightMode") : t("create.header.darkMode")}</span>
          </button>
        </div>
      ) : null}
    </div>
  );
}

export function AppTopBar({ inProgressCount, onSlotChange, onMenuSlotChange }: {
  inProgressCount: number; onSlotChange: (el: HTMLDivElement | null) => void; onMenuSlotChange: (el: HTMLDivElement | null) => void;
}) {
  const { t } = useI18n();
  const location = useLocation();
  const navigate = useNavigate();
  const returnSessionId = (location.state as { returnSessionId?: string } | null)?.returnSessionId;

  return (
    <header className="topbar">
      <div className="topbar-inner">
        <div className="app-topbar-leading">
          <button type="button" className="topbar-icon-btn app-topbar-back" aria-label={t("create.header.backToSession")}
            onClick={() => navigate("/create", { state: returnSessionId ? { returnSessionId } : null })}>
            <ArrowLeft size={19} />
          </button>
          <NavLink to="/create" state={location.state} className="wordmark">SceneWords</NavLink>
        </div>
        <PrimaryNavigation inProgressCount={inProgressCount} />
        <div className="app-topbar-trailing">
          <div className="topbar-actions" ref={onSlotChange} />
          <TopBarOverflowMenu mode="menu" navState={location.state} anchorClassName="app-topbar-more" onMenuSlotChange={onMenuSlotChange} />
        </div>
      </div>
    </header>
  );
}

export function CreateTopBar({ breadcrumb, returnSessionId, sidebarVisible }: {
  breadcrumb: ReactNode; returnSessionId: string; sidebarVisible: boolean;
}) {
  return (
    <header className="topbar">
      <div className="topbar-inner topbar-inner-create">
        <div className="app-topbar-leading create-topbar-leading">
          {breadcrumb}
          <NavLink to="/create" className="wordmark create-desktop-brand">SceneWords</NavLink>
        </div>
        <PrimaryNavigation sidebarVisible={sidebarVisible} returnSessionId={returnSessionId} />
        <NavLink to="/create" className="wordmark wordmark-center create-mobile-brand">SceneWords</NavLink>
        <div className="topbar-actions app-topbar-trailing">
          <TopBarOverflowMenu mode="dialog" navState={returnSessionId ? { returnSessionId } : null} />
        </div>
      </div>
    </header>
  );
}
