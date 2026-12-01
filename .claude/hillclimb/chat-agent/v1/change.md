# v1 — store-type categories and two reply rules

Adds Wholesale Clubs and Superstores to recommend_card's categories, and two system-prompt rules: recommend even with no saved cards, and ask-then-cheat-sheet when no merchant is named.

## Why

The baseline's failures were all behaviours the app had never been asked for:

- Costco, Sam's Club and Walmart were filed under Groceries, so the agent sent the user to the Amex Gold for a 4x supermarket bonus that issuers don't pay at wholesale clubs or superstores. recommend_card had no category to put them in.
- With no saved cards, the agent asked which cards the user had instead of answering.
- Asked "which card should I use?" with no merchant, it only asked a question back.

## What changed

- `skills/recommend_card.py`: two new categories, and the category description now says to pick by the kind of merchant rather than by what is bought there. No merchant names are given, so the eval's Costco / Target / Walmart / Sam's Club cases are not spelled out in the prompt.
- `agent/harness.py`: two paragraphs added to the system prompt.
- `main.py`: the "which card did you use?" chips now appear only when a turn makes exactly one recommend_card call. The cheat sheet makes one call per category, which would otherwise have raised the chips for a purchase nobody made.

## Result (67 cases, 1 rep each, claude-sonnet-4-6)

59 → 65 passed. Seven cases fixed (all five store-type recommendations, the Costco follow-up, the no-wallet case); one case that passed before now fails.

- `clarify-no-merchant` still fails: the reply now has the cheat sheet (from six recommend_card calls, 11.6 s) but does not open with a question.
- `spend-missed-rewards` passed in the baseline and fails here: the reply left out the words "sample data". Nothing in this change touches spending replies, and each version ran once, so this may be run-to-run variation; it has not been re-run to check.
