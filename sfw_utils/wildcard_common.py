import errno
import os
import shutil
import stat
from typing import Iterable

from .logger import logger
from .wildcard_manager import wildcard_manager

EXT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CARDS_FOLDER = os.path.join(EXT_ROOT, "cards")
RESOURCES_FOLDER = os.path.join(EXT_ROOT, "resources")
NO_PREVIEW_PATH = os.path.join(RESOURCES_FOLDER, "no-preview.jpg")
COLLECTED_PREVIEWS_FOLDER = os.path.join(EXT_ROOT, "COLLECTED_PREVIEWS")
WILD_STR = "__"
PREVIEW_EXTENSIONS = (".png", ".webp", ".jpeg", ".jpg", ".gif")

_cached_gallery_cards: list[str] | None = None


def silentremove(filename: str) -> None:
    try:
        if os.path.exists(filename):
            os.chmod(filename, stat.S_IWRITE)
        os.remove(filename)
    except OSError as e:
        if e.errno != errno.ENOENT:
            raise


def invalidate_cards_cache() -> None:
    global _cached_gallery_cards
    _cached_gallery_cards = None


def collect_gallery_cards(use_cache: bool = True) -> list[str]:
    global _cached_gallery_cards
    if use_cache and _cached_gallery_cards is not None:
        return list(_cached_gallery_cards)

    all_wildcards = [w for w in wildcard_manager.wildcards.keys() if w not in wildcard_manager.hidden_wildcards]
    _cached_gallery_cards = sorted(all_wildcards)
    return list(_cached_gallery_cards)


def split_wildcard_path(wild_path: str) -> tuple[str, str]:
    parts = wild_path.split("/")
    parent = parts[-2] if len(parts) > 1 else ""
    return parts[-1], parent


def _prune_empty_parents(start_dir: str, stop_dir: str) -> None:
    stop_abs = os.path.abspath(stop_dir)
    curr = os.path.abspath(start_dir)
    while curr != stop_abs:
        try:
            if os.path.commonpath([stop_abs, curr]) != stop_abs:
                break
        except ValueError:
            break
        try:
            if not os.listdir(curr):
                os.rmdir(curr)
            else:
                break
        except OSError:
            break
        curr = os.path.dirname(curr)


def clean_residue(cards_dir: str | None = None) -> None:
    """Purges legacy 0-byte dummy .card files and removes empty subdirectories."""
    if cards_dir is None:
        cards_dir = CARDS_FOLDER
    if not os.path.isdir(cards_dir):
        return

    for root, dirs, files in os.walk(cards_dir, topdown=False):
        for file in files:
            if file.lower().endswith(".card"):
                full_path = os.path.join(root, file)
                try:
                    silentremove(full_path)
                except OSError as e:
                    logger.warning("Failed to remove legacy card file %s: %s", full_path, e)

        for dirname in dirs:
            dir_to_check = os.path.join(root, dirname)
            try:
                if not os.listdir(dir_to_check):
                    os.rmdir(dir_to_check)
            except OSError:
                pass


def resolve_card_base_path(wpath: str, cards_dir: str | None = None) -> str | None:
    if cards_dir is None:
        cards_dir = CARDS_FOLDER
    if not wpath or not isinstance(wpath, str) or "\x00" in wpath:
        return None

    normalized = wpath.replace("\\", "/").strip()
    if not normalized or normalized.startswith("/"):
        return None

    drive, _ = os.path.splitdrive(normalized)
    if drive:
        return None
    segments = [seg for seg in normalized.split("/") if seg]
    if not segments or any(seg in (".", "..") or ":" in seg for seg in segments):
        return None

    base_dir = os.path.abspath(cards_dir)
    target = os.path.abspath(os.path.join(base_dir, *segments))
    try:
        if os.path.commonpath([base_dir, target]) != base_dir or target == base_dir:
            return None
    except ValueError:
        return None
    return target


def find_card_previews(
    wpath: str,
    cards_dir: str | None = None,
    include_preview_suffix: bool = True,
) -> list[str]:
    if cards_dir is None:
        cards_dir = CARDS_FOLDER
    base_path = resolve_card_base_path(wpath, cards_dir=cards_dir)
    if not base_path:
        return []

    found: list[str] = []
    for ext in PREVIEW_EXTENSIONS:
        direct = base_path + ext
        if os.path.isfile(direct):
            found.append(direct)
        if include_preview_suffix:
            suffixed = f"{base_path}.preview{ext}"
            if os.path.isfile(suffixed):
                found.append(suffixed)
    return found


def delete_card_previews(
    wpath: str,
    cards_dir: str | None = None,
    keep_path: str | None = None,
) -> tuple[int, int]:
    """Deletes preview files for a single wildcard. Returns (deleted_count, failed_count)."""
    if cards_dir is None:
        cards_dir = CARDS_FOLDER
    keep_norm = os.path.normcase(os.path.abspath(keep_path)) if keep_path else None
    deleted = 0
    failed = 0
    for candidate in find_card_previews(wpath, cards_dir=cards_dir, include_preview_suffix=True):
        if keep_norm is not None and os.path.normcase(os.path.abspath(candidate)) == keep_norm:
            continue
        try:
            silentremove(candidate)
            deleted += 1
            _prune_empty_parents(os.path.dirname(candidate), cards_dir)
        except OSError as e:
            failed += 1
            logger.error("Failed to delete preview %s: %s", candidate, e)
    return deleted, failed


def collect_previews(
    wildpath_selector: Iterable[str],
    cards_dir: str | None = None,
    dest_dir: str | None = None,
) -> str:
    if cards_dir is None:
        cards_dir = CARDS_FOLDER
    if dest_dir is None:
        dest_dir = COLLECTED_PREVIEWS_FOLDER

    collected_count = 0
    failed_count = 0
    os.makedirs(dest_dir, exist_ok=True)

    for wpath in wildpath_selector:
        matches = find_card_previews(wpath, cards_dir=cards_dir)
        if not matches:
            continue
        candidate = matches[0]
        try:
            rel = os.path.relpath(candidate, cards_dir)
            dest_file_path = os.path.join(dest_dir, rel)
            os.makedirs(os.path.dirname(dest_file_path), exist_ok=True)
            shutil.copy2(candidate, dest_file_path)
            collected_count += 1
        except OSError as e:
            failed_count += 1
            logger.error("Failed to collect preview %s: %s", candidate, e)

    if collected_count and failed_count:
        return f"Collected {collected_count} previews ({failed_count} failed)."
    if collected_count:
        return f"Collected {collected_count} previews into {os.path.basename(dest_dir)}."
    if failed_count:
        return f"Failed to collect {failed_count} previews."
    return "No wildcard previews found to collect."


def delete_previews(wildpath_selector: Iterable[str], cards_dir: str | None = None) -> str:
    if cards_dir is None:
        cards_dir = CARDS_FOLDER

    deleted_count = 0
    failed_count = 0
    for wpath in wildpath_selector:
        deleted, failed = delete_card_previews(wpath, cards_dir=cards_dir)
        deleted_count += deleted
        failed_count += failed

    if deleted_count and failed_count:
        return f"Deleted {deleted_count} previews ({failed_count} failed)."
    if deleted_count:
        return f"Deleted {deleted_count} previews."
    if failed_count:
        return f"Failed to delete {failed_count} previews."
    return "No wildcard previews found to delete."
