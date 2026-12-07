from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

from PIL import Image, ImageOps, UnidentifiedImageError


def quantize_thumb_width(raw: int) -> int:
    """Bucket requested thumbnail width into discrete cacheable edge sizes."""
    if raw <= 256:
        return 256
    if raw <= 512:
        return 512
    return 1024


def generate_thumbnail_sync(source_path: Path, thumb_path: Path, max_edge: int = 512) -> tuple[int, int] | None:
    """Create an atomic WebP thumbnail up to max_edge and return the source (width, height)."""
    if not source_path.is_file():
        return None
    tmp_path: Path | None = None
    try:
        with Image.open(source_path) as src:
            if getattr(src, "is_animated", False):
                return None
            img = ImageOps.exif_transpose(src)
            orig_w, orig_h = img.size
            if orig_w <= 0 or orig_h <= 0:
                return None
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                if img.mode != "RGBA":
                    img = img.convert("RGBA")
            elif img.mode != "RGB":
                img = img.convert("RGB")
            img.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
            thumb_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = thumb_path.parent / f".{thumb_path.name}.{uuid4().hex}.tmp"
            img.save(tmp_path, format="WEBP", quality=80, method=4)
        os.replace(tmp_path, thumb_path)
        return orig_w, orig_h
    except (OSError, ValueError, UnidentifiedImageError):
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return None
