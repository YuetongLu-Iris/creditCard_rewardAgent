"""
skills/recommend_card.py
--------------------------
Recommends the best credit card for a purchase, from the cards the user owns.
"""
from .base import Skill
from rewards_engine import CARDS, find_best_card

CATEGORIES = [
    "Food and Drink", "Groceries", "Wholesale Clubs", "Superstores",
    "Travel", "Shops", "Healthcare", "Other",
]

_CONDITION_LABELS = {
    "portal": "only if booked through the issuer's portal",
    "rotating": "only in quarters this category is featured",
}


def _owned_catalog_cards(owned_cards: list[str] | None) -> list:
    """Catalog entries for the user's cards (names may be partial matches)."""
    names = [n.lower() for n in owned_cards or []]
    return [c for c in CARDS if any(n in c.name.lower() or c.name.lower() in n for n in names)]


class RecommendCardSkill(Skill):
    name = "recommend_card"
    description = (
        "Recommends the best credit card to use for a specific merchant "
        "or spending category to maximize rewards. Use this when the user "
        "asks which card to use for a purchase."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "merchant_or_category": {
                "type": "string",
                "description": (
                    "The merchant name (e.g. 'Whole Foods', 'United Airlines') "
                    "or spending category (e.g. 'dining', 'travel', 'groceries')."
                ),
            },
            "category": {
                "type": "string",
                "enum": CATEGORIES,
                "description": (
                    "The rewards category you judge this purchase falls in. "
                    "Card issuers go by the kind of merchant, not by what is "
                    "bought there, so pick by merchant type. "
                    "Food and Drink: restaurants, coffee, fast food, delivery. "
                    "Groceries: supermarkets and grocery stores only. "
                    "Wholesale Clubs: membership warehouse clubs. "
                    "Superstores: superstores and discount stores that sell "
                    "general merchandise alongside groceries. "
                    "Travel: flights and hotels. "
                    "Shops: other retail stores and online shopping. "
                    "Healthcare: pharmacies and medical. "
                    "Other: gas, rideshare, transit, bills, or anything else."
                ),
            },
            "amount": {
                "type": "number",
                "description": (
                    "The actual purchase amount in dollars, if known — e.g. read "
                    "off a receipt image or stated by the user. Omit if unknown; "
                    "a $100 example is used for illustration instead."
                ),
            },
            "owned_cards": {
                "type": "array",
                "items": {"type": "string"},
                "description": "The user's current owned cards, from this turn's context note.",
            },
        },
        "required": ["merchant_or_category", "category"],
    }

    def run(
        self,
        merchant_or_category: str,
        category: str = "Other",
        amount: float | None = None,
        owned_cards: list[str] | None = None,
    ) -> str:
        owned = _owned_catalog_cards(owned_cards)
        candidates = owned or CARDS

        example_amount = amount if amount else 100
        best_card, rewards, description = find_best_card(category, example_amount, candidates)
        rate, _ = best_card.get_rate_for_category(category)

        basis = f"${example_amount:.2f} purchase" if amount else "$100 purchase"
        lines = []
        if not owned:
            lines += [
                "The user has no saved cards, so this compares every known card. "
                "Say so, and suggest adding their cards.",
                "",
            ]
        lines += [
            f"Best card for '{merchant_or_category}' (category: {category}): {best_card.name}",
            f"  Rewards rate: {rate}x ({description})",
            f"  On this {basis} you'd earn: ${rewards:.2f} back",
            "",
            f"Cards compared (per ${example_amount:.2f} spent):",
        ]
        for card in candidates:
            r, desc = card.get_rate_for_category(category)
            earned = example_amount * r / 100
            marker = " ✅" if card.name == best_card.name else ""
            lines.append(f"  {card.name:<30} ${earned:.2f}  ({desc}){marker}")

        conditional = [
            f"  {card.name}: {r.multiplier}x {_CONDITION_LABELS.get(r.condition, r.condition)}"
            for card in candidates
            for r in card.conditional_rates_for_category(category)
            if r.multiplier > rate
        ]
        if conditional:
            lines += ["", "Higher rates that may apply (not counted above):", *conditional]

        return "\n".join(lines)
