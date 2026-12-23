import os
import tempfile
from typing import Any

from PIL import Image

from .logger import logger
from .wildcard_common import (
    WILD_STR,
    delete_card_previews,
    find_card_previews,
    resolve_card_base_path,
)

LANCZOS = getattr(Image, "Resampling", Image).LANCZOS
DEFAULT_THUMBNAIL_SIZE = 512
PREFERRED_PREVIEW_FORMAT = ".jpeg"


def resize_as_thumbnail(img: Image.Image, target_size: int = DEFAULT_THUMBNAIL_SIZE) -> Image.Image:
    """Downscales image to fit within target_size while preserving aspect ratio and alpha."""
    if target_size <= 0:
        return img.copy()

    w, h = img.size
    if w <= 0 or h <= 0:
        return img.copy()

    if w <= target_size and h <= target_size:
        return img.copy()

    scale = target_size / float(max(w, h))
    new_w = max(1, round(w * scale))
    new_h = max(1, round(h * scale))
    return img.resize((new_w, new_h), resample=LANCZOS)


def prepare_image_for_save(img: Image.Image, ext: str) -> Image.Image:
    """Normalizes PIL Image mode for the target format without corrupting WebP/PNG alpha."""
    ext_lower = ext.lower()
    if ext_lower in (".jpg", ".jpeg"):
        if img.mode == "RGB":
            return img
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            background = Image.new("RGBA", rgba.size, (0, 0, 0, 255))
            return Image.alpha_composite(background, rgba).convert("RGB")
        if img.mode == "I;16":
            return img.point(lambda p: p * (255 / 65535)).convert("RGB")
        return img.convert("RGB")

    if ext_lower == ".webp":
        if img.mode in ("RGB", "RGBA"):
            return img
        if img.mode in ("LA", "PA") or (img.mode == "P" and "transparency" in img.info):
            return img.convert("RGBA")
        if img.mode == "I;16":
            return img.point(lambda p: p * (255 / 65535)).convert("RGB")
        return img.convert("RGB")

    if ext_lower == ".png":
        if img.mode in ("RGB", "RGBA", "L", "LA", "P", "1", "I;16"):
            return img
        return img.convert("RGB")

    return img


def build_preview_prompt(
    original_prompt: str,
    wpath: str,
    insertion_type: str = "AFTER",
    replace_str_opt: str = "",
) -> str:
    tag = f"{WILD_STR}{wpath}{WILD_STR}"
    base = original_prompt or ""

    if insertion_type == "SEARCH & REPLACE":
        return base.replace(replace_str_opt, tag)

    stripped = base.strip()
    if not stripped:
        return tag

    if insertion_type == "BEFORE":
        if stripped.startswith(","):
            return f"{tag}{stripped}"
        return f"{tag}, {stripped}"

    if stripped.endswith(","):
        return f"{stripped} {tag}"
    return f"{stripped}, {tag}"


def save_preview_image_atomic(
    image: Image.Image,
    save_file_name: str,
    geninfo: str | None = None,
) -> None:
    """Saves a preview image atomically using Forge Neo's geninfo writer."""
    from modules import images

    parent_dir = os.path.dirname(save_file_name)
    os.makedirs(parent_dir, exist_ok=True)
    _, ext = os.path.splitext(save_file_name)
    prepared = prepare_image_for_save(image, ext)

    fd, tmp_path = tempfile.mkstemp(dir=parent_dir, suffix=ext)
    os.close(fd)
    try:
        images.save_image_with_geninfo(image=prepared, geninfo=geninfo, filename=tmp_path)
        os.replace(tmp_path, save_file_name)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def _empty_processed(p: Any, message: str, seed: int) -> Any:
    from modules.processing import Processed

    if hasattr(p, "comment") and callable(p.comment):
        p.comment(message)
    elif hasattr(p, "comments") and isinstance(p.comments, list):
        p.comments.append(message)

    prompt_val = p.prompt if isinstance(getattr(p, "prompt", ""), str) else ""
    return Processed(
        p,
        [],
        seed,
        info=message,
        all_prompts=[prompt_val],
        infotexts=[message],
    )


def txt2img_process(
    p: Any,
    selected_wild_paths: list[str],
    replace_str_opt: str = "",
    task_override: bool = False,
    insertion_type: str = "AFTER",
    skip_save_samples: bool = True,
    keep_fixed_seed: bool = True,
) -> Any:
    if getattr(p, "txt2img_upscale", False):
        return None

    from modules import devices
    from modules.processing import Processed, fix_seed, process_images
    from modules.shared import state

    original_prompt = p.prompt if isinstance(p.prompt, str) else ""
    orig_seed = p.seed
    orig_subseed = getattr(p, "subseed", -1)
    orig_batch_size = getattr(p, "batch_size", 1)
    orig_n_iter = getattr(p, "n_iter", 1)
    orig_no_grid = getattr(p, "do_not_save_grid", False)
    orig_no_samples = getattr(p, "do_not_save_samples", False)

    if not selected_wild_paths:
        return _empty_processed(p, "SD Forge Wildcards: No wildcards selected for preview generation.", int(orig_seed or -1))

    if insertion_type == "SEARCH & REPLACE":
        if not replace_str_opt:
            return _empty_processed(
                p,
                "SD Forge Wildcards: Search & Replace text is empty; aborting preview generation.",
                int(orig_seed or -1),
            )
        if replace_str_opt not in original_prompt:
            return _empty_processed(
                p,
                f"SD Forge Wildcards: Placeholder '{replace_str_opt}' was not found in the prompt; aborting preview generation.",
                int(orig_seed or -1),
            )

    filtered_job_list: list[str] = []
    for wpath in selected_wild_paths:
        if not resolve_card_base_path(wpath):
            logger.warning("Skipping unsafe wildcard path for preview generation: %s", wpath)
            continue
        if task_override or not find_card_previews(wpath):
            filtered_job_list.append(wpath)

    if not filtered_job_list:
        return _empty_processed(
            p,
            "SD Forge Wildcards: All selected wildcards already have previews (enable 'Override Existing Previews' to regenerate).",
            int(orig_seed or -1),
        )

    was_random_seed = orig_seed is None or int(orig_seed) == -1
    fix_seed(p)
    fixed_base_seed = int(p.seed)

    images_list: list[Image.Image] = []
    all_prompts: list[str] = []
    all_seeds: list[int] = []
    infotexts: list[str] = []

    state.job_count = len(filtered_job_list)

    try:
        p.batch_size = 1
        p.n_iter = 1
        p.do_not_save_grid = True
        if skip_save_samples:
            p.do_not_save_samples = True

        for idx, wpath in enumerate(filtered_job_list):
            if state.interrupted or getattr(state, "stopping_generation", False):
                break

            state.job_no = idx
            p.seed = fixed_base_seed + idx if (was_random_seed or not keep_fixed_seed) else fixed_base_seed
            p.prompt = build_preview_prompt(
                original_prompt=original_prompt,
                wpath=wpath,
                insertion_type=insertion_type,
                replace_str_opt=replace_str_opt,
            )

            proc = process_images(p)

            if getattr(state, "skipped", False):
                state.skipped = False
                logger.info("Skipped preview generation for wildcard '%s'", wpath)
                continue

            if state.interrupted:
                break

            if not proc or not proc.images:
                continue

            final_image = proc.images[0]
            geninfo = proc.infotexts[0] if getattr(proc, "infotexts", None) else proc.info
            prompt_used = proc.all_prompts[0] if getattr(proc, "all_prompts", None) else proc.prompt

            save_base = resolve_card_base_path(wpath)
            if not save_base:
                continue
            save_file_name = save_base + PREFERRED_PREVIEW_FORMAT

            try:
                thumbnail_image = resize_as_thumbnail(final_image, DEFAULT_THUMBNAIL_SIZE)
                save_preview_image_atomic(thumbnail_image, save_file_name, geninfo=geninfo)
                delete_card_previews(wpath, keep_path=save_file_name)
            except Exception as e:
                logger.error("Failed to save preview for '%s': %s", wpath, e)
                continue

            images_list.append(final_image)
            all_prompts.append(prompt_used)
            all_seeds.append(int(p.seed))
            infotexts.append(geninfo or "")

            devices.torch_gc()
    finally:
        p.prompt = original_prompt
        p.seed = orig_seed
        p.subseed = orig_subseed
        p.batch_size = orig_batch_size
        p.n_iter = orig_n_iter
        p.do_not_save_grid = orig_no_grid
        p.do_not_save_samples = orig_no_samples

    if not images_list:
        return _empty_processed(
            p,
            "SD Forge Wildcards: Preview generation finished with no images saved.",
            fixed_base_seed,
        )

    return Processed(
        p,
        images_list,
        all_seeds[0],
        infotexts[0],
        all_prompts=all_prompts,
        all_seeds=all_seeds,
        infotexts=infotexts,
    )
