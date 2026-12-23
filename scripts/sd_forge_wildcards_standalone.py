import hashlib
from typing import Any

import modules.scripts as scripts
from sfw_utils.wildcard_manager import wildcard_manager


def derive_prompt_seed(seed: int, subseed: int | None, field_name: str) -> int:
    """Derives an independent, deterministic 64-bit RNG seed per image and prompt field."""
    sub_part = "" if subseed is None else str(int(subseed))
    payload = f"{int(seed)}:{sub_part}:{field_name}".encode("utf-8")
    return int.from_bytes(hashlib.blake2b(payload, digest_size=8).digest(), "big")


def _make_template_param(raw_list: list[str], expanded_list: list[str]) -> str | Any | None:
    """Returns a Forge Neo infotext value recording the original template(s) when modified."""
    modified_flags = [raw != exp for raw, exp in zip(raw_list, expanded_list)]
    if not any(modified_flags):
        return None

    if len(set(raw_list)) == 1 and all(modified_flags):
        return raw_list[0]

    templates = [raw if changed else None for raw, changed in zip(raw_list, modified_flags)]

    def _get_template(p: Any, index: int = 0, use_main_prompt: bool = False, **kwargs: Any) -> str | None:
        if use_main_prompt:
            global_idx = 0
        else:
            iteration = int(getattr(p, "iteration", 0) or 0)
            batch_size = int(getattr(p, "batch_size", 1) or 1)
            global_idx = iteration * batch_size + int(index or 0)
        if 0 <= global_idx < len(templates):
            return templates[global_idx]
        return templates[0] if templates else None

    return _get_template


class SdForgeWildcardsScript(scripts.Script):
    sorting_priority = -100

    def title(self):
        return "SD Forge Wildcards"

    def show(self, is_img2img):
        return scripts.AlwaysVisible

    def ui(self, is_img2img):
        return []

    @staticmethod
    def _resolve_seeds(p: Any, count: int) -> tuple[list[int], list[int] | None]:
        base_seed = int(getattr(p, "seed", 0) or 0)
        seeds = getattr(p, "all_seeds", None)
        if seeds and len(seeds) >= count:
            current_seeds = [int(seeds[i]) for i in range(count)]
        else:
            current_seeds = [base_seed + i for i in range(count)]

        subseed_strength = float(getattr(p, "subseed_strength", 0) or 0)
        subseeds = getattr(p, "all_subseeds", None)
        if subseed_strength > 0 and subseeds and len(subseeds) >= count:
            current_subseeds: list[int] | None = [int(subseeds[i]) for i in range(count)]
        else:
            current_subseeds = None

        return current_seeds, current_subseeds

    def _expand_batch(
        self,
        prompts: list[str],
        field_name: str,
        seeds: list[int],
        subseeds: list[int] | None,
        per_image_vars: list[dict[str, str]],
        reuse_raw: list[str] | None = None,
        reuse_expanded: list[str] | None = None,
    ) -> list[str]:
        expanded: list[str] = []
        can_reuse = (
            reuse_raw is not None
            and reuse_expanded is not None
            and len(reuse_raw) == len(prompts)
            and len(reuse_expanded) == len(prompts)
        )

        for i, prompt in enumerate(prompts):
            if can_reuse and prompt == reuse_raw[i]:
                expanded.append(reuse_expanded[i])
                continue

            sub = subseeds[i] if subseeds is not None else None
            derived_seed = derive_prompt_seed(seeds[i], sub, field_name)
            expanded.append(
                wildcard_manager.replace_wildcards(
                    prompt,
                    seed=derived_seed,
                    variables=per_image_vars[i],
                )
            )
        return expanded

    def process(self, p, *args):
        if not wildcard_manager.wildcards:
            wildcard_manager.refresh_wildcards()

        extra_params = getattr(p, "extra_generation_params", None)
        if isinstance(extra_params, dict):
            extra_params.pop("Wildcard prompt", None)
            extra_params.pop("Wildcard negative prompt", None)

        raw_all_prompts = list(p.all_prompts) if getattr(p, "all_prompts", None) else None
        raw_all_neg = list(p.all_negative_prompts) if getattr(p, "all_negative_prompts", None) else None

        batch_count = len(raw_all_prompts) if raw_all_prompts else (len(raw_all_neg) if raw_all_neg else 1)
        seeds, subseeds = self._resolve_seeds(p, batch_count)
        per_image_vars: list[dict[str, str]] = [{} for _ in range(batch_count)]

        expanded_prompts: list[str] | None = None
        expanded_neg: list[str] | None = None

        # 1. Positive prompts
        if raw_all_prompts:
            expanded_prompts = self._expand_batch(
                raw_all_prompts,
                field_name="prompt",
                seeds=seeds,
                subseeds=subseeds,
                per_image_vars=per_image_vars,
            )
            p.all_prompts = expanded_prompts
            p.prompt = expanded_prompts[0]
            p.main_prompt = expanded_prompts[0]

            if isinstance(extra_params, dict):
                tpl = _make_template_param(raw_all_prompts, expanded_prompts)
                if tpl is not None:
                    extra_params["Wildcard prompt"] = tpl
        else:
            raw_single = getattr(p, "prompt", None)
            if isinstance(raw_single, str) and raw_single:
                derived = derive_prompt_seed(seeds[0], subseeds[0] if subseeds else None, "prompt")
                exp_single = wildcard_manager.replace_wildcards(raw_single, seed=derived, variables=per_image_vars[0])
                p.prompt = exp_single
                p.main_prompt = exp_single
                if isinstance(extra_params, dict) and exp_single != raw_single:
                    extra_params["Wildcard prompt"] = raw_single

        # 2. Negative prompts
        if raw_all_neg:
            neg_vars = per_image_vars if len(raw_all_neg) == batch_count else [{} for _ in range(len(raw_all_neg))]
            neg_seeds, neg_subseeds = (
                (seeds, subseeds) if len(raw_all_neg) == batch_count else self._resolve_seeds(p, len(raw_all_neg))
            )
            expanded_neg = self._expand_batch(
                raw_all_neg,
                field_name="negative_prompt",
                seeds=neg_seeds,
                subseeds=neg_subseeds,
                per_image_vars=neg_vars,
            )
            p.all_negative_prompts = expanded_neg
            p.negative_prompt = expanded_neg[0]
            p.main_negative_prompt = expanded_neg[0]

            if isinstance(extra_params, dict):
                neg_tpl = _make_template_param(raw_all_neg, expanded_neg)
                if neg_tpl is not None:
                    extra_params["Wildcard negative prompt"] = neg_tpl
        else:
            raw_single_neg = getattr(p, "negative_prompt", None)
            if isinstance(raw_single_neg, str) and raw_single_neg:
                derived = derive_prompt_seed(seeds[0], subseeds[0] if subseeds else None, "negative_prompt")
                exp_single_neg = wildcard_manager.replace_wildcards(
                    raw_single_neg, seed=derived, variables=per_image_vars[0]
                )
                p.negative_prompt = exp_single_neg
                p.main_negative_prompt = exp_single_neg
                if isinstance(extra_params, dict) and exp_single_neg != raw_single_neg:
                    extra_params["Wildcard negative prompt"] = raw_single_neg

        # 3. Hires Fix prompts
        enable_hr = bool(getattr(p, "enable_hr", False))
        raw_hr_prompts = list(p.all_hr_prompts) if getattr(p, "all_hr_prompts", None) else None
        raw_hr_neg = list(p.all_hr_negative_prompts) if getattr(p, "all_hr_negative_prompts", None) else None

        if raw_hr_prompts:
            hr_seeds, hr_subseeds = (
                (seeds, subseeds)
                if len(raw_hr_prompts) == batch_count
                else self._resolve_seeds(p, len(raw_hr_prompts))
            )
            hr_vars = per_image_vars if len(raw_hr_prompts) == batch_count else [{} for _ in range(len(raw_hr_prompts))]
            expanded_hr = self._expand_batch(
                raw_hr_prompts,
                field_name="hr_prompt",
                seeds=hr_seeds,
                subseeds=hr_subseeds,
                per_image_vars=hr_vars,
                reuse_raw=raw_all_prompts,
                reuse_expanded=expanded_prompts,
            )
            p.all_hr_prompts = expanded_hr
            p.hr_prompt = expanded_hr[0]
        elif enable_hr:
            raw_single_hr = getattr(p, "hr_prompt", None)
            if isinstance(raw_single_hr, str) and raw_single_hr:
                if raw_all_prompts and raw_single_hr == raw_all_prompts[0] and expanded_prompts:
                    p.hr_prompt = expanded_prompts[0]
                else:
                    derived = derive_prompt_seed(seeds[0], subseeds[0] if subseeds else None, "hr_prompt")
                    p.hr_prompt = wildcard_manager.replace_wildcards(
                        raw_single_hr, seed=derived, variables=per_image_vars[0]
                    )

        if raw_hr_neg:
            hr_neg_seeds, hr_neg_subseeds = (
                (seeds, subseeds)
                if len(raw_hr_neg) == batch_count
                else self._resolve_seeds(p, len(raw_hr_neg))
            )
            hr_neg_vars = per_image_vars if len(raw_hr_neg) == batch_count else [{} for _ in range(len(raw_hr_neg))]
            expanded_hr_neg = self._expand_batch(
                raw_hr_neg,
                field_name="hr_negative_prompt",
                seeds=hr_neg_seeds,
                subseeds=hr_neg_subseeds,
                per_image_vars=hr_neg_vars,
                reuse_raw=raw_all_neg,
                reuse_expanded=expanded_neg,
            )
            p.all_hr_negative_prompts = expanded_hr_neg
            p.hr_negative_prompt = expanded_hr_neg[0]
        elif enable_hr:
            raw_single_hr_neg = getattr(p, "hr_negative_prompt", None)
            if isinstance(raw_single_hr_neg, str) and raw_single_hr_neg:
                if raw_all_neg and raw_single_hr_neg == raw_all_neg[0] and expanded_neg:
                    p.hr_negative_prompt = expanded_neg[0]
                else:
                    derived = derive_prompt_seed(seeds[0], subseeds[0] if subseeds else None, "hr_negative_prompt")
                    p.hr_negative_prompt = wildcard_manager.replace_wildcards(
                        raw_single_hr_neg, seed=derived, variables=per_image_vars[0]
                    )
