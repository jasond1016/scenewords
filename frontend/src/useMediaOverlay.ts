import { useEffect, useLayoutEffect } from "react";

export function useEscapeToClose(isOpen: boolean, onClose: () => void) {
  useEffect(() => {
    if (!isOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [isOpen, onClose]);
}

function canScrollContainer(container: HTMLElement, deltaY: number): boolean {
  const maxScrollTop = container.scrollHeight - container.clientHeight;
  if (maxScrollTop <= 0) return false;
  if (deltaY < 0 && container.scrollTop <= 0) return false;
  if (deltaY > 0 && container.scrollTop >= maxScrollTop - 1) return false;
  return true;
}

function findAllowedContainers(target: EventTarget | null): HTMLElement[] {
  if (!(target instanceof Element)) return [];
  const containers: HTMLElement[] = [];
  for (let cur: Element | null = target; cur; cur = cur.parentElement) {
    if (cur instanceof HTMLElement && cur.matches("[data-overlay-scroll='allow']")) {
      containers.push(cur);
    }
  }
  return containers;
}

function guardOverlayScroll(event: Event, deltaY: number) {
  if (event.target instanceof Element && event.target.closest("[data-overlay-gesture='allow']")) return;
  const containers = findAllowedContainers(event.target);
  if (!containers.length || !containers.some((c) => canScrollContainer(c, deltaY))) {
    event.preventDefault();
  }
}

export function useOverlayScrollLock(isOpen: boolean) {
  useLayoutEffect(() => {
    if (!isOpen) return;
    const root = document.documentElement;
    const body = document.body;
    const prev = [root.style.overflow, body.style.overflow, root.style.overscrollBehavior, body.style.overscrollBehavior];
    let lastTouchY: number | null = null;

    const onTouchStart = (e: TouchEvent) => { lastTouchY = e.touches.length ? e.touches[0].clientY : null; };
    const onTouchEnd = () => { lastTouchY = null; };
    const onTouchMove = (e: TouchEvent) => {
      const y = e.touches[0]?.clientY ?? lastTouchY ?? 0;
      const deltaY = -(y - (lastTouchY ?? y));
      lastTouchY = y;
      guardOverlayScroll(e, deltaY);
    };
    const onWheel = (e: WheelEvent) => guardOverlayScroll(e, e.deltaY);

    root.style.overflow = "hidden";
    body.style.overflow = "hidden";
    root.style.overscrollBehavior = "none";
    body.style.overscrollBehavior = "contain";
    document.addEventListener("touchstart", onTouchStart, { passive: true, capture: true });
    document.addEventListener("touchend", onTouchEnd, { passive: true, capture: true });
    document.addEventListener("touchcancel", onTouchEnd, { passive: true, capture: true });
    document.addEventListener("touchmove", onTouchMove, { passive: false, capture: true });
    document.addEventListener("wheel", onWheel, { passive: false, capture: true });

    return () => {
      document.removeEventListener("touchstart", onTouchStart, true);
      document.removeEventListener("touchend", onTouchEnd, true);
      document.removeEventListener("touchcancel", onTouchEnd, true);
      document.removeEventListener("touchmove", onTouchMove, true);
      document.removeEventListener("wheel", onWheel, true);
      [root.style.overflow, body.style.overflow, root.style.overscrollBehavior, body.style.overscrollBehavior] = prev;
    };
  }, [isOpen]);
}
