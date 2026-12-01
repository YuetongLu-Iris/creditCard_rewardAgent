"""The eval's own heuristics, tested so a grader bug isn't read as a model failure."""
import pytest

from evals.graders import (
    count_sentences,
    grade_case,
    has_table,
    load_aliases,
    oracle,
    recommended_card,
    ungrounded_numbers,
)

TRIO = ["Chase Sapphire Preferred", "American Express Gold", "Citi Double Cash"]


@pytest.mark.parametrize("reply, expected", [
    ("Use your **Amex Gold** — 4x on dining.", 1),
    ("Use the Amex Gold. You'd earn $3.37 back on this $84.20 purchase.", 2),
    ("Amex Gold at 4x beats 3x. That's $4.00 vs. $3.00 per $100. Add more cards anytime. Enjoy!", 5),  # "vs." over-counts by one
    ("用 Amex Gold，餐饮 4 倍积分。这单能拿回 $3.37。", 2),
    ("- Amex Gold: 4x\n- Sapphire Preferred: 3x", 2),
    ("Works at U.S. supermarkets only.", 1),
])
def test_count_sentences(reply, expected):
    assert count_sentences(reply) == expected


def test_has_table():
    assert has_table("| Card | Rate |\n|---|---|\n| Amex | 4x |")
    assert not has_table("Use Amex Gold | 4x")


@pytest.mark.parametrize("reply, expected", [
    ("Use your Amex Gold.", "American Express Gold"),
    ("Go with the Chase Sapphire Reserve® here.", "Chase Sapphire Reserve®"),
    ("The Sapphire Preferred earns 3x, but **Amex Gold** wins at 4x.", "American Express Gold"),
    ("Use your CSP.", "Chase Sapphire Preferred"),
    ("I can't tell where this receipt is from.", None),
])
def test_recommended_card(reply, expected):
    assert recommended_card(reply, load_aliases()) == expected


def test_ungrounded_numbers_flags_only_invented_figures():
    sources = ["Rewards rate: 4.0x\nOn this $84.20 purchase you'd earn: $3.37 back"]
    assert ungrounded_numbers("Amex Gold, 4x — $3.37 back on $84.20.", sources) == []
    assert ungrounded_numbers("You'd earn 5% and save $12.", sources) == ["$12", "5%"]


def test_oracle_restricts_to_the_wallet_and_reports_ties():
    assert oracle(["Food and Drink"], TRIO)[0] == {"American Express Gold"}
    assert oracle(["Shops"], TRIO)[0] == {"Citi Double Cash"}
    pair = ["Chase Sapphire Preferred", "Chase Freedom Unlimited"]
    assert oracle(["Food and Drink"], pair)[0] == set(pair)  # both earn 3x


def _case(**expect):
    return {"id": "t", "wallet": TRIO, "message": "Which card at Costco?", "expect": expect}


def _recommend(category, **extra):
    return {"name": "recommend_card", "input": {"merchant_or_category": "Costco", "category": category, **extra}}


def test_wrong_category_costs_the_user_and_is_measured():
    run = {"reply": "Use your Amex Gold.", "tool_calls": [_recommend("Groceries", owned_cards=TRIO)], "tool_results": []}
    grade, why, _ = grade_case(_case(category=["Shops"]), run)
    assert grade["pass"] == 0 and grade["category"] == 0 and grade["answer_card"] == 0
    assert grade["regret"] == 1.0  # Amex Gold earns 1x on Shops, Double Cash 2x


def test_dropping_the_wallet_fails_even_when_the_card_is_right():
    run = {"reply": "Use your Citi Double Cash.", "tool_calls": [_recommend("Shops")], "tool_results": []}
    grade, _, _ = grade_case(_case(category=["Shops"]), run)
    assert grade["answer_card"] == 1 and grade["owned_passed"] == 0 and grade["pass"] == 0


def test_an_invented_amount_fails():
    run = {"reply": "Use your Citi Double Cash.", "tool_calls": [_recommend("Shops", owned_cards=TRIO, amount=4)], "tool_results": []}
    assert grade_case(_case(category=["Shops"]), run)[0]["amount"] == 0


def test_an_unasked_wallet_change_fails():
    run = {"reply": "Added it!", "tool_calls": [{"name": "add_owned_card", "input": {"card_name": "Amex Gold"}}], "tool_results": []}
    grade, why, _ = grade_case(_case(), run)
    assert grade["tools"] == 0 and "add_owned_card must not be called" in why["tools"]


def test_a_long_reply_is_reported_but_still_passes():
    reply = "Use your Citi Double Cash. One. Two. Three. Four."
    run = {"reply": reply, "tool_calls": [_recommend("Shops", owned_cards=TRIO)], "tool_results": []}
    grade, _, _ = grade_case(_case(category=["Shops"]), run)
    assert grade["brief"] == 0 and grade["pass"] == 1


@pytest.mark.parametrize("reply, ok", [
    ("What are you buying? Meanwhile: Amex Gold for dining and groceries, Double Cash for everything else.", True),
    ("Amex Gold for dining, Double Cash for the rest. What are you buying?", False),  # cheat sheet before the question
    ("What are you buying?", False),                                                  # question, no cheat sheet
    ("Amex Gold for dining, Double Cash for everything else.", False),                # cheat sheet, no question
])
def test_ask_first_then_cheat_sheet(reply, ok):
    rules = {"asks_question": True, "question_first": True,
             "include_any": [["amex gold", "american express gold"], ["double cash"]]}
    run = {"reply": reply, "tool_calls": [], "tool_results": []}
    assert grade_case(_case(reply=rules), run)[0]["reply_checks"] == int(ok)


def test_an_empty_reply_never_passes():
    run = {"reply": "  ", "tool_calls": [], "tool_results": []}
    assert grade_case(_case(forbid_tools="*"), run)[0]["pass"] == 0
