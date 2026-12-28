"""v5.25.3 (V398): Claude Opus 5.6 and Sonnet 5.6 can be chosen; the aliases name no version."""
import re

from delegate import delegate_policy as policy
from delegate.arena_delegate import Engine


def test_v398_the_built_in_list_offers_5_6_and_the_aliases_name_no_version():
    items = policy.model_catalog(None)["claude"]
    labels = {m["id"]: m["label"] for m in items}
    assert len(labels) == len(items) and items[0]["id"] == "opus"
    assert labels["claude-opus-5-6"] == "Opus 5.6" and labels["claude-sonnet-5-6"] == "Sonnet 5.6"
    assert labels["claude-opus-5-5"] == "Opus 5.5" and labels["claude-sonnet-5-5"] == "Sonnet 5.5"
    assert not re.search(r"\d", labels["opus"] + labels["sonnet"])


def test_v398_a_5_6_answer_matches_the_alias_and_its_own_id_only():
    for tier in ("opus", "sonnet"):
        new, old = "claude-%s-5-6" % tier, "claude-%s-5-5" % tier
        assert Engine._model_matches_request("claude", tier, new)
        assert Engine._model_matches_request("claude", new, new)
        assert not Engine._model_matches_request("claude", new, old)
