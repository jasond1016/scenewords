import { useEffect, useState } from "react";
import { X } from "@phosphor-icons/react";
import Lightbox from "yet-another-react-lightbox";
import { fetchUploadedFileBinary } from "../api";

const MAX_CACHED_URLS = 150;
interface CachedObjectUrl {
  url: string;
  refs: number;
}
const objectUrlCache = new Map<string, CachedObjectUrl>();
const inflightObjectUrls = new Map<string, Promise<string>>();
let cacheEpoch = 0;

function evictUnusedObjectUrls(): void {
  if (objectUrlCache.size <= MAX_CACHED_URLS) return;
  for (const [key, entry] of objectUrlCache.entries()) {
    if (objectUrlCache.size <= MAX_CACHED_URLS) break;
    if (entry.refs <= 0) {
      URL.revokeObjectURL(entry.url);
      objectUrlCache.delete(key);
    }
  }
}

export function clearUploadedImageCache(): void {
  cacheEpoch += 1;
  for (const [key, entry] of objectUrlCache.entries()) {
    if (entry.refs <= 0) {
      URL.revokeObjectURL(entry.url);
      objectUrlCache.delete(key);
    }
  }
}

function getOrLoadUploadedObjectUrl(fileId: string, token: string, width?: number): Promise<string> {
  const cacheKey = JSON.stringify([token, fileId, width ?? 0]);
  const cached = objectUrlCache.get(cacheKey);
  if (cached) return Promise.resolve(cached.url);
  const pending = inflightObjectUrls.get(cacheKey);
  if (pending) return pending;

  const epoch = cacheEpoch;
  const load = fetchUploadedFileBinary(fileId, token, width ? { width } : undefined)
    .then(({ blob }) => {
      const objectUrl = URL.createObjectURL(blob);
      if (epoch !== cacheEpoch) {
        const current = objectUrlCache.get(cacheKey);
        if (current) {
          URL.revokeObjectURL(objectUrl);
          return current.url;
        }
      }
      objectUrlCache.set(cacheKey, { url: objectUrl, refs: 0 });
      evictUnusedObjectUrls();
      return objectUrl;
    })
    .finally(() => {
      if (inflightObjectUrls.get(cacheKey) === load) inflightObjectUrls.delete(cacheKey);
    });
  inflightObjectUrls.set(cacheKey, load);
  return load;
}

export function useAttachmentObjectUrl(file: File | undefined, fileId: string | undefined, token: string, width?: number): string | null {
  const cacheKey = !file && fileId ? JSON.stringify([token, fileId, width ?? 0]) : "";
  const [url, setUrl] = useState<string | null>(() => (cacheKey ? objectUrlCache.get(cacheKey)?.url ?? null : null));

  useEffect(() => {
    if (file) {
      const objectUrl = URL.createObjectURL(file);
      setUrl(objectUrl);
      return () => URL.revokeObjectURL(objectUrl);
    }
    if (!fileId) { setUrl(null); return; }

    let active = true;
    let retainedEntry: CachedObjectUrl | null = null;
    const existing = objectUrlCache.get(cacheKey);
    if (existing) {
      existing.refs += 1;
      objectUrlCache.delete(cacheKey);
      objectUrlCache.set(cacheKey, existing);
      retainedEntry = existing;
      setUrl(existing.url);
      return () => {
        active = false;
        existing.refs = Math.max(0, existing.refs - 1);
      };
    }

    setUrl(null);
    getOrLoadUploadedObjectUrl(fileId, token, width)
      .then((resolvedUrl) => {
        if (!active) return;
        const entry = objectUrlCache.get(cacheKey);
        if (entry && entry.url === resolvedUrl) {
          entry.refs += 1;
          objectUrlCache.delete(cacheKey);
          objectUrlCache.set(cacheKey, entry);
          retainedEntry = entry;
        }
        setUrl(resolvedUrl);
      })
      .catch(() => { if (active) setUrl(null); });
    return () => {
      active = false;
      if (retainedEntry) retainedEntry.refs = Math.max(0, retainedEntry.refs - 1);
    };
  }, [cacheKey, file, fileId, token, width]);

  return url;
}

export function UploadedImage({ fileId, token, alt, className }: { fileId: string; token: string; alt: string; className?: string }) {
  const source = useAttachmentObjectUrl(undefined, fileId, token, 512);
  return source ? <img src={source} alt={alt} className={className} /> : <div className={className} aria-label={alt} />;
}

export function AttachmentChip({ file, fileId, token, previewLabel, removeLabel, closeLabel, onRemove, portalRoot }: {
  file?: File;
  fileId?: string;
  token: string;
  previewLabel: string;
  removeLabel: string;
  closeLabel: string;
  onRemove: () => void;
  portalRoot?: HTMLElement | null;
}) {
  const url = useAttachmentObjectUrl(file, fileId, token, file ? undefined : 256);
  const [previewOpen, setPreviewOpen] = useState(false);
  const fullPreviewUrl = useAttachmentObjectUrl(undefined, !file && previewOpen ? fileId : undefined, token);
  const slideUrl = file ? url : (fullPreviewUrl ?? url);
  return (
    <span className="ref-chip ref-chip-attachment">
      <button type="button" className="ref-chip-preview" disabled={!url} aria-label={previewLabel} onClick={() => setPreviewOpen(true)}>
        {url ? <img src={url} alt="" className="ref-chip-thumb" /> : <span className="ref-chip-thumb" />}
      </button>
      <button type="button" className="ref-chip-remove" onClick={(e) => { e.preventDefault(); e.stopPropagation(); onRemove(); }} aria-label={removeLabel}>
        <X size={10} weight="regular" />
      </button>
      {slideUrl && previewOpen ? (
        <Lightbox open close={() => setPreviewOpen(false)} slides={[{ src: slideUrl }]} portal={portalRoot ? { root: portalRoot } : {}}
          carousel={{ finite: true }} render={{ buttonPrev: () => null, buttonNext: () => null }} labels={{ Close: closeLabel }} />
      ) : null}
    </span>
  );
}
