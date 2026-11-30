"""
The /chat endpoint turns the agent's tool calls into signals for the frontend
(wallet_actions, confirm_card_options). The agent evals call Harness.chat
directly and never reach this code, so it is tested here with a fake agent.
"""
import pytest
from fastapi.testclient import TestClient

import main


def post_chat(monkeypatch, tool_calls, **body):
    def fake_chat(message, history, image=None, owned_cards=None):
        return "ok", history, tool_calls

    monkeypatch.setattr(main, "chat", fake_chat)
    response = TestClient(main.app).post("/chat", json={"message": "hi", "session_id": "test", **body})
    assert response.status_code == 200
    return response.json()


def test_adding_a_card_by_its_catalog_name_reaches_the_wallet(monkeypatch):
    calls = [{"name": "add_owned_card", "input": {"card_name": "Chase Sapphire Preferred"}}]
    actions = post_chat(monkeypatch, calls)["wallet_actions"]
    assert [(a["type"], a["card"]["name"]) for a in actions] == [("add", "Chase Sapphire Preferred")]


@pytest.mark.xfail(strict=True, reason=(
    "Known bug, seen in the eval pilot: for 'I just got the CSP' the agent calls "
    "add_owned_card('CSP') and tells the user the card was added, but the endpoint "
    "looks up the literal string 'CSP' in the catalog, finds nothing, and sends the "
    "frontend no wallet action. The card never appears in the wallet."
))
def test_adding_a_card_by_abbreviation_reaches_the_wallet(monkeypatch):
    calls = [{"name": "add_owned_card", "input": {"card_name": "CSP"}}]
    assert post_chat(monkeypatch, calls)["wallet_actions"]


def test_removing_a_card_is_passed_to_the_frontend(monkeypatch):
    calls = [{"name": "remove_owned_card", "input": {"card_name": "Venture"}}]
    assert post_chat(monkeypatch, calls)["wallet_actions"] == [{"type": "remove", "card_name": "Venture"}]


def test_a_recommendation_asks_which_card_was_used(monkeypatch):
    calls = [{"name": "recommend_card", "input": {"merchant_or_category": "Starbucks", "category": "Food and Drink", "amount": 6.5}}]
    data = post_chat(monkeypatch, calls, owned_cards=["Citi Double Cash"])
    assert data["confirm_card_options"] == ["Citi Double Cash", "Other"]
    assert data["pending_purchase"] == {"merchant_or_category": "Starbucks", "amount": 6.5}


def test_a_per_category_overview_does_not_ask_which_card_was_used(monkeypatch):
    calls = [
        {"name": "recommend_card", "input": {"merchant_or_category": c, "category": c}}
        for c in ("Food and Drink", "Groceries", "Other")
    ]
    data = post_chat(monkeypatch, calls, owned_cards=["Citi Double Cash"])
    assert data["confirm_card_options"] is None and data["pending_purchase"] is None


def test_no_confirmation_prompt_without_a_wallet(monkeypatch):
    calls = [{"name": "recommend_card", "input": {"merchant_or_category": "Starbucks", "category": "Food and Drink"}}]
    assert post_chat(monkeypatch, calls)["confirm_card_options"] is None
