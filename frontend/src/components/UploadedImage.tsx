import { useEffect, useState } from "react";
import { X } from "@phosphor-icons/react";
import Lightbox from "yet-another-react-lightbox";
import { fetchUploadedFileBinary } from "../api";

export function useAttachmentObjectUrl(file: File | undefined, fileId: string | undefined, token: string): string | null {
  const [url, setUrl] = useState<string | null>(null);

  useEffect(() => {
    if (file) {
      const objectUrl = URL.createObjectURL(file);
      setUrl(objectUrl);
      return () => URL.revokeObjectURL(objectUrl);
    }
    if (!fileId) { setUrl(null); return; }
    let active = true;
    let objectUrl: string | null = null;
    setUrl(null);
    fetchUploadedFileBinary(fileId, token)
      .then(({ blob }) => {
        if (!active) return;
        objectUrl = URL.createObjectURL(blob);
        setUrl(objectUrl);
      })
      .catch(() => { if (active) setUrl(null); });
    return () => { active = false; if (objectUrl) URL.revokeObjectURL(objectUrl); };
  }, [file, fileId, token]);

  return url;
}

export function UploadedImage({ fileId, token, alt, className }: { fileId: string; token: string; alt: string; className?: string }) {
  const source = useAttachmentObjectUrl(undefined, fileId, token);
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
  const url = useAttachmentObjectUrl(file, fileId, token);
  const [previewOpen, setPreviewOpen] = useState(false);
  return (
    <span className="ref-chip ref-chip-attachment">
      <button type="button" className="ref-chip-preview" disabled={!url} aria-label={previewLabel} onClick={() => setPreviewOpen(true)}>
        {url ? <img src={url} alt="" className="ref-chip-thumb" /> : <span className="ref-chip-thumb" />}
      </button>
      <button type="button" className="ref-chip-remove" onClick={(e) => { e.preventDefault(); e.stopPropagation(); onRemove(); }} aria-label={removeLabel}>
        <X size={10} weight="regular" />
      </button>
      {url && previewOpen ? (
        <Lightbox open close={() => setPreviewOpen(false)} slides={[{ src: url }]} portal={portalRoot ? { root: portalRoot } : {}}
          carousel={{ finite: true }} render={{ buttonPrev: () => null, buttonNext: () => null }} labels={{ Close: closeLabel }} />
      ) : null}
    </span>
  );
}
