"""Log rotation, debug artifact archiving, and CDP cache cleanup."""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
MAX_LOG_BYTES = 5 * 1024 * 1024  # 5 MB

PROTECTED_FILES = frozenset(
    {
        "import json.txt",
        "browser_ua.txt",
        "cookies.txt",
        "requirements.txt",
        "config.json",
        "state.json",
        "tiktok_state.json",
    }
)


def configure_rotating_handler(
    log_path: Path,
    max_bytes: int = MAX_LOG_BYTES,
    backup_count: int = 3,
) -> RotatingFileHandler:
    """Create a UTF-8 RotatingFileHandler configured for <= 5 MB rotation."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        log_path,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    return handler


def rotate_log_file(
    log_path: Path,
    max_bytes: int = MAX_LOG_BYTES,
    backup_count: int = 3,
) -> bool:
    """Rotate log_path if its size exceeds max_bytes. Returns True if rotated."""
    try:
        if not log_path.exists() or not log_path.is_file():
            return False
        if log_path.stat().st_size <= max_bytes:
            return False
    except OSError:
        return False

    try:
        if backup_count >= 1:
            oldest = log_path.with_name(f"{log_path.name}.{backup_count}")
            if oldest.exists():
                oldest.unlink()
            for idx in range(backup_count - 1, 0, -1):
                src = log_path.with_name(f"{log_path.name}.{idx}")
                dst = log_path.with_name(f"{log_path.name}.{idx + 1}")
                if src.exists():
                    src.replace(dst)
            first_backup = log_path.with_name(f"{log_path.name}.1")
            log_path.replace(first_backup)
        else:
            log_path.unlink()
        log_path.touch()
        return True
    except (PermissionError, OSError):
        return False


def _is_archivable_artifact(path: Path) -> bool:
    """Return True strictly for *.png, ls_dump.json, *.dmp, debug_*.html, debug_*.json."""
    name_low = path.name.lower()
    if name_low in PROTECTED_FILES:
        return False
    suffix_low = path.suffix.lower()
    if name_low == "ls_dump.json":
        return True
    if suffix_low in (".png", ".dmp"):
        return True
    if name_low.startswith("debug_") and suffix_low in (".html", ".json"):
        return True
    return False


def _unique_archive_destination(archive_dir: Path, filename: str) -> Path:
    """Resolve non-colliding destination path inside archive_dir."""
    dest = archive_dir / filename
    if not dest.exists():
        return dest
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    stamp = int(time.time())
    candidate = archive_dir / f"{stem}_{stamp}{suffix}"
    counter = 1
    while candidate.exists():
        candidate = archive_dir / f"{stem}_{stamp}_{counter}{suffix}"
        counter += 1
    return candidate


def archive_debug_artifacts(
    base_dir: Path,
    archive_dir: Path | None = None,
    keep_screenshots: int = 5,
) -> dict[str, list[str]]:
    """Move debug dumps & screenshots to archive/ and retain newest N *.png files."""
    target_archive = archive_dir if archive_dir is not None else (base_dir / "archive")
    target_archive.mkdir(parents=True, exist_ok=True)

    archived: list[str] = []
    pruned: list[str] = []

    if base_dir.exists() and base_dir.is_dir():
        for item in sorted(base_dir.iterdir(), key=lambda p: p.name):
            if not item.is_file():
                continue
            if not _is_archivable_artifact(item):
                continue
            dest = _unique_archive_destination(target_archive, item.name)
            try:
                shutil.move(str(item), str(dest))
                archived.append(dest.name)
            except (PermissionError, OSError):
                continue

    pngs = [
        p
        for p in target_archive.iterdir()
        if p.is_file() and p.suffix.lower() == ".png"
    ]
    pngs.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    keep_limit = max(0, int(keep_screenshots))
    for old_png in pngs[keep_limit:]:
        try:
            old_png.unlink()
            pruned.append(old_png.name)
        except (PermissionError, OSError):
            continue

    return {"archived": archived, "pruned": pruned}


def clean_cdp_cache(profile_dir: Path) -> dict[str, int]:
    """Clean only cdp_profile/Default/Cache and Code Cache without touching cookies."""
    removed_files = 0
    errors = 0

    targets = (
        profile_dir / "Default" / "Cache",
        profile_dir / "Default" / "Code Cache",
    )
    for cache_dir in targets:
        if not cache_dir.exists() or not cache_dir.is_dir():
            continue
        for root, dirs, files in os.walk(cache_dir, topdown=False):
            root_path = Path(root)
            for fname in files:
                fpath = root_path / fname
                try:
                    fpath.unlink()
                    removed_files += 1
                except (PermissionError, OSError):
                    errors += 1
            for dname in dirs:
                dpath = root_path / dname
                try:
                    dpath.rmdir()
                except (PermissionError, OSError):
                    errors += 1

    return {"removed_files": removed_files, "errors": errors}


def run_maintenance(
    base_dir: Path = BASE_DIR,
    profile_dir: Path | None = None,
    max_bytes: int = MAX_LOG_BYTES,
    keep_screenshots: int = 5,
) -> dict[str, Any]:
    """Run log rotation, debug artifact archiving, and CDP cache cleanup."""
    resolved_profile = profile_dir if profile_dir is not None else (base_dir / "cdp_profile")
    rotated_logs: list[str] = []
    for log_name in ("monitor.log", "hook.log", "watchdog.log"):
        log_path = base_dir / log_name
        if rotate_log_file(log_path, max_bytes=max_bytes):
            rotated_logs.append(log_name)

    archive_result = archive_debug_artifacts(
        base_dir, keep_screenshots=keep_screenshots
    )
    cache_result = clean_cdp_cache(resolved_profile)

    return {
        "rotated_logs": rotated_logs,
        "archive": archive_result,
        "cache": cache_result,
    }


def main() -> int:
    summary = run_maintenance()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
