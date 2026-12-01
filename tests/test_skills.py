import json

import pytest

from evals.env import FIXTURES
from skills.add_owned_card import _find_in_catalog
from skills.recommend_card import RecommendCardSkill, _owned_catalog_cards
from skills.remove_owned_card import RemoveOwnedCardSkill
from skills.rewards_report import RewardsReportSkill
from skills.spending_summary import SpendingSummarySkill

NOT_SPENDING = {"transfer_out", "transfer_in", "loan_payments", "transfer", "payment"}


# ── Card name matching ────────────────────────────────────────────────────────

@pytest.mark.parametrize("typed, expected", [
    ("Chase Sapphire Preferred", "Chase Sapphire Preferred"),
    ("sapphire preferred", "Chase Sapphire Preferred"),
    ("Chase Sapphire Reserve", "Chase Sapphire Reserve®"),
    ("Discover it", "Discover it® Cash Back"),
    ("Double Cash", "Citi Double Cash"),
])
def test_known_cards_resolve(typed, expected):
    assert _find_in_catalog(typed).name == expected


@pytest.mark.xfail(strict=True, reason=(
    "Known bug: substring matching resolves 'Capital One Venture X' to the "
    "different card 'Capital One Venture'."
))
def test_venture_x_is_not_mistaken_for_venture():
    match = _find_in_catalog("Capital One Venture X")
    assert match is None or match.name != "Capital One Venture"


@pytest.mark.xfail(strict=True, reason=(
    "Known bug: a bare issuer name matches whichever of its cards is first in "
    "the catalog instead of being treated as ambiguous."
))
def test_bare_issuer_name_is_ambiguous():
    assert _find_in_catalog("Chase") is None


@pytest.mark.xfail(strict=True, reason=(
    "Known bug: same substring matching in recommend_card — a Venture X owner "
    "gets recommendations computed from the Venture's rates."
))
def test_owned_venture_x_does_not_pull_in_venture_rates():
    assert _owned_catalog_cards(["Capital One Venture X"]) == []


# ── recommend_card ────────────────────────────────────────────────────────────

def test_recommend_compares_only_owned_cards():
    out = RecommendCardSkill().run(
        "Starbucks", category="Food and Drink",
        owned_cards=["Chase Sapphire Preferred", "Citi Double Cash"],
    )
    assert "Best card for 'Starbucks' (category: Food and Drink): Chase Sapphire Preferred" in out
    assert "American Express Gold" not in out


def test_recommend_uses_the_real_amount():
    out = RecommendCardSkill().run(
        "Whole Foods", category="Groceries", amount=84.20,
        owned_cards=["American Express Gold"],
    )
    assert "$84.20 purchase" in out
    assert "$3.37 back" in out  # 84.20 * 4%


def test_recommend_without_a_wallet_says_so():
    out = RecommendCardSkill().run("Target", category="Shops")
    assert "no saved cards" in out


@pytest.mark.parametrize("category", ["Wholesale Clubs", "Superstores"])
def test_store_types_without_a_bonus_earn_the_base_rate(category):
    assert category in RecommendCardSkill.input_schema["properties"]["category"]["enum"]
    out = RecommendCardSkill().run(
        "x", category=category,
        owned_cards=["American Express Gold", "Citi Double Cash"],
    )
    assert f"(category: {category}): Citi Double Cash" in out  # 2% flat beats the Amex Gold's 1x here


def test_recommend_surfaces_portal_rate_without_counting_it():
    out = RecommendCardSkill().run(
        "Delta", category="Travel",
        owned_cards=["Chase Freedom Unlimited", "Capital One Venture"],
    )
    assert "Best card for 'Delta' (category: Travel): Capital One Venture" in out
    assert "Rewards rate: 2.0x" in out
    assert "Higher rates that may apply (not counted above)" in out


# ── spending summary / report ─────────────────────────────────────────────────

def _real_spending_total() -> float:
    txns = json.loads((FIXTURES / "transactions.json").read_text())
    return sum(
        t["amount"] for t in txns
        if t["amount"] > 0 and t["category"][0].lower() not in NOT_SPENDING
    )


@pytest.mark.xfail(strict=True, reason=(
    "Known bug: get_spending_summary counts transfers and loan payments as "
    "spending ($11,155.79), while /transactions and the rewards report "
    "exclude them ($2,202.29). Chat and dashboard disagree."
))
def test_spending_summary_total_matches_the_dashboard():
    out = SpendingSummarySkill().run()
    assert f"Total: ${_real_spending_total():.2f}" in out


@pytest.mark.xfail(strict=True, reason=(
    "Known bug, seen in the eval pilot: the tool's own description suggests "
    "category='Food and Drink', but the filter compares it to the raw "
    "'FOOD_AND_DRINK' key and finds nothing. The model recovers with a second "
    "unfiltered call, costing an extra API round-trip."
))
def test_spending_summary_accepts_the_category_name_it_documents():
    assert "FOOD_AND_DRINK" in SpendingSummarySkill().run(category="Food and Drink")


def test_spending_summary_category_filter():
    out = SpendingSummarySkill().run(category="food")
    assert "FOOD_AND_DRINK" in out
    assert "TRAVEL" not in out


def test_rewards_report_total_excludes_transfers():
    out = RewardsReportSkill().run()
    assert f"${_real_spending_total():.2f}" in out


# ── remove_owned_card ─────────────────────────────────────────────────────────

def test_remove_matches_a_partial_name():
    out = RemoveOwnedCardSkill().run("Venture", owned_cards=["Capital One Venture", "Citi Double Cash"])
    assert out == "Removed: Capital One Venture"


def test_remove_reports_when_nothing_matches():
    out = RemoveOwnedCardSkill().run("Amex Gold", owned_cards=["Citi Double Cash"])
    assert "Nothing removed" in out
