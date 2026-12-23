import fnmatch
import math
import os
import random
import re
from typing import Any

from .logger import logger

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML is pinned in Forge Neo
    yaml = None


class WildcardManager:
    SAMP_INNER_PATTERN = re.compile(
        r"^(?P<plus>\+?)(?P<min>\d+)(?:-(?P<max>\d+))?\$\$(?:(?P<sep>[^\n$]*?)\$\$)?(?P<key>.+)$"
    )
    VARIANT_SAMP_PREFIX = re.compile(
        r"^\s*(?P<plus>\+?)(?P<min>\d+)(?:-(?P<max>\d+))?\$\$(?:(?P<sep>[^$|{}]*?)\$\$)?(?P<rest>.*)$",
        re.DOTALL,
    )
    VAR_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")

    def __init__(self, check_default_paths: bool = True, extra_dirs: list[str] | None = None):
        self._check_default_paths = check_default_paths
        self._explicit_extra_dirs = list(extra_dirs) if extra_dirs else []
        self.wildcards: dict[str, str | list[str]] = {}
        self.wildcard_sources: dict[str, dict[str, Any]] = {}
        self.short_keys: dict[str, str] = {}
        self.ambiguous_keys: set[str] = set()
        self.wildcard_dirs: list[str] = []
        self.hidden_wildcards: set[str] = set()
        self._txt_cache: dict[str, tuple[int, list[str]]] = {}
        self._yaml_mtimes: dict[str, int] = {}

        if check_default_paths:
            self.find_wildcard_dirs()
        elif self._explicit_extra_dirs:
            self.wildcard_dirs = self._dedupe_dirs(self._explicit_extra_dirs)

        self.refresh_wildcards()

    @staticmethod
    def _dedupe_dirs(candidates: list[str]) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for raw in candidates:
            if not raw:
                continue
            expanded = os.path.abspath(os.path.expanduser(str(raw).strip()))
            if not os.path.isdir(expanded):
                continue
            norm = os.path.normcase(expanded)
            if norm not in seen:
                seen.add(norm)
                result.append(expanded)
        return result

    def _get_configured_extra_dirs(self) -> list[str]:
        try:
            from modules import shared

            raw = getattr(shared.opts, "sfw_extra_wildcard_dirs", "") or ""
        except Exception:
            raw = ""

        if not raw:
            return []
        parts = re.split(r"[\r\n;]+", str(raw))
        return [p.strip() for p in parts if p.strip()]

    def find_wildcard_dirs(self) -> list[str]:
        candidates: list[str] = []
        try:
            current_script_dir = os.path.dirname(os.path.abspath(__file__))
            ext_root = os.path.dirname(current_script_dir)
            candidates.append(os.path.join(ext_root, "wildcards"))
        except Exception as e:
            logger.error("Error resolving local wildcards directory: %s", e)

        candidates.extend(self._explicit_extra_dirs)
        candidates.extend(self._get_configured_extra_dirs())
        self.wildcard_dirs = self._dedupe_dirs(candidates)
        return self.wildcard_dirs

    def _rebuild_short_keys(
        self,
        wildcards_map: dict[str, str | list[str]],
        hidden_set: set[str],
    ) -> tuple[dict[str, str], set[str]]:
        short_keys: dict[str, str] = {}
        ambiguous: set[str] = set()
        ordered_keys = sorted(wildcards_map.keys(), key=lambda k: (k in hidden_set, k))
        for full_key in ordered_keys:
            short = full_key.split("/")[-1]
            if short in short_keys:
                ambiguous.add(short)
            else:
                short_keys[short] = full_key
        return short_keys, ambiguous

    @staticmethod
    def _stat_source(filepath: str, source_type: str) -> dict[str, Any]:
        try:
            st = os.stat(filepath)
            mtime = st.st_mtime
            ctime = st.st_ctime
        except OSError:
            mtime = 0.0
            ctime = 0.0
        return {
            "filepath": filepath,
            "type": source_type,
            "mtime": mtime,
            "ctime": ctime,
        }

    def refresh_wildcards(self) -> None:
        if self._check_default_paths:
            self.find_wildcard_dirs()

        new_wildcards: dict[str, str | list[str]] = {}
        new_sources: dict[str, dict[str, Any]] = {}
        new_hidden: set[str] = set()
        new_yaml_mtimes: dict[str, int] = {}

        for root_dir in self.wildcard_dirs:
            if not os.path.isdir(root_dir):
                continue
            for root, dirs, files in os.walk(root_dir):
                dirs.sort()
                files.sort()
                for file in files:
                    lower = file.lower()
                    if not (lower.endswith(".txt") or lower.endswith(".yaml") or lower.endswith(".yml")):
                        continue
                    full_path = os.path.join(root, file)
                    rel_path = os.path.relpath(full_path, root_dir)
                    rel_stem = os.path.splitext(rel_path)[0].replace(os.path.sep, "/")

                    if lower.endswith(".txt"):
                        new_wildcards[rel_stem] = full_path
                        new_sources[rel_stem] = self._stat_source(full_path, "txt")
                        new_hidden.discard(rel_stem)
                    else:
                        self.parse_yaml_wildcard(
                            full_path,
                            target_wildcards=new_wildcards,
                            target_hidden=new_hidden,
                            target_sources=new_sources,
                            rel_stem=rel_stem,
                        )
                        try:
                            new_yaml_mtimes[full_path] = os.stat(full_path).st_mtime_ns
                        except OSError:
                            pass

        short_keys, ambiguous = self._rebuild_short_keys(new_wildcards, new_hidden)

        self.wildcards = new_wildcards
        self.wildcard_sources = new_sources
        self.hidden_wildcards = new_hidden
        self.short_keys = short_keys
        self.ambiguous_keys = ambiguous
        self._txt_cache = {}
        self._yaml_mtimes = new_yaml_mtimes

    def _reload_yaml_if_stale(self, filepath: str) -> None:
        if not filepath or filepath not in self._yaml_mtimes:
            return
        try:
            current_mtime = os.stat(filepath).st_mtime_ns
        except OSError:
            self.refresh_wildcards()
            return
        if current_mtime != self._yaml_mtimes[filepath]:
            self.refresh_wildcards()

    def parse_yaml_wildcard(
        self,
        filepath: str,
        target_wildcards: dict[str, str | list[str]] | None = None,
        target_hidden: set[str] | None = None,
        target_sources: dict[str, dict[str, Any]] | None = None,
        rel_stem: str | None = None,
    ) -> set[str]:
        if target_wildcards is None:
            target_wildcards = self.wildcards
        if target_hidden is None:
            target_hidden = self.hidden_wildcards
        if target_sources is None:
            target_sources = self.wildcard_sources

        added_keys: set[str] = set()
        if yaml is None:
            logger.error("PyYAML is not installed; cannot load YAML wildcard %s", filepath)
            return added_keys

        source_meta = self._stat_source(filepath, "yaml")
        try:
            with open(filepath, "r", encoding="utf-8-sig") as f:
                data = yaml.safe_load(f)
            if isinstance(data, dict):
                self._flatten_yaml_dict(
                    data,
                    prefix="",
                    target_wildcards=target_wildcards,
                    target_hidden=target_hidden,
                    target_sources=target_sources,
                    source_meta=source_meta,
                    added_keys=added_keys,
                )
            elif isinstance(data, list):
                key = rel_stem or os.path.splitext(os.path.basename(filepath))[0]
                values = self._clean_yaml_list(data)
                target_wildcards[key] = values
                target_sources[key] = source_meta
                target_hidden.discard(key)
                added_keys.add(key)
        except Exception as e:
            logger.error("Error parsing YAML wildcard %s: %s", filepath, e)

        return added_keys

    @staticmethod
    def _clean_yaml_list(items: list[Any]) -> list[str]:
        cleaned: list[str] = []
        for item in items:
            if item is None or isinstance(item, (dict, list)):
                continue
            text = str(item).strip()
            if text:
                cleaned.append(text)
        return cleaned

    def _flatten_yaml_dict(
        self,
        data: dict[Any, Any],
        prefix: str = "",
        target_wildcards: dict[str, str | list[str]] | None = None,
        target_hidden: set[str] | None = None,
        target_sources: dict[str, dict[str, Any]] | None = None,
        source_meta: dict[str, Any] | None = None,
        added_keys: set[str] | None = None,
    ) -> list[str]:
        if target_wildcards is None:
            target_wildcards = self.wildcards
        if target_hidden is None:
            target_hidden = self.hidden_wildcards
        if target_sources is None:
            target_sources = self.wildcard_sources

        all_values: list[str] = []
        for key, value in data.items():
            key_str = str(key).strip()
            if not key_str:
                continue
            current_key = f"{prefix}/{key_str}" if prefix else key_str

            if isinstance(value, list):
                serialized_list = self._clean_yaml_list(value)
                target_wildcards[current_key] = serialized_list
                if source_meta is not None:
                    target_sources[current_key] = source_meta
                target_hidden.discard(current_key)
                if added_keys is not None:
                    added_keys.add(current_key)
                all_values.extend(serialized_list)
            elif isinstance(value, dict):
                child_values = self._flatten_yaml_dict(
                    value,
                    current_key,
                    target_wildcards=target_wildcards,
                    target_hidden=target_hidden,
                    target_sources=target_sources,
                    source_meta=source_meta,
                    added_keys=added_keys,
                )
                all_values.extend(child_values)
            elif value is not None:
                scalar_text = str(value).strip()
                if scalar_text:
                    target_wildcards[current_key] = [scalar_text]
                    if source_meta is not None:
                        target_sources[current_key] = source_meta
                    target_hidden.discard(current_key)
                    if added_keys is not None:
                        added_keys.add(current_key)
                    all_values.append(scalar_text)

        if prefix and all_values:
            if prefix not in target_wildcards:
                target_wildcards[prefix] = list(all_values)
                if source_meta is not None:
                    target_sources[prefix] = source_meta
                target_hidden.add(prefix)
                if added_keys is not None:
                    added_keys.add(prefix)
            elif prefix in target_hidden and isinstance(target_wildcards.get(prefix), list):
                target_wildcards[prefix].extend(all_values)
                if added_keys is not None:
                    added_keys.add(prefix)

        return all_values

    def resolve_key(self, key: str) -> str | None:
        if key in self.wildcards:
            return key
        if key in self.short_keys and key not in self.ambiguous_keys:
            return self.short_keys[key]
        return None

    @staticmethod
    def _is_glob_pattern(key: str) -> bool:
        return any(ch in key for ch in ("*", "?", "["))

    def resolve_glob_keys(self, pattern: str) -> list[str]:
        norm_pattern = pattern.replace("**", "*")
        candidates = sorted(k for k in self.wildcards if k not in self.hidden_wildcards)
        matches = [k for k in candidates if fnmatch.fnmatchcase(k, norm_pattern)]
        if not matches:
            lower_pat = norm_pattern.lower()
            matches = [k for k in candidates if fnmatch.fnmatchcase(k.lower(), lower_pat)]
        return matches

    def _read_txt_values(self, filepath: str) -> list[str]:
        try:
            mtime_ns = os.stat(filepath).st_mtime_ns
        except OSError as e:
            logger.error("Error stating wildcard file %s: %s", filepath, e)
            return []

        cached = self._txt_cache.get(filepath)
        if cached is not None and cached[0] == mtime_ns:
            return cached[1]

        try:
            with open(filepath, "r", encoding="utf-8-sig") as f:
                lines = [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]
            self._txt_cache[filepath] = (mtime_ns, lines)
            return lines
        except Exception as e:
            logger.error("Error reading wildcard file %s: %s", filepath, e)
            return []

    def get_wildcard_values(self, wildcard_key: str) -> list[str]:
        resolved = self.resolve_key(wildcard_key)
        if not resolved or resolved not in self.wildcards:
            return []

        src = self.wildcard_sources.get(resolved)
        if src and src.get("type") == "yaml":
            self._reload_yaml_if_stale(src.get("filepath", ""))
            resolved = self.resolve_key(wildcard_key)
            if not resolved or resolved not in self.wildcards:
                return []

        val = self.wildcards[resolved]
        if isinstance(val, list):
            return val
        if isinstance(val, str) and os.path.isfile(val):
            return self._read_txt_values(val)
        return []

    def resolve_values_for_spec(self, key: str) -> tuple[bool, list[str]]:
        if self._is_glob_pattern(key):
            matched_keys = self.resolve_glob_keys(key)
            if not matched_keys:
                return False, []
            combined: list[str] = []
            for mk in matched_keys:
                combined.extend(self.get_wildcard_values(mk))
            return True, combined

        resolved = self.resolve_key(key)
        if not resolved:
            return False, []
        return True, self.get_wildcard_values(resolved)

    def get_wildcard_info(self, wildcard_key: str, sample_limit: int = 5) -> dict[str, Any]:
        resolved = self.resolve_key(wildcard_key) or wildcard_key
        src = self.wildcard_sources.get(resolved, {})
        values = self.get_wildcard_values(resolved)
        return {
            "key": resolved,
            "filepath": src.get("filepath", ""),
            "type": src.get("type", "unknown"),
            "mtime": src.get("mtime", 0.0),
            "ctime": src.get("ctime", 0.0),
            "entry_count": len(values),
            "sample_entries": values[:sample_limit],
            "is_hidden": resolved in self.hidden_wildcards,
        }

    @staticmethod
    def _parse_weighted_item(raw: str) -> tuple[str, float]:
        if "::" in raw:
            left, right = raw.split("::", 1)
            try:
                weight = float(left.strip())
                if math.isfinite(weight):
                    return right.strip(), max(0.0, weight)
            except ValueError:
                pass
        return raw, 1.0

    @classmethod
    def _parse_weighted_list(cls, items: list[str]) -> tuple[list[str], list[float], bool]:
        clean: list[str] = []
        weights: list[float] = []
        has_custom_weights = False
        for item in items:
            text, weight = cls._parse_weighted_item(item)
            clean.append(text)
            weights.append(weight)
            if weight != 1.0:
                has_custom_weights = True
        return clean, weights, has_custom_weights

    @classmethod
    def _weighted_sample_one(cls, items: list[str], rng: Any) -> str:
        if not items:
            return ""
        clean, weights, has_custom = cls._parse_weighted_list(items)
        if has_custom:
            if sum(weights) <= 0:
                return ""
            return rng.choices(clean, weights=weights, k=1)[0]
        return rng.choice(clean)

    @classmethod
    def _weighted_sample_many(cls, items: list[str], count: int, allow_replacement: bool, rng: Any) -> list[str]:
        if not items or count <= 0:
            return []
        clean, weights, has_custom = cls._parse_weighted_list(items)
        if not has_custom:
            if allow_replacement:
                return rng.choices(clean, k=count)
            return rng.sample(clean, min(count, len(clean)))

        if sum(weights) <= 0:
            return []

        if allow_replacement:
            return rng.choices(clean, weights=weights, k=count)

        pool = [(c, w) for c, w in zip(clean, weights) if w > 0]
        k = min(count, len(pool))
        chosen: list[str] = []
        for _ in range(k):
            pool_items = [x[0] for x in pool]
            pool_weights = [x[1] for x in pool]
            idx = rng.choices(range(len(pool_items)), weights=pool_weights, k=1)[0]
            chosen.append(pool_items[idx])
            pool.pop(idx)
        return chosen

    @staticmethod
    def _find_matching_brace(text: str, open_idx: int) -> int:
        depth = 0
        i = open_idx
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == "\\" and i + 1 < n and text[i + 1] in ("\\", "{", "}", "|"):
                i += 2
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return i
            i += 1
        return -1

    @staticmethod
    def _split_top_level_options(content: str) -> list[str] | None:
        options: list[str] = []
        buf: list[str] = []
        depth = 0
        has_pipe = False
        i = 0
        n = len(content)

        while i < n:
            ch = content[i]
            if ch == "\\" and i + 1 < n and content[i + 1] in ("\\", "{", "}", "|"):
                nxt = content[i + 1]
                if depth == 0 and nxt in ("\\", "|"):
                    buf.append(nxt)
                else:
                    buf.append("\\")
                    buf.append(nxt)
                i += 2
                continue

            if ch == "{":
                depth += 1
                buf.append(ch)
            elif ch == "}":
                if depth > 0:
                    depth -= 1
                buf.append(ch)
            elif ch == "|" and depth == 0:
                has_pipe = True
                options.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
            i += 1

        if not has_pipe:
            return None

        options.append("".join(buf).strip())
        return options

    def process_variants(self, text: str, seed: int | None = None, rng: Any = None) -> str:
        if "{" not in text:
            return text

        if rng is None:
            rng = random.Random(seed) if seed is not None else random

        out: list[str] = []
        i = 0
        n = len(text)

        while i < n:
            ch = text[i]
            if ch == "\\" and i + 1 < n and text[i + 1] in ("{", "}"):
                out.append(text[i + 1])
                i += 2
                continue

            if ch == "$":
                if i + 1 < n and text[i + 1] == "{":
                    close_idx = self._find_matching_brace(text, i + 1)
                    if close_idx != -1:
                        out.append(text[i : close_idx + 1])
                        i = close_idx + 1
                        continue
                out.append(ch)
                i += 1
                continue

            if ch == "{":
                close_idx = self._find_matching_brace(text, i)
                if close_idx == -1:
                    out.append(ch)
                    i += 1
                    continue

                inner = text[i + 1 : close_idx]
                options = self._split_top_level_options(inner)
                if options is None:
                    out.append("{")
                    out.append(self.process_variants(inner, rng=rng))
                    out.append("}")
                else:
                    samp_match = self.VARIANT_SAMP_PREFIX.match(options[0]) if options else None
                    if samp_match:
                        allow_replacement = bool(samp_match.group("plus"))
                        min_c = int(samp_match.group("min"))
                        max_c = int(samp_match.group("max")) if samp_match.group("max") is not None else min_c
                        if min_c > max_c:
                            min_c, max_c = max_c, min_c
                        sep = samp_match.group("sep") if samp_match.group("sep") is not None else ", "
                        first_opt = samp_match.group("rest").strip()
                        opt_list = [first_opt, *options[1:]]
                        count = rng.randint(min_c, max_c)
                        picked = self._weighted_sample_many(opt_list, count, allow_replacement, rng)
                        resolved_parts = [self.process_variants(p, rng=rng) for p in picked]
                        out.append(sep.join(resolved_parts))
                    else:
                        chosen = self._weighted_sample_one(options, rng)
                        out.append(self.process_variants(chosen, rng=rng))

                i = close_idx + 1
                continue

            out.append(ch)
            i += 1

        return "".join(out)

    def _expand_variables_and_wildcards(
        self,
        prompt: str,
        max_depth: int,
        recursion_depth: int,
        rng: Any,
        variables: dict[str, str],
    ) -> str:
        if "${" not in prompt and "__" not in prompt:
            return prompt

        out: list[str] = []
        i = 0
        n = len(prompt)

        while i < n:
            if prompt[i] == "$" and i + 1 < n and prompt[i + 1] == "{":
                close_idx = self._find_matching_brace(prompt, i + 1)
                if close_idx != -1:
                    inner = prompt[i + 2 : close_idx]
                    if "=" in inner:
                        raw_lhs, raw_rhs = inner.split("=", 1)
                        lhs = raw_lhs.strip()
                        silent = lhs.startswith("!")
                        var_name = lhs[1:].strip() if silent else lhs
                        if self.VAR_NAME_PATTERN.match(var_name):
                            resolved_val = self.replace_wildcards(
                                raw_rhs.strip(),
                                max_depth=max_depth,
                                recursion_depth=recursion_depth + 1,
                                rng=rng,
                                variables=variables,
                            )
                            variables[var_name] = resolved_val
                            if not silent:
                                out.append(resolved_val)
                            i = close_idx + 1
                            continue
                    else:
                        var_name = inner.strip()
                        if var_name in variables:
                            out.append(variables[var_name])
                            i = close_idx + 1
                            continue

                    out.append(prompt[i : close_idx + 1])
                    i = close_idx + 1
                    continue

            if prompt[i : i + 2] == "__":
                end = prompt.find("__", i + 2)
                if end != -1:
                    candidate = prompt[i + 2 : end]
                    if candidate and "\n" not in candidate and "{" not in candidate and "}" not in candidate and "|" not in candidate:
                        expanded = self._try_expand_candidate(
                            candidate,
                            max_depth=max_depth,
                            recursion_depth=recursion_depth,
                            rng=rng,
                            variables=variables,
                        )
                        if expanded is not None:
                            out.append(expanded)
                            i = end + 2
                            continue

                out.append("__")
                i += 2
                continue

            out.append(prompt[i])
            i += 1

        return "".join(out)

    def _try_expand_candidate(
        self,
        candidate: str,
        max_depth: int,
        recursion_depth: int,
        rng: Any,
        variables: dict[str, str],
    ) -> str | None:
        samp_match = self.SAMP_INNER_PATTERN.match(candidate)
        if samp_match:
            allow_replacement = bool(samp_match.group("plus"))
            min_count = int(samp_match.group("min"))
            max_count = int(samp_match.group("max")) if samp_match.group("max") is not None else min_count
            if min_count > max_count:
                min_count, max_count = max_count, min_count
            sep = samp_match.group("sep") if samp_match.group("sep") is not None else ", "
            key = samp_match.group("key").strip()

            found, values = self.resolve_values_for_spec(key)
            if not found:
                return None

            count = rng.randint(min_count, max_count)
            if count <= 0:
                return ""
            if not values:
                return None

            choices = self._weighted_sample_many(values, count, allow_replacement, rng)
            processed_choices = [
                self.replace_wildcards(
                    c,
                    max_depth=max_depth,
                    recursion_depth=recursion_depth + 1,
                    rng=rng,
                    variables=variables,
                )
                for c in choices
            ]
            return sep.join(processed_choices)

        if "$" in candidate:
            return None

        key = candidate.strip()
        if not key:
            return None

        found, values = self.resolve_values_for_spec(key)
        if not found or not values:
            return None

        replacement = self._weighted_sample_one(values, rng)
        return self.replace_wildcards(
            replacement,
            max_depth=max_depth,
            recursion_depth=recursion_depth + 1,
            rng=rng,
            variables=variables,
        )

    def replace_wildcards(
        self,
        prompt: str,
        seed: int | None = None,
        max_depth: int = 20,
        recursion_depth: int = 0,
        rng: Any = None,
        variables: dict[str, str] | None = None,
    ) -> str:
        if not prompt or recursion_depth > max_depth:
            return prompt

        if "{" not in prompt and "__" not in prompt and "${" not in prompt:
            return prompt

        if rng is None:
            rng = random.Random(seed) if seed is not None else random

        if variables is None:
            variables = {}

        if "{" in prompt:
            prompt = self.process_variants(prompt, rng=rng)

        if "${" in prompt or "__" in prompt:
            prompt = self._expand_variables_and_wildcards(
                prompt,
                max_depth=max_depth,
                recursion_depth=recursion_depth,
                rng=rng,
                variables=variables,
            )

        return prompt


wildcard_manager = WildcardManager()
