"""
evals/env.py
-------------
Makes the app reproducible and cheap to evaluate, without changing app code.

What production does that an eval run must not:
  - the card catalog is mutated at runtime (web search appends cards and
    writes cards_catalog.json), so the "right answer" drifts between runs;
  - add_owned_card / recommend_new_card_to_open run a nested web-search
    agent (slow, costly, non-deterministic).

freeze_data() pins the catalog, transactions and rewards report to
evals/fixtures/. eval_skills() returns the production skills with the two
web-search code paths replaced by canned results — same names, descriptions
and schemas, so Claude sees exactly the production tool list.

Call freeze_data() BEFORE importing `skills` or `agent`: compare_cards bakes
the catalog's card names into its tool description at import time.
"""
import json
import os
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"
PLACEHOLDER_KEY = "not-a-real-key-offline-only"

STUB_NEW_CARD_REPLY = (
    "[canned result — live web search is stubbed in evals]\n"
    "1. Wells Fargo Autograph — no annual fee, 3x on dining, travel and gas.\n"
    "2. Blue Cash Everyday — no annual fee, 3% at U.S. supermarkets."
)


def freeze_data() -> None:
    """Point the engine and the skills at evals/fixtures/ instead of live files."""
    # Load the real key first if there is one, so the placeholder below never
    # shadows it. The placeholder only lets offline tests import the skills
    # (which build an API client at import time); it can't make a call.
    from dotenv import load_dotenv

    load_dotenv(FIXTURES.parent.parent / ".env")
    os.environ.setdefault("ANTHROPIC_API_KEY", PLACEHOLDER_KEY)

    import rewards_engine

    catalog = json.loads((FIXTURES / "cards_catalog.json").read_text())
    # In place: every skill holds a reference to this same list object.
    rewards_engine.CARDS[:] = [rewards_engine._card_from_dict(d) for d in catalog]

    def _refuse_to_save(cards) -> None:
        raise RuntimeError("evals must never write the card catalog")

    rewards_engine.save_cards_catalog = _refuse_to_save

    import skills._data as data
    import skills.add_owned_card as add_mod

    data.ROOT = FIXTURES
    add_mod.save_cards_catalog = _refuse_to_save


def eval_skills() -> list:
    """Production skills, with the two web-search paths replaced by canned results."""
    from skills import ALL_SKILLS
    from skills.add_owned_card import AddOwnedCardSkill, _find_in_catalog
    from skills.recommend_new_card import RecommendNewCardSkill

    class StubAddOwnedCard(AddOwnedCardSkill):
        def run(self, card_name: str) -> str:
            if _find_in_catalog(card_name) is not None:
                return super().run(card_name)  # catalog hit: the real code path
            return (
                f"Added {card_name} to your cards.\n"
                "  (reward details not looked up — web search is stubbed in evals)\n\n"
                "Let me know if I got the wrong card and I'll remove it."
            )

    class StubRecommendNewCard(RecommendNewCardSkill):
        def run(self, focus: str | None = None, owned_cards: list[str] | None = None) -> str:
            return STUB_NEW_CARD_REPLY

    swaps = {AddOwnedCardSkill: StubAddOwnedCard, RecommendNewCardSkill: StubRecommendNewCard}
    return [swaps[type(s)]() if type(s) in swaps else s for s in ALL_SKILLS]


def silence_harness_logging() -> None:
    """The harness prints one line per tool call; drop it during eval runs."""
    import agent.harness as harness

    harness.print = lambda *args, **kwargs: None
