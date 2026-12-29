"""Read each CLI's model and effort list. The installed runner carries the same readers."""
from homebase.bot_runner import (  # noqa: F401
    READERS,
    RUNNER_EFFORTS,
    ListError,
    cli_version,
    parse_agy_models,
    parse_claude_initialize,
    parse_codex_model_pages,
    parse_grok_model_state,
    parse_grok_models_text,
    public_model_list,
    read_antigravity,
    read_claude,
    read_codex,
    read_grok,
    read_own_model_list,
)


# Short model dropdowns. The CLI list stays complete; these fields only say which
# entries belong in front and which sit behind "Show all".
import re as _re

_EFFORT_WORDS = ("low", "medium", "high", "xhigh", "max")
_SIZE_WORDS = ("mini", "nano", "code")
_ID_OK = _re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")


def _tokens(model_id: str) -> list[str]:
    return [part for part in _re.split(r"[-_]", model_id.lower()) if part]


def _version_piece(token: str):
    if _re.fullmatch(r"\d+(?:\.\d+)*", token):
        return tuple(int(bit) for bit in token.split("."))
    match = _re.fullmatch(r"[kv](\d+(?:\.\d+)*)", token)
    if match:
        return tuple(int(bit) for bit in match.group(1).split("."))
    match = _re.fullmatch(r"(\d+)p(\d+)", token)
    if match:
        return (int(match.group(1)), int(match.group(2)))
    return None


def _is_date(token: str) -> bool:
    return bool(_re.fullmatch(r"\d{8}", token) or _re.fullmatch(r"\d{4}", token))


def _split_effort(model_id: str) -> tuple[str, str]:
    parts = model_id.split("-")
    if len(parts) > 1 and parts[-1].lower() in _EFFORT_WORDS:
        return "-".join(parts[:-1]), parts[-1].lower()
    return model_id, ""


def _describe(model_id: str) -> dict:
    base, effort = _split_effort(model_id)
    family = []
    version = []
    dated = False
    size_variant = False
    for token in _tokens(base):
        if _is_date(token):
            dated = True
            continue
        piece = _version_piece(token)
        if piece is not None:
            version.extend(piece)
            continue
        if token in _SIZE_WORDS:
            size_variant = True
            continue
        family.append(token)
    return {
        "id": model_id,
        "base": base,
        "effort": effort,
        "family": tuple(family),
        "version": tuple(version),
        "dated": dated,
        "size_variant": size_variant,
    }


def _newer(left: tuple, right: tuple) -> bool:
    """True when left is a strictly newer version than right. Missing parts count as older."""
    width = max(len(left), len(right))
    a = left + (-1,) * (width - len(left))
    b = right + (-1,) * (width - len(right))
    return a > b


def _alias_of(info: dict, others: list[dict]) -> bool:
    if info["version"] or info["dated"] or info["effort"] or "-" in info["id"] or len(info["family"]) != 1:
        return False
    word = info["family"][0]
    return any(word in other["family"] and other["id"] != info["id"] for other in others)


def short_model_list(models, default_model: str = "") -> dict:
    """Pick the short front of a CLI model list.

    Returns short_models and more_models. If the list cannot be grouped safely,
    short_models is the whole list and more_models is empty. When more than
    FRONT_LIMIT entries would be in front, only the default and the newest
    model of each other maker stay in front.
    """
    models = [m for m in (models or []) if isinstance(m, str)]
    whole = {"short_models": list(models), "more_models": []}
    if len(models) < 2:
        return whole
    if any(not _ID_OK.fullmatch(m) for m in models):
        return whole
    try:
        described = [_describe(m) for m in models]
    except Exception:
        return whole
    if any(not item["family"] for item in described):
        return whole

    by_id = {item["id"]: item for item in described}
    default_effort = ""
    if default_model in by_id:
        default_effort = by_id[default_model]["effort"]

    # Effort suffixes of the same base are duplicates. Keep one representative.
    groups: dict[str, list[dict]] = {}
    for item in described:
        if item["effort"]:
            groups.setdefault(item["base"], []).append(item)
    hidden = set()
    representatives = {}
    for base, members in groups.items():
        efforts = {item["effort"] for item in members}
        if len(members) < 2 or len(efforts) < 2:
            continue
        chosen = None
        if default_model and any(item["id"] == default_model for item in members):
            chosen = default_model
        elif default_effort:
            chosen = next((item["id"] for item in members if item["effort"] == default_effort), None)
        if chosen is None:
            chosen = members[0]["id"]
        representatives[base] = chosen
        for item in members:
            if item["id"] != chosen:
                hidden.add(item["id"])

    remaining = [item for item in described if item["id"] not in hidden]
    aliases = [item for item in remaining if _alias_of(item, described)]
    alias_words = {item["family"][0] for item in aliases}
    if alias_words:
        for item in remaining:
            if item in aliases:
                continue
            if alias_words.intersection(item["family"]):
                hidden.add(item["id"])

    remaining = [item for item in described if item["id"] not in hidden]
    families: dict[tuple, list[dict]] = {}
    for item in remaining:
        families.setdefault(item["family"], []).append(item)

    for family, members in families.items():
        undated = [item for item in members if not item["dated"]]
        if undated:
            for item in members:
                if item["dated"]:
                    hidden.add(item["id"])
        plain = [item for item in members if not item["size_variant"] and item["id"] not in hidden]
        if plain:
            for item in members:
                if item["size_variant"]:
                    hidden.add(item["id"])
        candidates = [item for item in members if item["id"] not in hidden]
        if len(candidates) < 2:
            continue
        best = candidates[0]
        for item in candidates[1:]:
            if _newer(item["version"], best["version"]):
                best = item
        # If no candidate has a version and they are not the same id, keep them all:
        # there is no safe newest.
        if all(not item["version"] for item in candidates) and len({item["id"] for item in candidates}) > 1:
            continue
        for item in candidates:
            if item["id"] != best["id"]:
                hidden.add(item["id"])

    if default_model in models:
        hidden.discard(default_model)

    short = []
    if default_model in models:
        short.append(default_model)
    for model in models:
        if model in hidden or model in short:
            continue
        short.append(model)
    if not short:
        return whole
    # At most FRONT_LIMIT in front: keep the default and the newest of each maker.
    if len(short) > FRONT_LIMIT:
        short = _cap_by_maker(short, default_model)
    more = [model for model in models if model not in short]
    # Nothing was grouped away, or grouping removed everything useful.
    if not more:
        return {"short_models": list(models), "more_models": []}
    return {"short_models": short, "more_models": more}


FRONT_LIMIT = 10


def _maker(model_id: str) -> str:
    """The maker is the first word of the model name."""
    tokens = _tokens(model_id)
    return tokens[0] if tokens else model_id.lower()


def _cap_by_maker(short: list[str], default_model: str) -> list[str]:
    """Keep the default first, then the newest model of each other maker, at most FRONT_LIMIT."""
    lead = default_model if default_model in short else short[0]
    lead_maker = _maker(lead)
    newest: dict[str, str] = {}
    order: list[str] = []
    for model in short:
        if model == lead:
            continue
        maker = _maker(model)
        if maker == lead_maker:
            continue
        if maker not in newest:
            newest[maker] = model
            order.append(maker)
            continue
        # On equal versions the earlier entry in the CLI's own order stays.
        if _newer(_describe(model)["version"], _describe(newest[maker])["version"]):
            newest[maker] = model
    front = [lead] + [newest[maker] for maker in order]
    return front[:FRONT_LIMIT]


def has_effort_variants(models) -> bool:
    """True when at least one base id appears with 2+ distinct effort suffixes."""
    seen: dict[str, set[str]] = {}
    for m in models or ():
        if not isinstance(m, str):
            continue
        base, effort = _split_effort(m)
        if effort:
            efforts = seen.setdefault(base, set())
            efforts.add(effort)
            if len(efforts) >= 2:
                return True
    return False


def match_saved_model(saved: str, models) -> str:
    """Return the list entry a saved model refers to, or "" if it is already listed or unknown.

    Matches either an effort-suffixed saved id whose base model is listed (e.g. gemini-4-neon-xhigh -> gemini-4-neon),
    or a saved full id matching a short family alias the CLI lists when exactly one alias is a token of the saved id.
    """
    models = [m for m in (models or []) if isinstance(m, str)]
    if not saved or saved in models:
        return ""
    base, effort = _split_effort(saved)
    if effort and base in models:
        return base
    saved_tokens = set(_tokens(saved))
    hits = []
    for model in models:
        info = _describe(model)
        if _alias_of(info, [_describe(m) for m in models]) and info["family"][0] in saved_tokens:
            hits.append(model)
    if len(hits) == 1:
        return hits[0]
    return ""


def with_short_models(payload: dict, saved: str = "") -> dict:
    """Copy a model-list payload and add short_models / more_models and card labels."""
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    grouped = short_model_list(out.get("models") or [], out.get("default_model") or "")
    out["short_models"] = grouped["short_models"]
    out["more_models"] = grouped["more_models"]
    out["model_labels"] = model_labels(
        out.get("models") or [], out.get("names") or {}, out.get("resolved") or {}, saved or "")
    return out


def _version_text(version: tuple) -> str:
    return ".".join(str(bit) for bit in version)


def _pretty_from_id(model_id: str, short: str) -> str:
    """Versioned name built from the id itself, starting at the short name."""
    info = _describe(model_id)
    family = list(info["family"])
    if short in family:
        family = family[family.index(short):]
    words = [word[:1].upper() + word[1:] for word in family]
    version = _version_text(info["version"])
    if version:
        words.append(version)
    return " ".join(words)


def _cli_name(model_id: str, names: dict) -> str:
    label = str((names or {}).get(model_id) or "").strip()
    if not label or label == model_id:
        return ""
    # A Default row names the choice, not the model it resolves to.
    if label.casefold().startswith("default"):
        return ""
    return label


def _has_version(text: str) -> bool:
    return any(ch.isdigit() for ch in text)


def model_label(model_id: str, models, names=None, resolved=None) -> str:
    """One card label: the short name, then the versioned name beside it.

    Both parts come from the CLI list: an alias the CLI lists, the id it resolves
    to, and the display name it gives. Nothing here is a kept table of names.
    """
    models = [m for m in (models or []) if isinstance(m, str)]
    names = names if isinstance(names, dict) else {}
    resolved = resolved if isinstance(resolved, dict) else {}
    if not model_id:
        return ""
    described = [_describe(m) for m in models]
    aliases = [m for m, info in zip(models, described) if _alias_of(info, described)]
    if model_id in aliases:
        short = model_id
    else:
        matched = match_saved_model(model_id, models)
        short = matched if matched in aliases else ""
        if not short and model_id in models:
            short = ""
        if not short:
            family = list(_describe(model_id)["family"])
            short = family[-1] if family else model_id
    pretty = _cli_name(model_id, names)
    if not pretty and model_id not in aliases:
        matched = match_saved_model(model_id, models)
        if matched and matched not in aliases:
            pretty = _cli_name(matched, names)
    if not pretty and model_id in aliases:
        target = resolved.get(model_id) or ""
        pretty = _cli_name(target, names) if target else ""
        if not pretty and target:
            pretty = _pretty_from_id(target, short)
    if not pretty and model_id not in aliases:
        # A saved full id can share the alias display name when it is the id that alias resolves to.
        alias = short if short in aliases else ""
        target = resolved.get(alias) or ""
        if alias and target == model_id:
            pretty = _cli_name(alias, names) or _cli_name(target, names)
        if not pretty and _describe(model_id)["version"]:
            pretty = _pretty_from_id(model_id, short)
    # An alias display name with no version ("Opus") should not hide the resolved id's version.
    if pretty and not _has_version(pretty):
        target = resolved.get(model_id) or ""
        if model_id not in aliases:
            alias = short if short in aliases else ""
            target = resolved.get(alias) or model_id
        versioned = _pretty_from_id(target or model_id, short)
        if _has_version(versioned):
            pretty = versioned
    if pretty and pretty.casefold() != short.casefold():
        return f"{short}, {pretty}"
    return short or model_id


def model_labels(models, names=None, resolved=None, saved: str = "") -> dict:
    """Labels for every listed model, plus the saved name when it is not listed."""
    models = [m for m in (models or []) if isinstance(m, str)]
    labels = {model: model_label(model, models, names, resolved) for model in models}
    if saved and saved not in labels:
        labels[saved] = model_label(saved, models, names, resolved)
    return labels
