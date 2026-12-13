#!/usr/bin/env python3
"""Risk classes and model-family checks for formal review."""

from __future__ import annotations

import re
import tomllib
from datetime import date
from dataclasses import dataclass
from pathlib import Path


MODEL_HARNESS_PREFIXES = ("codex-", "claude-code-")
MODEL_FAMILIES_CONFIG = (
    Path(__file__).resolve().parent.parent / "config/model-families.toml"
)
MEMBER_MODEL_FAMILIES = {"codex": "gpt", "claude": "claude", "agy": "gemini"}


@dataclass(frozen=True)
class ReviewProfile:
    risk_class: str
    focused_verification: bool
    requires_non_author_review: bool
    requires_exact_range: bool
    requires_different_model: bool
    requires_abuse_class_assessment: bool
    requires_live_authorization: bool


RISK_BASED_REVIEW_PROFILES = {
    "ordinary-local": ReviewProfile(
        "ordinary-local", True, False, False, False, False, False
    ),
    "material-behavior": ReviewProfile(
        "material-behavior", True, True, True, False, False, False
    ),
    "high-risk-control": ReviewProfile(
        "high-risk-control", True, True, True, True, True, False
    ),
    "external-effect": ReviewProfile(
        "external-effect", False, False, False, False, False, True
    ),
}


def review_profile_for(risk_class: str) -> ReviewProfile:
    try:
        return RISK_BASED_REVIEW_PROFILES[risk_class]
    except KeyError as exc:
        raise ValueError(f"unknown review risk class: {risk_class}") from exc


def _load_config(config_path: Path) -> dict[str, object]:
    try:
        payload = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RuntimeError(f"model-family configuration unavailable: {exc}") from exc
    if payload.get("schema_version") != 1:
        raise RuntimeError("model-families schema_version must be 1")
    return payload


def load_model_families(
    config_path: Path = MODEL_FAMILIES_CONFIG,
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    payload = _load_config(config_path)
    tables: list[dict[str, str]] = []
    for key in ("provider_prefixes", "families", "display_aliases"):
        value = payload.get(key)
        if not isinstance(value, dict) or not value or not all(
            isinstance(name, str)
            and name
            and isinstance(family, str)
            and family
            for name, family in value.items()
        ):
            raise RuntimeError(f"model-families [{key}] must be a nonempty string table")
        tables.append(dict(value))
    prefixes, families, aliases = tables
    known_families = set(prefixes.values())
    if unknown := set(families.values()) - known_families:
        raise RuntimeError(f"model IDs use unknown families: {sorted(unknown)}")
    if unknown_aliases := set(aliases.values()) - set(families):
        raise RuntimeError(
            f"display aliases target unknown model IDs: {sorted(unknown_aliases)}"
        )
    return prefixes, families, aliases


def load_family_prefixes(config_path: Path = MODEL_FAMILIES_CONFIG) -> dict[str, str]:
    """Name prefixes that admit an unregistered point release as an author."""
    payload = _load_config(config_path)
    prefixes = payload.get("provider_prefixes")
    value = payload.get("family_prefixes")
    if not isinstance(prefixes, dict) or not isinstance(value, dict) or not value:
        raise RuntimeError("model-families [family_prefixes] must be a nonempty table")
    known = set(prefixes.values())
    for prefix, family in value.items():
        if (
            not isinstance(prefix, str) or len(prefix) < 2 or not prefix.endswith("-")
            or prefix != prefix.casefold() or family not in known
        ):
            raise RuntimeError(
                "model-families [family_prefixes] entries must map a lowercase "
                "'<name>-' prefix to a known family"
            )
    return dict(value)


def load_review_admission(
    config_path: Path = MODEL_FAMILIES_CONFIG,
) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    payload = _load_config(config_path)
    admission = payload.get("review_admission")
    families = payload.get("families")
    prefixes = payload.get("provider_prefixes")
    if not isinstance(admission, dict) or not isinstance(families, dict) or not isinstance(prefixes, dict):
        raise RuntimeError("model-families review tables are required")

    def unique_strings(key: str) -> frozenset[str]:
        value = admission.get(key)
        if (
            not isinstance(value, list)
            or not value
            or not all(isinstance(item, str) and item for item in value)
            or len(value) != len(set(value))
        ):
            raise RuntimeError(f"review_admission.{key} must be a unique nonempty list")
        return frozenset(value)

    active_families = unique_strings("active_families")
    authors = unique_strings("active_author_models")
    retired = unique_strings("retired_reviewer_models")
    if set(admission) != {"active_families", "active_author_models", "retired_reviewer_models"}:
        raise RuntimeError("unexpected review admission setting")
    if active_families != set(MEMBER_MODEL_FAMILIES.values()) or not active_families <= set(prefixes.values()):
        raise RuntimeError("review families must match the three desktop members")
    if not authors <= set(families):
        raise RuntimeError("active author models must be registered model IDs")
    if any(families.get(model) not in active_families for model in retired):
        raise RuntimeError("retired reviewer must belong to a review family")
    return active_families, authors, retired


MODEL_PROVIDER_FAMILIES, MODEL_ID_REGISTRY, MODEL_DISPLAY_ALIASES = (
    load_model_families()
)
MODEL_FAMILY_PREFIXES = load_family_prefixes()
(
    CURRENT_REVIEW_FAMILIES, CURRENT_AUTHOR_MODEL_IDS,
    RETIRED_REVIEWER_IDS,
) = load_review_admission()
# Families that have at least one active author; an unregistered point release
# of one of them may author. Reviewers are always exact IDs.
CURRENT_AUTHOR_FAMILIES = frozenset(
    MODEL_ID_REGISTRY[model] for model in CURRENT_AUTHOR_MODEL_IDS
)


def _normalize(model_id: str) -> tuple[str, str | None] | None:
    """Return (token, provider family or None) after alias and prefix stripping."""
    if not model_id or model_id != model_id.strip():
        return None
    token = MODEL_DISPLAY_ALIASES.get(model_id, model_id.casefold())
    changed = True
    while changed:
        changed = False
        for prefix in MODEL_HARNESS_PREFIXES:
            if token.startswith(prefix) and len(token) > len(prefix):
                token = token[len(prefix) :]
                changed = True
                break
    provider_family = None
    for prefix, family in MODEL_PROVIDER_FAMILIES.items():
        if token.startswith(prefix) and len(token) > len(prefix):
            provider_family = family
            token = token[len(prefix) :]
            break
    return token, provider_family


def _model_record(model_id: str) -> tuple[str, str] | None:
    """Exact registry record, or None for unknown, malformed, or conflicting IDs."""
    normalized = _normalize(model_id)
    if normalized is None:
        return None
    token, provider_family = normalized
    family = MODEL_ID_REGISTRY.get(token)
    if family is None or (provider_family is not None and provider_family != family):
        return None
    return token, family


def _prefix_family(model_id: str) -> str | None:
    """Family of an unregistered ID by name prefix; None when registered or unknown.

    Registered tokens are refused here as well as by the exact-record check
    in the callers, so a retired registry entry stays retired. Recognizing
    a family alone cannot establish reviewer eligibility or task fit.
    """
    normalized = _normalize(model_id)
    if normalized is None:
        return None
    token, provider_family = normalized
    if token in MODEL_ID_REGISTRY:
        return None
    for prefix, family in MODEL_FAMILY_PREFIXES.items():
        if token.startswith(prefix) and len(token) > len(prefix):
            if provider_family is not None and provider_family != family:
                return None
            return family
    return None


def model_family(model_id: str) -> str | None:
    record = _model_record(model_id)
    return record[1] if record else _prefix_family(model_id)


def model_family_matches_member(model_id: str, member: str) -> bool:
    return model_family(model_id) == MEMBER_MODEL_FAMILIES.get(member)


def models_are_independent(author_model: str, reviewer_model: str) -> bool:
    author = model_family(author_model)
    reviewer = model_family(reviewer_model)
    return author is not None and reviewer is not None and author != reviewer


def model_is_current_author(model_id: str) -> bool:
    if not isinstance(model_id, str) or not model_id:
        return False
    record = _model_record(model_id)
    if record:
        return model_id in CURRENT_AUTHOR_MODEL_IDS
    return model_id == model_id.casefold() and _prefix_family(model_id) in CURRENT_AUTHOR_FAMILIES


REVIEW_CATALOGS = {
    "claude": "https://platform.claude.com/docs/en/models/overview",
    "gpt": "https://developers.openai.com/api/docs/models",
    "gemini": "https://aistudio.google.com/docs/models",
}


def reviewer_id_is_eligible(model_id: str) -> bool:
    """Check an ID's spelling and family. A current approval also needs evidence."""
    if not model_is_current_author(model_id) or model_id in RETIRED_REVIEWER_IDS:
        return False
    if not re.fullmatch(
        r"(?:gpt-|gemini-|claude-(?:[a-z]+-)?)[0-9]+(?:\.[0-9]+)*(?:-[a-z0-9]+)*", model_id
    ):
        return False
    # Effort belongs in the selection record, never in a reviewer ID.
    if model_id.rsplit("-", 1)[-1] in {
        "latest", "none", "minimal", "low", "medium", "high", "xhigh",
        "max", "ultra", "persistent", "thinking",
    }:
        return False
    family = model_family(model_id)
    return family in CURRENT_REVIEW_FAMILIES and model_id.startswith(f"{family}-")


def model_is_historical_reviewer(model_id: str) -> bool:
    """Retiring an ID must not erase its existing reports or blocking findings."""
    record = _model_record(model_id)
    return bool(record and record[1] in CURRENT_REVIEW_FAMILIES) or reviewer_id_is_eligible(model_id)


def models_are_current_review_pair(author_model: str, reviewer_model: str) -> bool:
    return (
        model_is_current_author(author_model)
        and reviewer_id_is_eligible(reviewer_model)
        and models_are_independent(author_model, reviewer_model)
    )


def selection_problem(model_id: str, report_day: str, evidence: tuple[str, ...]) -> str | None:
    """Check the reviewer's attestation against the report, independent of replay time."""
    rows = [line for line in evidence if line.strip().casefold().startswith("frontier:")]
    if len(rows) != 1 or not rows[0].startswith("Frontier: "):
        return "include one Frontier line in Evidence with UTC date, ID, catalog, effort and reason"
    fields = [v.strip() for v in rows[0].removeprefix("Frontier: ").split("|")]
    if len(fields) != 5 or not all(v and v.isprintable() for v in fields):
        return "incomplete Frontier selection evidence"
    day, selected, source, effort, reason = fields
    try:
        if date.fromisoformat(day).isoformat() != report_day or day != report_day:
            return "Frontier check must match the report UTC date"
    except ValueError:
        return "invalid Frontier check date"
    if selected != model_id or source != REVIEW_CATALOGS.get(model_family(model_id)):
        return "Frontier selection must match the running reviewer ID and its official catalog"
    if (
        not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", effort)
        or effort in {"unknown", "none", "n-a"}
        or not any(c.isalpha() for c in reason)
    ):
        return "supply the actual effort setting and the reason for this Frontier selection"
    return None
