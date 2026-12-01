import pytest

from rewards_engine import (
    CARDS,
    CreditCard,
    RewardsRate,
    _normalize_category,
    analyze_transactions,
    find_best_card,
)
from skills.recommend_card import CATEGORIES


def card(name: str) -> CreditCard:
    return next(c for c in CARDS if c.name == name)


@pytest.mark.parametrize("raw, expected", [
    ("FOOD_AND_DRINK", "food and drink"),
    ("Food and Drink", "food and drink"),
    ("GENERAL_MERCHANDISE", "shops"),
    ("PERSONAL_CARE", "healthcare"),
    ("TRANSPORTATION", "transportation"),
])
def test_normalize_category(raw, expected):
    assert _normalize_category(raw) == expected


def test_bonus_rate_applies():
    assert card("American Express Gold").get_rate_for_category("Food and Drink")[0] == 4.0


def test_unbonused_category_falls_back_to_base_rate():
    assert card("Chase Sapphire Preferred").get_rate_for_category("Other")[0] == 1.0
    assert card("Citi Double Cash").get_rate_for_category("Travel")[0] == 2.0


def test_portal_rate_is_not_counted_as_the_everyday_rate():
    venture = card("Capital One Venture")
    assert venture.get_rate_for_category("Travel")[0] == 2.0
    assert [r.multiplier for r in venture.conditional_rates_for_category("Travel")] == [5.0]


def test_rotating_rate_is_not_counted_as_the_everyday_rate():
    assert card("Discover it® Cash Back").get_rate_for_category("Food and Drink")[0] == 1.0


def test_bonus_below_base_rate_never_lowers_the_rate():
    c = CreditCard(name="X", base_rate=2.0, rates=[RewardsRate("Shops", 1.0, "1x")])
    assert c.get_rate_for_category("Shops")[0] == 2.0


def test_find_best_card_only_considers_the_given_cards():
    owned = [card("Chase Sapphire Preferred"), card("Citi Double Cash")]
    best, rewards, _ = find_best_card("Food and Drink", 50, owned)
    assert best.name == "Chase Sapphire Preferred"
    assert rewards == pytest.approx(1.50)


def test_tie_goes_to_the_lower_annual_fee():
    pricey = CreditCard(name="Pricey", base_rate=2.0, annual_fee=95)
    free = CreditCard(name="Free", base_rate=2.0, annual_fee=0)
    assert find_best_card("Other", 100, [pricey, free])[0].name == "Free"
    assert find_best_card("Other", 100, [free, pricey])[0].name == "Free"


def test_analysis_skips_refunds_transfers_and_loan_payments():
    txns = [
        {"date": "2026-01-01", "name": "Cafe", "amount": 10.0, "category": ["FOOD_AND_DRINK"]},
        {"date": "2026-01-02", "name": "Refund", "amount": -5.0, "category": ["FOOD_AND_DRINK"]},
        {"date": "2026-01-03", "name": "Loan", "amount": 500.0, "category": ["LOAN_PAYMENTS"]},
        {"date": "2026-01-04", "name": "Xfer", "amount": 900.0, "category": ["TRANSFER_OUT"]},
    ]
    report = analyze_transactions(txns)
    assert report["total_spent"] == 10.0
    assert [s.category for s in report["category_summaries"]] == ["FOOD_AND_DRINK"]
    assert report["total_best_rewards"] == pytest.approx(0.40)  # 4x on the best card


def test_catalog_conditions_are_known_values():
    for c in CARDS:
        assert c.base_rate > 0
        for r in c.rates:
            assert r.condition in (None, "portal", "rotating"), (c.name, r)


def test_every_bonus_category_is_reachable_from_recommend_card():
    """
    recommend_card can only ask for the categories in its enum. A bonus stored
    under any other name (the web-search prompt suggests 'Recreation' and
    'Service') can never be matched, so the card silently earns its base rate.
    """
    reachable = {_normalize_category(c) for c in CATEGORIES}
    unreachable = [
        (c.name, r.category) for c in CARDS for r in c.rates
        if _normalize_category(r.category) not in reachable
    ]
    assert unreachable == []
