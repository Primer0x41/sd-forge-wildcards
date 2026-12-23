import datetime
import hashlib
import html
import json
import os
import re
import tempfile
import threading
from typing import Any

import gradio as gr
from PIL import Image, PngImagePlugin

from modules import images, infotext_utils, script_callbacks, scripts, shared
from modules.ui_extra_networks import (
    ExtraNetworksPage,
    allowed_preview_extensions,
    quote_js,
    register_page,
)
from modules.ui_extra_networks_user_metadata import UserMetadataEditor
from sfw_utils.logger import logger
from sfw_utils.wildcard_common import (
    CARDS_FOLDER,
    NO_PREVIEW_PATH,
    PREVIEW_EXTENSIONS,
    RESOURCES_FOLDER,
    clean_residue,
    collect_gallery_cards,
    collect_previews,
    delete_card_previews,
    delete_previews,
    find_card_previews,
    invalidate_cards_cache,
    resolve_card_base_path,
    split_wildcard_path,
)
from sfw_utils.wildcard_manager import wildcard_manager
from sfw_utils.wildcard_preview import (
    DEFAULT_THUMBNAIL_SIZE,
    PREFERRED_PREVIEW_FORMAT,
    prepare_image_for_save,
    resize_as_thumbnail,
    save_preview_image_atomic,
    txt2img_process,
)

EXTRA_NETWORK_NAME = "Wildcards"
LOG_PREFIX = "[SD Forge Wildcards] "
ERROR_PREFIX = "[SD Forge Wildcards ERR] "
OPTIMIZABLE_EXTENSIONS = (".jpeg", ".jpg", ".png", ".webp")
VIRTUAL_CARD_EXT = ".wildcard"

_cards_page_instance: "SdForgeWildcardsCards | None" = None
_optimize_lock = threading.Lock()
_TREE_LABEL_RE = re.compile(r'(<span class="tree-list-item-label[^"]*">\s*)(.*?)(\s*</span>)', re.DOTALL)
_CARD_NAME_RE = re.compile(r'(<span class="name">)(.*?)(</span>)', re.DOTALL)


def _format_status(message: str, is_error: bool = False) -> str:
    prefix = ERROR_PREFIX if is_error else LOG_PREFIX
    return f"{prefix}{message}"


def _format_sample_summary(info: dict[str, Any], max_chars: int = 120) -> str:
    count = int(info.get("entry_count", 0))
    samples = info.get("sample_entries") or []
    if count <= 0:
        return "0 entries"
    label = "1 entry" if count == 1 else f"{count} entries"
    if not samples:
        return label
    joined = " | ".join(samples[:3])
    if len(joined) > max_chars:
        joined = joined[: max_chars - 1].rstrip() + "…"
    return f"{label} — {joined}"


def collect_wildcard_branches(wild_paths: list[str] | None = None) -> list[str]:
    if wild_paths is None:
        wild_paths = collect_gallery_cards()
    branches: set[str] = set()
    for wpath in wild_paths:
        parts = wpath.split("/")
        for i in range(1, len(parts)):
            branches.add("/".join(parts[:i]))
    return sorted(branches, key=shared.natural_sort_key)


class WildcardUserMetadataEditor(UserMetadataEditor):
    def get_metadata_table(self, name: str) -> list[tuple[str, Any]]:
        info = wildcard_manager.get_wildcard_info(name, sample_limit=5)
        filepath = info.get("filepath") or ""
        source_display = filepath
        if filepath:
            for root_dir in wildcard_manager.wildcard_dirs:
                try:
                    if os.path.commonpath([os.path.abspath(root_dir), os.path.abspath(filepath)]) == os.path.abspath(root_dir):
                        source_display = os.path.relpath(filepath, root_dir)
                        break
                except ValueError:
                    continue

        mtime = info.get("mtime") or 0.0
        modified_str = datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M") if mtime > 0 else "Unknown"
        samples = info.get("sample_entries") or []
        sample_str = " | ".join(samples) if samples else "(empty)"
        if len(sample_str) > 200:
            sample_str = sample_str[:199].rstrip() + "…"

        item = self.page.items.get(name, {})
        return [
            ("Tag: ", f"__{html.escape(name)}__"),
            ("Source: ", html.escape(source_display or "Virtual")),
            ("Type: ", html.escape(str(info.get("type", "unknown")).upper())),
            ("Entries: ", str(info.get("entry_count", 0))),
            ("Hash: ", html.escape(str(item.get("shorthash", "")))),
            ("Modified: ", modified_str),
            ("Samples: ", html.escape(sample_str)),
        ]

    def write_user_metadata(self, name: str, metadata: dict[str, Any]) -> None:
        item = self.page.items.get(name, {})
        filename = item.get("filename")
        if not filename:
            return
        basename, _ = os.path.splitext(filename)
        metadata_path = basename + ".json"
        os.makedirs(os.path.dirname(metadata_path), exist_ok=True)
        with open(metadata_path, "w", encoding="utf-8") as file:
            json.dump(metadata, file, indent=4, ensure_ascii=False)
        self.page.lister.update_file_entry(metadata_path)

    def save_preview(self, index: Any, gallery: list[Any], name: str) -> tuple[str, str]:
        if not gallery:
            return self.get_card_html(name), "There is no image in gallery to save as a preview."

        item = self.page.items.get(name)
        if not item:
            return "", f"Wildcard '{html.escape(name)}' not found."

        idx = max(0, min(int(index), len(gallery) - 1))
        img_info = gallery[idx]
        image = infotext_utils.image_from_url_text(img_info)
        geninfo, _ = images.read_info_from_image(image)

        local_preview = item.get("local_preview")
        if not local_preview:
            base = resolve_card_base_path(name)
            if not base:
                return self.get_card_html(name), "Invalid wildcard path for preview."
            local_preview = base + PREFERRED_PREVIEW_FORMAT
            item["local_preview"] = local_preview

        thumbnail = resize_as_thumbnail(image, DEFAULT_THUMBNAIL_SIZE)
        save_preview_image_atomic(thumbnail, local_preview, geninfo=geninfo)
        delete_card_previews(name, keep_path=local_preview)

        self.page.lister.reset()
        stem = os.path.splitext(local_preview)[0]
        item["preview"] = self.page.find_preview(stem)
        return self.get_card_html(name), ""


class SdForgeWildcardsCards(ExtraNetworksPage):
    def __init__(self):
        super().__init__(EXTRA_NETWORK_NAME)
        self.allow_negative_prompt = True
        self.cards: list[str] = []
        self.subdirs: list[str] = []

        os.makedirs(CARDS_FOLDER, exist_ok=True)
        clean_residue(CARDS_FOLDER)
        self.refresh()

    def refresh(self) -> None:
        wildcard_manager.refresh_wildcards()
        invalidate_cards_cache()
        self.lister.reset()

        self.cards = collect_gallery_cards(use_cache=False)
        self.subdirs = [f"{b}/" for b in collect_wildcard_branches(self.cards)]

    def _ordered_preview_extensions(self) -> list[str]:
        preferred = [ext.lstrip(".") for ext in PREVIEW_EXTENSIONS]
        allowed = set(allowed_preview_extensions())
        ordered = [ext for ext in preferred if ext in allowed]
        for ext in sorted(allowed):
            if ext not in ordered:
                ordered.append(ext)
        return ordered

    def find_preview(self, path: str) -> str | None:
        dirname = os.path.dirname(path)
        if not os.path.isdir(dirname):
            return None

        for ext in self._ordered_preview_extensions():
            for candidate in (f"{path}.{ext}", f"{path}.preview.{ext}"):
                if self.lister.exists(candidate):
                    return self.link_preview(candidate)
        return None

    def find_description(self, path: str) -> str | None:
        dirname = os.path.dirname(path)
        if not os.path.isdir(dirname):
            return None
        return super().find_description(path)

    def read_user_metadata(self, item: dict[str, Any], use_cache: bool = True) -> None:
        filename = item.get("filename")
        if filename:
            dirname = os.path.dirname(filename)
            if not os.path.isdir(dirname):
                item["user_metadata"] = {}
                return
        super().read_user_metadata(item, use_cache=use_cache)

    def allowed_directories_for_previews(self) -> list[str]:
        dirs = [CARDS_FOLDER]
        if os.path.isdir(RESOURCES_FOLDER):
            dirs.append(RESOURCES_FOLDER)
        return dirs

    def _no_preview_url(self) -> str | None:
        if os.path.isfile(NO_PREVIEW_PATH):
            return self.link_preview(NO_PREVIEW_PATH)
        return None

    def create_item(self, wild_path: str, index: int | None = None, enable_filter: bool = True) -> dict[str, Any] | None:
        if wild_path not in wildcard_manager.wildcards or wild_path in wildcard_manager.hidden_wildcards:
            return None

        virtual_file_base = resolve_card_base_path(wild_path, cards_dir=CARDS_FOLDER)
        if not virtual_file_base:
            logger.warning("Skipping unsafe wildcard path in card browser: %s", wild_path)
            return None

        leaf_name, category = split_wildcard_path(wild_path)
        display_name = leaf_name.replace("_", " ").upper()

        info = wildcard_manager.get_wildcard_info(wild_path, sample_limit=3)
        mtime = int(info.get("mtime") or 0)
        ctime = int(info.get("ctime") or 0)

        description = self.find_description(virtual_file_base)
        if not description:
            description = _format_sample_summary(info)

        prompt = f"__{wild_path}__"
        card_hash = hashlib.sha256(f"sd-forge-wildcards:{wild_path}".encode("utf-8")).hexdigest()[:10]
        # Append a virtual extension so Neo's os.path.splitext(item["filename"]) preserves dots in names like `v1.5`
        virtual_filename = f"{virtual_file_base}{VIRTUAL_CARD_EXT}"

        return {
            "name": wild_path,
            "display_name": display_name,
            "filename": virtual_filename,
            "source_filepath": info.get("filepath") or virtual_file_base,
            "shorthash": card_hash,
            "preview": self.find_preview(virtual_file_base),
            "description": description,
            "search_terms": [
                wild_path,
                display_name,
                leaf_name,
                category,
                self.search_terms_from_path(virtual_file_base, possible_directories=[CARDS_FOLDER]),
            ],
            "prompt": quote_js(prompt),
            "local_preview": f"{virtual_file_base}{PREFERRED_PREVIEW_FORMAT}",
            "sort_keys": {
                "default": f"{category.lower()}-{display_name.lower()}",
                "path": wild_path.lower(),
                "name": display_name.lower(),
                "date_created": ctime,
                "date_modified": mtime,
            },
        }

    def create_item_html(self, tabname: str, item: dict[str, Any], template: str | None = None) -> str | dict[str, Any]:
        res = super().create_item_html(tabname, item, template=None)
        if not isinstance(res, dict):
            return res

        source_path = item.get("source_filepath")
        if source_path:
            res["copy_path_button"] = self.btn_copy_path_tpl.format(filename=html.escape(source_path, quote=True))

        if not item.get("preview"):
            fallback_url = self._no_preview_url()
            if fallback_url:
                safe_url = html.escape(fallback_url, quote=True)
                res["style"] = f"{res.get('style', '')} background-image: url({safe_url});"

        if not template:
            return res

        rendered = template.format(**res)
        display_name = item.get("display_name")
        if display_name:
            escaped_label = html.escape(display_name)
            rendered = _CARD_NAME_RE.sub(lambda m: f"{m.group(1)}{escaped_label}{m.group(3)}", rendered, count=1)
        return rendered

    def create_card_view_html(self, tabname: str, *, none_message: str | None) -> str:
        if not self.items and none_message is None:
            dirs = "".join(f"<li>{html.escape(d)}</li>" for d in (wildcard_manager.wildcard_dirs or [CARDS_FOLDER]))
            return shared.html("extra-networks-no-cards.html").format(dirs=dirs)
        return super().create_card_view_html(tabname, none_message=none_message)

    def list_items(self):
        for index, wild_path in enumerate(self.cards, start=1):
            item = self.create_item(wild_path, index=index)
            if item is not None:
                yield item

    def create_user_metadata_editor(self, ui, tabname):
        return WildcardUserMetadataEditor(ui, tabname, self)

    def create_tree_file_item_html(self, tabname: str, file_path: str, item: dict[str, Any]) -> str:
        item_html_args = self.create_item_html(tabname, item)
        action_buttons = "".join(
            [
                item_html_args["copy_path_button"],
                item_html_args["metadata_button"],
                item_html_args["edit_button"],
            ]
        )
        action_buttons = f'<div class="button-row">{action_buttons}</div>'
        canonical_name = html.escape(item["name"])
        leaf_label = html.escape(item.get("display_name") or os.path.basename(file_path).replace("_", " ").upper())

        btn = self.btn_tree_tpl.format(
            **{
                "search_terms": "",
                "subclass": "tree-list-content-file",
                "tabname": tabname,
                "extra_networks_tabname": self.extra_networks_tabname,
                "onclick_extra": item_html_args["card_clicked"],
                "data_path": html.escape(file_path),
                "data_hash": item["shorthash"],
                "action_list_item_action_leading": "<i class='tree-list-item-action-chevron'></i>",
                "action_list_item_visual_leading": "🗎",
                "action_list_item_label": canonical_name,
                "action_list_item_visual_trailing": "",
                "action_list_item_action_trailing": action_buttons,
            }
        )
        btn = _TREE_LABEL_RE.sub(lambda m: f"{m.group(1)}{leaf_label}{m.group(3)}", btn, count=1)
        return f"<li class='tree-list-item tree-list-item--subitem' data-tree-entry-type='file'>{btn}</li>"

    def create_tree_view_html(self, tabname: str) -> str:
        nested_tree: dict[str, Any] = {}
        for item in self.items.values():
            parts = item["name"].split("/")
            curr = nested_tree
            for p in parts[:-1]:
                node = curr.setdefault(p, {"_item": None, "_children": {}})
                curr = node["_children"]
            leaf_node = curr.setdefault(parts[-1], {"_item": None, "_children": {}})
            leaf_node["_item"] = item

        if not nested_tree:
            return ""

        def _build_tree(data: dict[str, Any], current_dir: str = "") -> str | None:
            if not data:
                return None
            dir_li: list[str] = []
            file_li: list[str] = []
            for k, node in sorted(data.items(), key=lambda x: shared.natural_sort_key(x[0])):
                sub_path = f"{current_dir}/{k}" if current_dir else k
                if node["_children"]:
                    sub_content = _build_tree(node["_children"], sub_path)
                    dir_html = self.create_tree_dir_item_html(tabname, sub_path, sub_content)
                    if dir_html:
                        dir_li.append(dir_html)
                if node["_item"] is not None:
                    file_li.append(self.create_tree_file_item_html(tabname, sub_path, node["_item"]))
            return "".join(dir_li) + "".join(file_li)

        res = _build_tree(nested_tree)
        return f"<ul class='tree-list tree-list--tree'>{res}</ul>" if res else ""

    def create_dirs_view_html(self, tabname: str) -> str:
        add_leading_slash = bool(getattr(shared.opts, "extra_networks_dir_button_function", False))
        all_dirs = [""] + [f"/{d}" if add_leading_slash and not d.startswith("/") else d for d in (self.subdirs or [])]
        buttons = [
            (
                f"<button class='lg secondary gradio-button custom-button{' search-all' if subdir == '' else ''}' "
                f"onclick='extraNetworksSearchButton(\"{tabname}\", \"{self.extra_networks_tabname}\", event)'>"
                f"{html.escape(subdir if subdir != '' else 'all')}</button>"
            )
            for subdir in all_dirs
        ]
        return "".join(buttons)


def selection_sequence(
    use_wild_path: bool,
    selected_wildcard: list[str] | None,
    selected_wild_path: str | None,
) -> list[str]:
    wild_paths = collect_gallery_cards()

    if use_wild_path:
        clean_prefix = (selected_wild_path or "").strip().lower().rstrip("/")
        if not clean_prefix:
            return []
        return [
            item
            for item in wild_paths
            if item.lower() == clean_prefix or item.lower().startswith(clean_prefix + "/")
        ]

    if selected_wildcard:
        selected_set = set(selected_wildcard)
        return [item for item in wild_paths if item in selected_set]

    return []


def btn_count_wildcards(use_wild_path: bool, selected_wildcard: list[str] | None, selected_wild_path: str | None):
    selected = selection_sequence(use_wild_path, selected_wildcard, selected_wild_path)
    if not selected:
        return gr.update(value=_format_status("No wildcards selected.", is_error=True))
    with_preview = sum(1 for w in selected if find_card_previews(w))
    return gr.update(
        value=_format_status(
            f"Selected {len(selected)} wildcards ({with_preview} with previews, {len(selected) - with_preview} missing)."
        )
    )


def btn_collect_previews(use_wild_path: bool, selected_wildcard: list[str] | None, selected_wild_path: str | None):
    selected = selection_sequence(use_wild_path, selected_wildcard, selected_wild_path)
    if not selected:
        return gr.update(value=_format_status("No wildcards selected.", is_error=True))
    return gr.update(value=_format_status(collect_previews(wildpath_selector=selected)))


def btn_delete_previews(
    use_wild_path: bool,
    selected_wildcard: list[str] | None,
    selected_wild_path: str | None,
    confirm_delete: bool,
):
    selected = selection_sequence(use_wild_path, selected_wildcard, selected_wild_path)
    if not selected:
        return gr.update(value=_format_status("No wildcards selected.", is_error=True)), gr.update(value=False)
    if not confirm_delete:
        return (
            gr.update(value=_format_status("Enable 'Confirm Delete' before deleting previews.", is_error=True)),
            gr.update(value=False),
        )
    msg = delete_previews(wildpath_selector=selected)
    if _cards_page_instance is not None:
        _cards_page_instance.lister.reset()
    return gr.update(value=_format_status(msg)), gr.update(value=False)


def btn_optimize_previews(use_wild_path: bool, selected_wildcard: list[str] | None, selected_wild_path: str | None):
    if not _optimize_lock.acquire(blocking=False):
        yield gr.update(value=_format_status("Preview optimization is already running.", is_error=True))
        return

    try:
        optimized_count = 0
        skipped_count = 0
        failed_count = 0

        selected = selection_sequence(use_wild_path, selected_wildcard, selected_wild_path)
        image_files: list[str] = []
        if selected:
            for wpath in selected:
                image_files.extend(
                    p for p in find_card_previews(wpath) if p.lower().endswith(OPTIMIZABLE_EXTENSIONS)
                )
        elif os.path.isdir(CARDS_FOLDER):
            for root, _, files in os.walk(CARDS_FOLDER):
                for file in files:
                    if file.lower().endswith(OPTIMIZABLE_EXTENSIONS):
                        image_files.append(os.path.join(root, file))

        total_files = len(image_files)
        if total_files == 0:
            yield gr.update(value=_format_status("No preview images found to optimize."))
            return

        yield gr.update(value=_format_status(f"Scanning previews... 0% (0/{total_files})"))

        for idx, file_path in enumerate(image_files):
            try:
                resized_img = None
                _, ext = os.path.splitext(file_path)
                ext_lower = ext.lower()
                is_png = ext_lower == ".png"
                pnginfo = None
                exif = None
                icc_profile = None

                with Image.open(file_path) as img:
                    if img.width > DEFAULT_THUMBNAIL_SIZE or img.height > DEFAULT_THUMBNAIL_SIZE:
                        icc_profile = img.info.get("icc_profile")
                        if is_png:
                            pnginfo = PngImagePlugin.PngInfo()
                            for k, v in img.info.items():
                                if isinstance(v, str):
                                    pnginfo.add_text(k, v)
                        else:
                            exif = img.info.get("exif")
                        resized_img = resize_as_thumbnail(img, DEFAULT_THUMBNAIL_SIZE)
                    else:
                        skipped_count += 1

                if resized_img is not None:
                    prepared = prepare_image_for_save(resized_img, ext_lower)
                    fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(file_path), suffix=ext)
                    os.close(fd)
                    try:
                        save_kwargs: dict[str, Any] = {}
                        if icc_profile:
                            save_kwargs["icc_profile"] = icc_profile
                        if is_png:
                            if pnginfo is not None:
                                save_kwargs["pnginfo"] = pnginfo
                            prepared.save(tmp_path, **save_kwargs)
                        else:
                            save_kwargs["quality"] = 85
                            if exif:
                                save_kwargs["exif"] = exif
                            prepared.save(tmp_path, **save_kwargs)
                        os.replace(tmp_path, file_path)
                    except Exception:
                        if os.path.exists(tmp_path):
                            try:
                                os.remove(tmp_path)
                            except OSError:
                                pass
                        raise
                    optimized_count += 1
            except Exception as e:
                failed_count += 1
                logger.error("Failed to optimize preview %s: %s", file_path, e)

            if (idx + 1) % max(1, total_files // 20) == 0 or (idx + 1) == total_files:
                percent = int((idx + 1) / total_files * 100)
                yield gr.update(value=_format_status(f"Optimizing previews... {percent}% ({idx + 1}/{total_files})"))

        if _cards_page_instance is not None:
            _cards_page_instance.lister.reset()

        summary = f"Optimized {optimized_count} previews, skipped {skipped_count} already sized."
        if failed_count:
            summary += f" ({failed_count} failed — see console log.)"
        yield gr.update(value=_format_status(summary, is_error=failed_count > 0 and optimized_count == 0))
    finally:
        _optimize_lock.release()


def btn_refresh_wildcards(current_branch: str | None = None, current_wildcards: list[str] | None = None):
    if _cards_page_instance is not None:
        _cards_page_instance.refresh()
    else:
        wildcard_manager.refresh_wildcards()
        invalidate_cards_cache()

    cards = collect_gallery_cards(use_cache=False)
    branches = collect_wildcard_branches(cards)

    preserved_branch = current_branch if current_branch in branches else None
    cards_set = set(cards)
    preserved_wildcards = [w for w in (current_wildcards or []) if w in cards_set]

    dir_count = len(wildcard_manager.wildcard_dirs)
    dir_word = "directory" if dir_count == 1 else "directories"
    return (
        gr.update(choices=branches, value=preserved_branch),
        gr.update(choices=cards, value=preserved_wildcards),
        gr.update(value=_format_status(f"Refreshed {len(cards)} wildcards across {dir_count} {dir_word}.")),
    )


def btn_test_syntax(template_text: str, seed_val: int | float | None):
    if not template_text or not template_text.strip():
        return gr.update(value="")
    if not wildcard_manager.wildcards:
        wildcard_manager.refresh_wildcards()
    seed = None
    if seed_val is not None:
        seed_int = int(seed_val)
        if seed_int >= 0:
            seed = seed_int
    return gr.update(value=wildcard_manager.replace_wildcards(template_text, seed=seed))


def toggle_search_replace_box(insertion_type: str):
    return gr.update(visible=insertion_type == "SEARCH & REPLACE")


def toggle_wildpath_box(toggle_status: bool):
    return (
        gr.update(visible=toggle_status),
        gr.update(visible=not toggle_status),
    )


class Script(scripts.Script):
    def title(self):
        return "SD Forge Wildcards Preview Manager"

    def show(self, is_img2img):
        return not is_img2img

    def ui(self, is_img2img):
        with gr.Column(elem_classes=["sd_forge_wildcards_preview_manager_container"]):
            use_wild_path = gr.Checkbox(
                label="Use Wildcard Branch Selector",
                value=False,
                elem_classes=["sd_forge_wildcards_checkbox_container"],
            )
            selected_wild_path = gr.Dropdown(
                label="Wildcard Parent Branch",
                choices=collect_wildcard_branches(),
                interactive=True,
                info="Select the wildcard parent branch to process",
                visible=False,
            )
            selected_wildcard = gr.Dropdown(
                label="Wildcards",
                interactive=True,
                choices=collect_gallery_cards(),
                multiselect=True,
            )

            with gr.Row():
                insertion_type = gr.Dropdown(
                    choices=["AFTER", "BEFORE", "SEARCH & REPLACE"],
                    label="Wildcard Insertion Method",
                    value="AFTER",
                    interactive=True,
                    info="Choose how and where to insert the wildcard within the prompt",
                )
                replace_str_opt = gr.Textbox(
                    label="Search & Replace Text",
                    interactive=True,
                    info="Replace matching placeholder text in the prompt with each wildcard",
                    visible=False,
                )

            with gr.Row():
                task_override = gr.Checkbox(
                    label="Override Existing Previews",
                    value=False,
                    elem_classes=["sd_forge_wildcards_checkbox"],
                )
                skip_save_samples = gr.Checkbox(
                    label="Skip Saving Full-Res Outputs",
                    value=True,
                    elem_classes=["sd_forge_wildcards_checkbox"],
                )
                keep_fixed_seed = gr.Checkbox(
                    label="Keep Fixed Seed",
                    value=True,
                    elem_classes=["sd_forge_wildcards_checkbox"],
                )

            with gr.Accordion(open=False, label="Actions"):
                with gr.Column():
                    with gr.Row(elem_classes=["sd_forge_wildcards_actions_row"]):
                        act_refresh = gr.Button(value="🔄 Refresh List", elem_classes=["sd_forge_wildcards_btn"])
                        act_count = gr.Button(value="📊 Count Selected", elem_classes=["sd_forge_wildcards_btn"])
                        act_collect = gr.Button(value="📥 Collect Previews", elem_classes=["sd_forge_wildcards_btn"])
                        act_optimize = gr.Button(value="⚡ Optimize Previews", elem_classes=["sd_forge_wildcards_btn"])
                        act_delete = gr.Button(
                            value="🗑️ Delete Previews",
                            elem_classes=["sd_forge_wildcards_btn", "sd_forge_wildcards_ngbutton"],
                        )
                    confirm_delete = gr.Checkbox(
                        label="Confirm Delete (required to delete selected previews)",
                        value=False,
                        elem_classes=["sd_forge_wildcards_checkbox"],
                    )
                    act_msg = gr.Markdown(
                        value=LOG_PREFIX,
                        elem_id="sd_forge_wildcards_notif_area",
                        elem_classes=["sd_forge_wildcards_notif_area"],
                    )

            with gr.Accordion(open=False, label="Syntax Tester"):
                with gr.Column():
                    test_input = gr.Textbox(
                        label="Template",
                        placeholder="e.g. ${c=__colors__} {3::coat|1::cloak}, __1-2$$lighting/*__",
                        lines=2,
                        interactive=True,
                    )
                    with gr.Row():
                        test_seed = gr.Number(label="Seed (-1 = random)", value=-1, precision=0, interactive=True)
                        test_roll = gr.Button(value="Roll Preview", elem_classes=["sd_forge_wildcards_btn"])
                    test_output = gr.Textbox(label="Expanded Result", lines=2, interactive=False)

        use_wild_path.change(
            fn=toggle_wildpath_box,
            inputs=use_wild_path,
            outputs=[selected_wild_path, selected_wildcard],
        )
        insertion_type.change(
            fn=toggle_search_replace_box,
            inputs=insertion_type,
            outputs=replace_str_opt,
        )
        act_refresh.click(
            btn_refresh_wildcards,
            inputs=[selected_wild_path, selected_wildcard],
            outputs=[selected_wild_path, selected_wildcard, act_msg],
        )
        act_collect.click(
            btn_collect_previews,
            inputs=[use_wild_path, selected_wildcard, selected_wild_path],
            outputs=act_msg,
        )
        act_count.click(
            btn_count_wildcards,
            inputs=[use_wild_path, selected_wildcard, selected_wild_path],
            outputs=act_msg,
        )
        act_delete.click(
            btn_delete_previews,
            inputs=[use_wild_path, selected_wildcard, selected_wild_path, confirm_delete],
            outputs=[act_msg, confirm_delete],
        )
        act_optimize.click(
            btn_optimize_previews,
            inputs=[use_wild_path, selected_wildcard, selected_wild_path],
            outputs=act_msg,
        )
        test_roll.click(
            btn_test_syntax,
            inputs=[test_input, test_seed],
            outputs=test_output,
        )

        return [
            selected_wild_path,
            task_override,
            replace_str_opt,
            selected_wildcard,
            use_wild_path,
            insertion_type,
            skip_save_samples,
            keep_fixed_seed,
        ]

    def run(
        self,
        p,
        selected_wild_path,
        task_override,
        replace_str_opt,
        selected_wildcard,
        use_wild_path,
        insertion_type,
        skip_save_samples=True,
        keep_fixed_seed=True,
    ):
        selected_wild_paths = selection_sequence(use_wild_path, selected_wildcard, selected_wild_path)
        return txt2img_process(
            p,
            selected_wild_paths,
            replace_str_opt=replace_str_opt,
            task_override=task_override,
            insertion_type=insertion_type,
            skip_save_samples=skip_save_samples,
            keep_fixed_seed=keep_fixed_seed,
        )


def _register_settings() -> None:
    section = ("sd_forge_wildcards", "SD Forge Wildcards")
    shared.opts.add_option(
        "sfw_extra_wildcard_dirs",
        shared.OptionInfo(
            "",
            "Additional wildcard directories",
            gr.Textbox,
            {"lines": 2, "placeholder": "One directory path per line (or semicolon-separated)"},
            section=section,
        ).info("Extra folders scanned alongside extensions/sd-forge-wildcards/wildcards/. Refresh Wildcards after changing."),
    )


def _register_cards_page() -> None:
    global _cards_page_instance
    _cards_page_instance = SdForgeWildcardsCards()
    register_page(_cards_page_instance)


script_callbacks.on_ui_settings(_register_settings)
script_callbacks.on_before_ui(_register_cards_page)
