import { useEffect, useMemo, useRef } from "react";
import Lightbox from "yet-another-react-lightbox";
import Inline from "yet-another-react-lightbox/plugins/inline";
import Video from "yet-another-react-lightbox/plugins/video";
import Zoom from "yet-another-react-lightbox/plugins/zoom";
import { WarningCircle } from "@phosphor-icons/react";
import { useI18n } from "../i18n";
import { mapLightboxItemsToSlides, type AppLightboxSlide, type LightboxMediaItem } from "../lightbox";
import type { VideoTaskDetail } from "../types";

interface Props {
  items: readonly LightboxMediaItem[];
  index: number;
  taskById: ReadonlyMap<string, VideoTaskDetail>;
  onIndexChange: (index: number) => void;
  onClose: () => void;
}

const PLUGINS = [Inline, Video, Zoom];
type VideoSlide = Extract<AppLightboxSlide, { type: "video" }>;

export function AppLightboxStage({ items, index, taskById, onIndexChange, onClose }: Props) {
  const { t } = useI18n();
  const slides = useMemo(() => mapLightboxItemsToSlides(items, taskById), [items, taskById]);
  if (!slides.length) return null;

  const safeIndex = Math.min(Math.max(index, 0), slides.length - 1);

  return (
    <div className="app-lightbox-stage h-full w-full" data-overlay-gesture="allow">
      <Lightbox
        open
        close={onClose}
        index={safeIndex}
        slides={slides}
        plugins={PLUGINS}
        className="app-lightbox-stage__root"
        noScroll={{ disabled: true }}
        inline={{ className: "app-lightbox-stage__inline" }}
        carousel={{ finite: false, preload: 1, padding: 0, spacing: "18px", imageFit: "contain" }}
        animation={{
          fade: 180, swipe: 260, navigation: 260, zoom: 220,
          easing: { fade: "ease", swipe: "cubic-bezier(0.22, 1, 0.36, 1)", navigation: "cubic-bezier(0.22, 1, 0.36, 1)" },
        }}
        controller={{ closeOnBackdropClick: false, closeOnPullDown: false, closeOnPullUp: false }}
        toolbar={{ buttons: [] }}
        zoom={{ maxZoomPixelRatio: 4, zoomInMultiplier: 2, doubleClickMaxStops: 2, pinchZoomV4: true, scrollToZoom: true }}
        render={{
          slide: ({ slide, offset }) => {
            if (slide.type === "failed") return <PlaceholderSlide label={t("works.generationFailed")} />;
            if (slide.type === "expired") return <PlaceholderSlide label={t("works.resourceExpired")} />;
            if (slide.type === "video") return <ManagedVideoSlide slide={slide} isActive={offset === 0} />;
            return undefined;
          },
          buttonPrev: () => null, buttonNext: () => null, buttonClose: () => null, buttonZoom: () => null,
        }}
        styles={{ root: { width: "100%", height: "100%" }, container: { backgroundColor: "transparent" }, slide: { padding: 0 } }}
        on={{ view: ({ index: nextIndex }) => { if (nextIndex !== safeIndex) onIndexChange(nextIndex); } }}
      />
    </div>
  );
}

function ManagedVideoSlide({ slide, isActive }: { slide: VideoSlide; isActive: boolean }) {
  const videoRef = useRef<HTMLVideoElement | null>(null);

  useEffect(() => {
    const node = videoRef.current;
    if (!node) return;
    if (isActive) void node.play().catch(() => undefined);
    else releaseVideoNode(node);
  }, [isActive, slide.sources]);

  useEffect(() => () => releaseVideoNode(videoRef.current), []);

  const source = slide.sources[0];
  if (!isActive || !source) {
    return slide.poster ? (
      <div className="flex h-full w-full items-center justify-center">
        <img src={slide.poster} alt="" className="h-full max-h-full w-full max-w-full object-contain" draggable={false} />
      </div>
    ) : <PlaceholderSlide />;
  }

  return (
    <div className="flex h-full w-full items-center justify-center">
      <video ref={videoRef} key={source.src} className="h-full max-h-full w-full max-w-full object-contain" controls loop playsInline preload="metadata" poster={slide.poster}>
        <source src={source.src} type={source.type} />
      </video>
    </div>
  );
}

function releaseVideoNode(node: HTMLVideoElement | null) {
  if (!node) return;
  node.pause();
  node.removeAttribute("src");
  node.querySelectorAll("source").forEach((s) => s.removeAttribute("src"));
  node.load();
}

function PlaceholderSlide({ label }: { label?: string }) {
  return (
    <div className="app-lightbox-stage__failed flex h-full w-full flex-col items-center justify-center gap-3 text-[var(--c-text-secondary)]">
      <WarningCircle size={48} weight="thin" />
      {label ? <p className="m-0 text-sm font-medium">{label}</p> : null}
    </div>
  );
}
