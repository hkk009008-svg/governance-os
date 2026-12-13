from __future__ import annotations

from pathlib import Path

import pytest

import codex_protocol_model as model
from formal_review_support import CLAUDE_REVIEWER, CODEX_REVIEWER, frontier_line


@pytest.mark.parametrize(
    ("model_id", "family"),
    [
        ("gpt-5.6-sol", "gpt"),
        ("codex-openai-gpt-5.6-terra", "gpt"),
        ("claude-opus-5", "claude"),
        ("anthropic-claude-sonnet-5", "claude"),
        ("Gemini 3.8 Flash (High)", "gemini"),
        ("xai-grok-4.6", "grok"),
    ],
)
def test_registered_models_normalize_to_provider_family(
    model_id: str, family: str
) -> None:
    assert model.model_family(model_id) == family


@pytest.mark.parametrize(
    "model_id", ["", "future-model", " gpt-5.6-sol", "openai-claude-opus-5"]
)
def test_unknown_or_malformed_models_fail_closed(model_id: str) -> None:
    assert model.model_family(model_id) is None
    assert not model.reviewer_id_is_eligible(model_id)


def test_review_admission_distinguishes_author_and_reviewer() -> None:
    assert model.model_is_current_author("gemini-3.8-flash-high")
    assert not model.reviewer_id_is_eligible("gemini-3.8-flash-high")
    for retired in (
        "gemini-3.7-flash-high",
        "Gemini 3.7 Flash (High)",
        "codex-google-gemini-3.7-flash-high",
        "gemini-3.1-pro-high",
    ):
        assert not model.model_is_current_author(retired)
    assert not model.reviewer_id_is_eligible("claude-opus-5")
    assert not model.reviewer_id_is_eligible("gpt-5.6-sol")


def test_high_risk_pair_requires_current_different_families() -> None:
    assert model.models_are_current_review_pair("gpt-5.6-sol", CLAUDE_REVIEWER)
    assert model.models_are_current_review_pair("claude-opus-5-5", CODEX_REVIEWER)
    assert not model.models_are_current_review_pair("gpt-5.6-sol", CODEX_REVIEWER)
    assert not model.models_are_current_review_pair("gpt-5.6-sol", "gpt-5.6-terra")
    assert not model.models_are_current_review_pair(
        "gpt-5.6-sol", "gemini-3.8-flash-high"
    )


def test_risk_profiles_are_small_and_proportional() -> None:
    assert not model.review_profile_for("ordinary-local").requires_non_author_review
    assert model.review_profile_for("material-behavior").requires_exact_range
    high = model.review_profile_for("high-risk-control")
    assert high.requires_different_model and high.requires_abuse_class_assessment
    assert model.review_profile_for("external-effect").requires_live_authorization
    with pytest.raises(ValueError, match="unknown review risk class"):
        model.review_profile_for("invented")


def test_configuration_loader_fails_closed(tmp_path: Path) -> None:
    bad = tmp_path / "models.toml"
    bad.write_text("schema_version = 2\n", encoding="utf-8")
    with pytest.raises(RuntimeError):
        model.load_model_families(bad)


def test_unversioned_name_cannot_review() -> None:
    assert "claude-unlisted-test" not in model.MODEL_ID_REGISTRY
    assert model.model_family("claude-unlisted-test") == "claude"
    assert model.model_family_matches_member("claude-unlisted-test", "claude")
    assert model.model_is_current_author("claude-unlisted-test")
    assert not model.reviewer_id_is_eligible("claude-unlisted-test")
    assert model.models_are_current_review_pair("claude-unlisted-test", CODEX_REVIEWER)
    assert not model.models_are_current_review_pair("claude-unlisted-test", CLAUDE_REVIEWER)
    assert not model.models_are_current_review_pair(CODEX_REVIEWER, "claude-unlisted-test")
    assert model.model_is_current_author("gemini-9-pro-high")
    assert model.model_is_current_author("codex-openai-gpt-7-nova")


def test_prefix_admission_revives_nothing_and_admits_no_foreign_family() -> None:
    assert not model.model_is_current_author("gemini-3.7-flash-high")  # registered, retired
    assert not model.model_is_current_author("grok-5")  # family with no active author
    assert not model.model_is_current_author("openai-claude-9")  # provider conflicts
    assert model.model_family("openai-claude-9") is None
    for bare in ("claude-", "gpt-", "claudette-1", "CLAUDE-FABLE-5-2 "):
        assert not model.model_is_current_author(bare), bare


def test_family_prefix_table_fails_closed(tmp_path: Path) -> None:
    for body in (
        'schema_version = 1\n[provider_prefixes]\n"anthropic-" = "claude"\n',
        'schema_version = 1\n[provider_prefixes]\n"anthropic-" = "claude"\n'
        '[family_prefixes]\n"claude-" = "mystery"\n',
        'schema_version = 1\n[provider_prefixes]\n"anthropic-" = "claude"\n'
        '[family_prefixes]\n"claude" = "claude"\n',
    ):
        bad = tmp_path / "models.toml"
        bad.write_text(body, encoding="utf-8")
        with pytest.raises(RuntimeError, match="family_prefixes"):
            model.load_family_prefixes(bad)


def test_frontier_reviewers_are_exact_and_independent():
    for member, chosen in (("claude", CLAUDE_REVIEWER), ("codex", CODEX_REVIEWER), ("agy", "gemini-9-pro")):
        assert model.reviewer_id_is_eligible(chosen)
        assert model.model_family_matches_member(chosen, member)
        assert not model.models_are_current_review_pair(chosen, chosen)
        for suffix in ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent", "thinking"):
            assert not model.reviewer_id_is_eligible(f"{chosen}-{suffix}")
        for bad in (chosen.upper(), "codex-" + chosen, chosen + " ",
                    chosen + "[1m]", chosen + "\u200b", chosen + "-latest"):
            assert not model.reviewer_id_is_eligible(bad)
    for stale in ("opus", "gpt-6.2-astra", "gpt-5.6-sol", "claude-fable-5-1", "gpt-unlisted-test",
                  "claude-opus-4-7", "gpt-5", "gemini-3.8-flash-high"):
        assert not model.reviewer_id_is_eligible(stale)
        assert not model.models_are_current_review_pair("gemini-3.8-flash-high", stale)


@pytest.mark.parametrize("selected", ["gpt-99.1-future", "claude-future-99-1", "gemini-99-future"])
def test_new_release_uses_per_review_evidence_without_a_policy_edit(selected):
    assert selected not in model.MODEL_ID_REGISTRY
    assert model.reviewer_id_is_eligible(selected)
    assert model.model_is_historical_reviewer(selected)
    author = CODEX_REVIEWER if selected.startswith("gemini-") else "gemini-3.8-flash-high"
    assert model.models_are_current_review_pair(author, selected)
    day = "2026-12-13"
    line = frontier_line(selected, day)
    assert model.selection_problem(selected, day, (line,)) is None
    foreign = frontier_line(CLAUDE_REVIEWER if selected.startswith("gpt") else CODEX_REVIEWER, day)
    for evidence in (
        (), (line, line), (line, line.lower()), (line.replace(day, "2026-12-12"),),
        (line.replace(selected, "other"),), (line.replace("https://", "https://example.org/"),),
        (line.replace("high", " "),), (line.rsplit("|", 1)[0] + "| ",),
        (foreign.replace(foreign.split(" | ")[1], selected),),
    ):
        assert model.selection_problem(selected, day, evidence)
    assert model.selection_problem(selected, "2026-02-30", (line.replace(day, "2026-02-30"),))


def test_foreign_family_or_obsolete_pin_is_refused(tmp_path: Path) -> None:
    original = model.MODEL_FAMILIES_CONFIG.read_text(encoding="utf-8")
    for bad in ('active_families = ["claude", "gpt"]',
                'active_families = ["claude", "gpt", "grok"]',
                'active_families = ["claude", "gpt", "gemini"]\nactive_reviewer_models = ["gpt-5"]'):
        config = tmp_path / "invalid.toml"
        config.write_text(original.replace('active_families = ["claude", "gpt", "gemini"]', bad), encoding="utf-8")
        with pytest.raises(RuntimeError, match="families|unexpected"):
            model.load_review_admission(config)


def test_registered_author_requires_exact_id_but_reviewer_retirement_is_separate():
    assert model.model_is_current_author("gpt-6.3-astra")
    assert not model.model_is_current_author("GPT-6.3-ASTRA")
    assert not model.model_is_current_author("codex-gpt-6.3-astra")
    assert model.model_is_current_author("gpt-5.6-sol")
    assert not model.reviewer_id_is_eligible("gpt-5.6-sol")
