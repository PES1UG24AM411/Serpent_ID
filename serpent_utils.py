"""Shared utilities for SerpentID data handling, image loading, and safe file I/O."""

import csv
import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None
    ImageOps = None

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def norm_name(value):
    """Return a canonical lowercase snake_case identifier for a species name."""
    return re.sub(r"[^a-z0-9]+", "_", str(value).strip().lower()).strip("_")


def find_species_folder(image_root, scientific_name, create=False):
    """Find an existing species folder matching norm_name without case duplicates."""
    image_root = Path(image_root)
    target = norm_name(scientific_name)
    if not target:
        raise ValueError("Scientific name must contain at least one alphanumeric character.")

    direct = image_root / target
    if direct.is_dir():
        return direct

    if image_root.exists():
        for folder in sorted(image_root.iterdir()):
            if folder.is_dir() and norm_name(folder.name) == target:
                return folder

    if create:
        direct.mkdir(parents=True, exist_ok=True)
    return direct


def list_species_images(folder, limit=None):
    """Return sorted image files recursively inside a species folder."""
    folder = Path(folder)
    if not folder.is_dir():
        return []
    images = sorted(
        (
            p for p in folder.rglob("*")
            if p.is_file() and p.suffix.lower() in IMAGE_EXTS
        ),
        key=lambda p: p.relative_to(folder).as_posix().lower(),
    )
    return images[:limit] if limit is not None else images


def load_rgb_image(source):
    """Open an image path or file-like object with EXIF orientation applied as RGB."""
    if Image is None or ImageOps is None:
        raise ImportError("Pillow is required to load images.")
    with Image.open(source) as im:
        return ImageOps.exif_transpose(im).convert("RGB")


def resolve_safe_subpath(base_dir, rel_path, required_subdir=None):
    """Resolve rel_path strictly inside base_dir (and optional required_subdir).

    Returns a resolved Path on success, or None if the path is empty, absolute,
    traverses outside the allowed directory, or resolves to the directory itself.
    """
    if not rel_path:
        return None
    raw = str(rel_path).strip()
    if not raw:
        return None
    candidate = Path(raw)
    if candidate.is_absolute():
        return None

    base_resolved = Path(base_dir).resolve()
    allowed_resolved = (
        Path(required_subdir).resolve() if required_subdir is not None else base_resolved
    )
    try:
        resolved = (base_resolved / candidate).resolve()
        resolved.relative_to(allowed_resolved)
    except (OSError, ValueError):
        return None

    if resolved == allowed_resolved:
        return None
    return resolved


def sanitize_csv_cell(value):
    """Prevent spreadsheet formula injection when exporting untrusted text to CSV."""
    text = "" if value is None else str(value)
    if text.startswith(_CSV_FORMULA_PREFIXES):
        return "'" + text
    return text


def atomic_write_csv(path, fieldnames, rows, sanitize=False):
    """Atomically write rows to a UTF-8 CSV file via a temporary file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}_", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            for row in rows:
                if sanitize:
                    writer.writerow({k: sanitize_csv_cell(row.get(k, "")) for k in fieldnames})
                else:
                    writer.writerow({k: "" if row.get(k) is None else str(row.get(k, "")) for k in fieldnames})
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def atomic_replace(tmp_path, dest_path):
    """Atomically replace dest_path with tmp_path."""
    os.replace(Path(tmp_path), Path(dest_path))


def backup_file(path, backup_dir=None):
    """Create a timestamped backup copy of an existing file and return its path."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"Cannot back up missing file: {path}")
    target_dir = Path(backup_dir) if backup_dir is not None else path.parent / "backups"
    target_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_path = target_dir / f"{path.stem}_{timestamp}{path.suffix}"
    shutil.copy2(path, backup_path)
    return backup_path


def atomic_save_with_backup(path, save_fn, backup_dir=None):
    """Back up an existing file, write updates via a temp file, and atomically replace."""
    path = Path(path)
    backup_path = backup_file(path, backup_dir=backup_dir)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}_", suffix=path.suffix)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        save_fn(tmp_path)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return backup_path
