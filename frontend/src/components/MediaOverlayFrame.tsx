import { ArrowsInSimple, ArrowsOutSimple, Info, X } from "@phosphor-icons/react";
import { useI18n } from "../i18n";
import {
  createContext,
  useEffect,
  useRef,
  useState,
  type KeyboardEvent,
  type MouseEvent,
  type ReactNode,
  type TouchEvent as ReactTouchEvent,
} from "react";

export const MediaOverlayFeedbackContext = createContext<HTMLElement | null>(null);

interface Props {
  onClose: () => void;
  media: ReactNode;
  sidebar?: ReactNode;
  topActions?: ReactNode;
  bottomActions?: ReactNode;
  feedback?: ReactNode;
  isImage?: boolean;
  initialDetailsOpen?: boolean;
  closeLabel: string;
  detailsLabel: string;
  closeDetailsLabel: string;
  mediaToggleLabel: string;
}

const INTERACTIVE_SELECTOR = "button,a,input,textarea,select,summary,details,video";

export function MediaOverlayFrame(props: Props) {
  const { t } = useI18n();
  const { onClose, media, sidebar, topActions, bottomActions, isImage = false, closeLabel, detailsLabel, closeDetailsLabel, mediaToggleLabel } = props;
  const [isMobileViewport, setIsMobileViewport] = useState(() => typeof window !== "undefined" && window.matchMedia("(max-width: 767px)").matches);
  const [isDetailsOpen, setIsDetailsOpen] = useState(props.initialDetailsOpen ?? false);
  const [isDetailsExpanded, setIsDetailsExpanded] = useState(false);
  const [areActionsVisible, setAreActionsVisible] = useState(true);
  const [feedbackTarget, setFeedbackTarget] = useState<HTMLDivElement | null>(null);
  const touchStartRef = useRef<{ x: number; y: number } | null>(null);
  const isPullingDownRef = useRef(false);
  const closeAfterPullTimerRef = useRef<number | null>(null);
  const layoutRef = useRef<HTMLDivElement>(null);
  const isAndroidDevice = typeof navigator !== "undefined" && /Android/i.test(navigator.userAgent);

  useEffect(() => {
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const frame = layoutRef.current?.parentElement;
    if (frame && !frame.contains(document.activeElement)) {
      frame.querySelector<HTMLButtonElement>(".media-overlay-close")?.focus({ preventScroll: true });
    }
    return () => { if (opener?.isConnected) opener.focus({ preventScroll: true }); };
  }, []);

  useEffect(() => {
    const layout = layoutRef.current;
    if (!layout || !feedbackTarget) return;
    const actions = layout.querySelector<HTMLElement>(".media-overlay-bottom-actions");
    const details = layout.querySelector<HTMLElement>(".media-overlay-sidebar");
    const main = layout.querySelector<HTMLElement>(".media-overlay-main")!;
    const positionFeedback = () => {
      const bounds = layout.getBoundingClientRect();
      const mediaRect = main.getBoundingClientRect();
      const viewport = window.visualViewport;
      let anchor = Math.min(bounds.bottom, viewport ? viewport.height + viewport.offsetTop : innerHeight) - 16;
      for (const obstacle of [actions, isMobileViewport ? details : null]) {
        if (!obstacle || getComputedStyle(obstacle).display === "none" || getComputedStyle(obstacle).visibility === "hidden") continue;
        anchor = Math.min(anchor, obstacle.getBoundingClientRect().top - 12);
      }
      const close = layout.querySelector<HTMLElement>(".media-overlay-close")!;
      const top = Math.max(close.getBoundingClientRect().bottom + 12, anchor - feedbackTarget.offsetHeight);
      feedbackTarget.style.top = `${top - bounds.top}px`;
      feedbackTarget.style.left = `${mediaRect.left - bounds.left + 12}px`;
      feedbackTarget.style.width = `${Math.max(0, mediaRect.width - 24)}px`;
    };
    const observer = new ResizeObserver(positionFeedback);
    for (const el of [layout, main, actions, details, feedbackTarget]) if (el) observer.observe(el);
    positionFeedback();
    return subscribeViewport(() => { observer.disconnect(); }, positionFeedback);
  }, [feedbackTarget, isMobileViewport, isDetailsOpen, isDetailsExpanded, areActionsVisible]);

  useEffect(() => {
    const viewport = window.visualViewport;
    const layout = layoutRef.current;
    if (!viewport || !layout) return;
    const update = () => {
      layout.style.setProperty("--overlay-viewport-height", `${viewport.height}px`);
      layout.style.setProperty("--overlay-keyboard-offset", `${Math.max(0, window.innerHeight - viewport.height - viewport.offsetTop)}px`);
    };
    update();
    return subscribeViewport(undefined, update);
  }, []);

  useEffect(() => {
    const mq = window.matchMedia("(max-width: 767px)");
    const onChange = (event: MediaQueryListEvent) => {
      setIsMobileViewport(event.matches);
      setIsDetailsOpen(false);
      setIsDetailsExpanded(false);
      setAreActionsVisible(true);
    };
    mq.addEventListener("change", onChange);
    return () => {
      mq.removeEventListener("change", onChange);
      if (closeAfterPullTimerRef.current !== null) window.clearTimeout(closeAfterPullTimerRef.current);
    };
  }, []);

  const toggleMobileActions = () => { if (isImage && isMobileViewport) setAreActionsVisible((v) => !v); };

  const handleMediaClick = (event: MouseEvent<HTMLDivElement>) => {
    if (!(event.target instanceof Element && event.target.closest(INTERACTIVE_SELECTOR))) toggleMobileActions();
  };

  const handleMediaKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    toggleMobileActions();
  };

  const handleTouchStart = (event: ReactTouchEvent<HTMLDivElement>) => {
    const touch = event.touches[0];
    if (!touch || event.touches.length !== 1 || (event.target instanceof Element && event.target.closest(`${INTERACTIVE_SELECTOR},[data-overlay-scroll="allow"]`))) {
      touchStartRef.current = null;
      isPullingDownRef.current = false;
      return;
    }
    touchStartRef.current = { x: touch.clientX, y: touch.clientY };
    isPullingDownRef.current = false;
    if (closeAfterPullTimerRef.current !== null) {
      window.clearTimeout(closeAfterPullTimerRef.current);
      closeAfterPullTimerRef.current = null;
    }
    if (layoutRef.current) layoutRef.current.style.transition = "none";
  };

  const handleTouchMove = (event: ReactTouchEvent<HTMLDivElement>) => {
    const start = touchStartRef.current;
    const touch = event.touches[0];
    if (!start || event.touches.length !== 1 || !touch) return;
    const deltaX = Math.abs(touch.clientX - start.x);
    const deltaY = touch.clientY - start.y;
    if (!isPullingDownRef.current) {
      if (deltaY < 10 || deltaY < deltaX * 1.25) return;
      isPullingDownRef.current = true;
    }
    const layout = layoutRef.current;
    if (!layout) return;
    const pull = Math.max(0, deltaY);
    setPullTransform(layout, `${pull}px`, String(Math.max(0.45, 1 - pull / 180)));
  };

  const resetPull = () => {
    touchStartRef.current = null;
    isPullingDownRef.current = false;
    const animation = getPullAnimation();
    if (layoutRef.current) setPullTransform(layoutRef.current, "0", "1", animation.transition);
    return animation;
  };

  const handleTouchEnd = (event: ReactTouchEvent<HTMLDivElement>) => {
    const start = touchStartRef.current;
    const wasPullingDown = isPullingDownRef.current;
    const touch = event.changedTouches[0];
    if (!start || !touch || !wasPullingDown) {
      touchStartRef.current = null;
      isPullingDownRef.current = false;
      return;
    }
    const deltaY = touch.clientY - start.y;
    const deltaX = Math.abs(touch.clientX - start.x);
    if (deltaY >= 90 && deltaY >= deltaX * 1.25) {
      touchStartRef.current = null;
      isPullingDownRef.current = false;
      const animation = getPullAnimation();
      const layout = layoutRef.current;
      if (!layout) { onClose(); return; }
      setPullTransform(layout, `${window.innerHeight}px`, "0", animation.transition);
      closeAfterPullTimerRef.current = window.setTimeout(() => { closeAfterPullTimerRef.current = null; onClose(); }, animation.duration);
      return;
    }
    resetPull();
  };

  return (
    <MediaOverlayFeedbackContext.Provider value={feedbackTarget}>
      <div
        className="media-overlay-frame fixed inset-0 z-50 h-dvh"
        role="dialog"
        aria-modal="true"
        aria-label={detailsLabel}
        onKeyDown={(event) => {
          if (event.key !== "Tab" || event.defaultPrevented || event.currentTarget.inert) return;
          const controls = Array.from(event.currentTarget.querySelectorAll<HTMLElement>(
            "button:not(:disabled),a[href],input:not(:disabled),textarea:not(:disabled),select:not(:disabled),summary,[tabindex='0']",
          )).filter((el) => el.tabIndex >= 0 && !el.closest("[inert],[aria-hidden='true']") && el.getClientRects().length && getComputedStyle(el).visibility !== "hidden");
          const index = controls.indexOf(document.activeElement as HTMLElement);
          if (index < 0 || (event.shiftKey ? index === 0 : index === controls.length - 1)) {
            event.preventDefault();
            controls[event.shiftKey ? controls.length - 1 : 0]?.focus();
          }
        }}
        onTouchStartCapture={handleTouchStart}
        onTouchMoveCapture={handleTouchMove}
        onTouchEndCapture={handleTouchEnd}
        onTouchCancelCapture={resetPull}
      >
        <div
          ref={layoutRef}
          className={`media-overlay-layout relative grid h-full w-full min-w-0 grid-cols-1 ${sidebar && isDetailsOpen ? "media-overlay-layout--with-sidebar" : ""}`}
          style={sidebar && isDetailsOpen && !isMobileViewport ? { gridTemplateColumns: "minmax(0, 1fr) 360px" } : undefined}
          data-details-open={isDetailsOpen}
          data-details-expanded={isDetailsExpanded}
          data-mobile-viewport={isMobileViewport}
          data-actions-visible={areActionsVisible || !isMobileViewport}
          data-android-device={isAndroidDevice}
        >
          <div className="media-overlay-main relative flex min-w-0 flex-1 flex-col">
            <div
              className="media-overlay-canvas relative flex min-h-0 flex-1 items-center justify-center bg-transparent"
              onClick={handleMediaClick}
              onKeyDown={handleMediaKeyDown}
              role={isImage ? "group" : undefined}
              tabIndex={isImage ? 0 : undefined}
              aria-label={isImage ? mediaToggleLabel : undefined}
            >
              <div className="media-overlay-media flex h-full w-full items-center justify-center">{media}</div>
            </div>
          </div>
          {sidebar ? (
            <>
              <aside className="media-overlay-sidebar min-h-0 overflow-hidden">
                <div className="media-overlay-sidebar-header">
                  <strong>{detailsLabel}</strong>
                  {isMobileViewport ? (
                    <button type="button" className="media-detail-icon" aria-label={t(isDetailsExpanded ? "works.detail.compactPanel" : "works.detail.expandPanel")}
                      aria-expanded={isDetailsExpanded} onClick={() => setIsDetailsExpanded((v) => !v)}>
                      {isDetailsExpanded ? <ArrowsInSimple size={18} weight="regular" /> : <ArrowsOutSimple size={18} weight="regular" />}
                    </button>
                  ) : null}
                  <button type="button" className="media-detail-icon" aria-label={closeDetailsLabel} onClick={() => setIsDetailsOpen(false)}>
                    <X size={16} weight="regular" />
                  </button>
                </div>
                <div className="media-overlay-sidebar-scroll" data-overlay-scroll="allow" tabIndex={0} aria-label={detailsLabel}>{sidebar}</div>
              </aside>
              <button type="button" className="media-overlay-icon-button media-overlay-details-toggle"
                aria-expanded={isDetailsOpen} aria-label={detailsLabel} title={detailsLabel} onClick={() => setIsDetailsOpen((v) => !v)}>
                <Info size={22} weight="regular" />
              </button>
            </>
          ) : null}
          <button type="button" className="media-overlay-icon-button media-overlay-close" aria-label={closeLabel} title={closeLabel} onClick={onClose}>
            <X size={22} weight="regular" />
          </button>
          {topActions ? <div className="media-overlay-top-actions">{topActions}</div> : null}
          {bottomActions ? <div className="media-overlay-bottom-actions" data-overlay-scroll="allow">{bottomActions}</div> : null}
          <div ref={setFeedbackTarget} className="media-overlay-feedback" aria-live="polite" aria-atomic="true">{props.feedback}</div>
        </div>
      </div>
    </MediaOverlayFeedbackContext.Provider>
  );
}

function subscribeViewport(onCleanup: (() => void) | undefined, handler: () => void) {
  const viewport = window.visualViewport;
  viewport?.addEventListener("resize", handler);
  viewport?.addEventListener("scroll", handler);
  return () => {
    onCleanup?.();
    viewport?.removeEventListener("resize", handler);
    viewport?.removeEventListener("scroll", handler);
  };
}

function setPullTransform(layout: HTMLDivElement, y: string, opacity: string, transition?: string) {
  if (transition !== undefined) layout.style.transition = transition;
  layout.style.transform = `translate3d(0, ${y}, 0)`;
  layout.style.opacity = opacity;
}

function getPullAnimation() {
  const duration = window.matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 180;
  return { duration, transition: duration === 0 ? "none" : `transform ${duration}ms cubic-bezier(0.22, 1, 0.36, 1), opacity ${duration}ms ease` };
}
