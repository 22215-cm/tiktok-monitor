"""Variable comment text provider with spintax expansion and anti-repeat history."""

from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

if os.name == "nt":
    import msvcrt
else:
    msvcrt = None  # type: ignore[assignment]

BASE_DIR = Path(__file__).resolve().parent
STATE_PATH = BASE_DIR / "state.json"
MAX_HISTORY_ITEMS = 20

_STATE_LOCK = threading.RLock()
_logger = logging.getLogger("tiktok_monitor.text_provider")


def _find_matching_brace(text: str, open_idx: int) -> int:
    """Return index of matching '}' for '{' at open_idx, or -1 if unmatched."""
    depth = 0
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _split_top_level_options(inner: str) -> list[str]:
    """Split inner spintax text by top-level '|' characters."""
    parts: list[str] = []
    depth = 0
    start = 0
    for idx, ch in enumerate(inner):
        if ch == "{":
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
        elif ch == "|" and depth == 0:
            parts.append(inner[start:idx])
            start = idx + 1
    parts.append(inner[start:])
    return parts


def expand_spintax(template: str, rng: random.Random | None = None) -> str:
    """Resolve nested {a|b|c} spintax expressions while leaving non-spintax braces intact."""
    if not template or "{" not in template:
        return template

    generator = rng if rng is not None else random
    out: list[str] = []
    i = 0
    n = len(template)

    while i < n:
        ch = template[i]
        if ch == "{":
            close_idx = _find_matching_brace(template, i)
            if close_idx == -1:
                out.append(ch)
                i += 1
                continue
            inner = template[i + 1 : close_idx]
            options = _split_top_level_options(inner)
            if len(options) > 1:
                chosen = generator.choice(options)
                out.append(expand_spintax(chosen, generator))
            else:
                # Non-spintax braces (no top-level '|'): keep braces intact, expand any inner spintax
                out.append("{")
                out.append(expand_spintax(inner, generator))
                out.append("}")
            i = close_idx + 1
        else:
            out.append(ch)
            i += 1

    return "".join(out)


def _clean_string_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    for item in raw:
        if isinstance(item, str):
            stripped = item.strip()
            if stripped:
                result.append(stripped)
    return result


def get_templates(config: dict[str, Any]) -> list[str]:
    """Return prioritized comment templates from config or raise ValueError."""
    variants = _clean_string_list(config.get("comment_variants"))
    if variants:
        return variants

    comment_text = config.get("comment_text")
    if isinstance(comment_text, str) and comment_text.strip():
        return [comment_text.strip()]

    comments_list = _clean_string_list(config.get("comments_list"))
    if comments_list:
        return comments_list

    raise ValueError(
        "No valid comment templates found in config "
        "(expected 'comment_variants', 'comment_text', or 'comments_list')."
    )


@contextmanager
def _state_file_lock(state_path: Path, timeout: float = 5.0) -> Iterator[None]:
    """Serialize read-modify-write across threads and processes via a .lock file."""
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_path.with_suffix(".lock")
    with _STATE_LOCK:
        fh = None
        locked = False
        try:
            fh = lock_path.open("a+b")
            if os.name == "nt" and msvcrt is not None:
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"\x00")
                    fh.flush()
                deadline = time.monotonic() + max(0.1, timeout)
                while True:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.02)
            yield
        finally:
            if fh is not None:
                if locked and os.name == "nt" and msvcrt is not None:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                try:
                    fh.close()
                except OSError:
                    pass


def _load_state_checked(state_path: Path) -> tuple[dict[str, Any], bool]:
    """Load state_path with retry on transient PermissionError/OSError.

    Returns (state_dict, can_safely_write). If an existing non-empty file cannot
    be read or parsed after retries, can_safely_write is False so callers never
    clobber sibling keys with {}.
    """
    if not state_path.exists():
        return {}, True

    last_err: Exception | None = None
    for attempt in range(15):
        if not state_path.exists():
            return {}, True
        try:
            raw = state_path.read_text(encoding="utf-8")
        except (PermissionError, OSError) as exc:
            last_err = exc
            time.sleep(min(0.1, 0.02 * (attempt + 1)))
            continue

        if not raw.strip():
            return {}, True

        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data, True
            _logger.warning(
                "State file %s contains non-dict JSON; skipping write to avoid clobbering.",
                state_path,
            )
            return {}, False
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(0.02)
                continue
            _logger.warning(
                "State file %s has invalid JSON (%s); skipping write to avoid clobbering.",
                state_path,
                exc,
            )
            return {}, False

    _logger.warning(
        "Failed to read %s after retries (%s); skipping write to avoid clobbering.",
        state_path,
        last_err,
    )
    return {}, False


def _safe_load_state(state_path: Path) -> dict[str, Any]:
    data, _ = _load_state_checked(state_path)
    return data


def _atomic_write_json(target_path: Path, data: dict[str, Any]) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(
        f".{target_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    )
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        last_err: OSError | None = None
        for attempt in range(15):
            try:
                os.replace(tmp_path, target_path)
                return
            except PermissionError as exc:
                last_err = exc
                time.sleep(min(0.1, 0.02 * (attempt + 1)))
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def choose_comment(
    config: dict[str, Any],
    *,
    state_path: Path | None = None,
    rng: random.Random | None = None,
    max_attempts: int = 25,
) -> str:
    """Choose a comment avoiding consecutive repeats and persist history atomically."""
    target_path = STATE_PATH if state_path is None else Path(state_path)
    templates = get_templates(config)
    generator = rng if rng is not None else random

    with _state_file_lock(target_path):
        state, can_write = _load_state_checked(target_path)
        raw_history = state.get("comment_history")
        history: list[str] = (
            [str(x) for x in raw_history if isinstance(x, str)]
            if isinstance(raw_history, list)
            else []
        )
        last_comment = history[-1] if history else None

        attempts = max(1, int(max_attempts))
        chosen = expand_spintax(generator.choice(templates), generator)
        if last_comment is not None:
            for _ in range(attempts - 1):
                if chosen != last_comment:
                    break
                chosen = expand_spintax(generator.choice(templates), generator)

        if can_write:
            latest_state, latest_can_write = _load_state_checked(target_path)
            if latest_can_write:
                latest_raw_history = latest_state.get("comment_history")
                latest_history: list[str] = (
                    [str(x) for x in latest_raw_history if isinstance(x, str)]
                    if isinstance(latest_raw_history, list)
                    else []
                )
                latest_history.append(chosen)
                latest_state["comment_history"] = latest_history[-MAX_HISTORY_ITEMS:]
                _atomic_write_json(target_path, latest_state)

    return chosen
