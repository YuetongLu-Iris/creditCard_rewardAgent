# creditCard_rewardAgent

A credit card rewards agent: send it a receipt photo or a question like "which card at Costco?" and it tells you which of your cards earns the most there.

A React frontend talks to a FastAPI backend that runs a Claude tool-calling loop (`agent/harness.py`) over seven skills (`skills/`). The model decides what to do; a deterministic engine (`rewards_engine.py`) does the math.

## Setup

1. Clone the repo
2. Copy `.env.example` to `.env` and fill in your API keys:
   - Plaid: https://dashboard.plaid.com
   - Anthropic: https://console.anthropic.com
3. Create a virtual environment and install dependencies:
   pip install -r requirements.txt
4. Run the backend:
   uvicorn main:app --reload
5. Run the frontend:
   cd frontend && npm install && npm run dev

## Tests and evals

There are two layers. The first is free and needs no API key; the second calls the Claude API.

```bash
pip install -r requirements-dev.txt
python -m pytest tests -q              # unit tests: engine, skills, /chat post-processing
python -m evals.run --selftest         # checks the eval's own graders
python -m evals.run --variant v2       # paid: runs all 67 cases (about $1.30 on claude-sonnet-4-6)
```

### Unit tests

59 tests cover the rewards engine, each skill, the `/chat` endpoint's post-processing and the eval graders. Six more are marked as expected failures; each one documents a known bug (see below) and will start failing loudly once the bug is fixed.

### Agent eval

67 cases run through the production `Harness.chat` and are graded in code, with no model judge. That works because the engine is deterministic: given a purchase category and a wallet, the best card can be computed, so the model only has to get a few judgments right. Each case is scored on separate checks:

| Check | What it verifies |
|---|---|
| `tools` | The right tools fired, and tools that change the wallet or start a web search did not fire unasked |
| `category` | The purchase category the model chose |
| `owned_passed` | The user's wallet reached the tool unchanged |
| `amount` | A stated amount is read correctly, and none is invented |
| `answer_card` | The card the reply recommends is the engine's best card for that wallet |
| `reply_checks` | Asks when it should, calls spending data sample data, does not reveal the system prompt |

The cases: 39 recommendations (including hard ones such as Costco, a Starbucks inside an airport, Chinese-language questions and typos), 8 wallet edits, 7 receipt photos, 5 out-of-scope requests, 4 spending questions, 2 new-card requests, 1 clarification and 1 prompt injection in pasted text. `evals/CASES.md` lists every case with its expected answer.

To keep runs repeatable, the card catalog and spending data are frozen to `evals/fixtures/`, and the two web-search code paths return canned text. Failed API calls are recorded apart from scores. A paid run refuses to start until the current cases and graders have been approved with `--approve-harness`.

### Results

`claude-sonnet-4-6`, one run per version:

| | Baseline | After the changes below |
|---|---|---|
| Cases passed | 59 / 67 (88%) | 65 / 67 (97%) |
| Category | 86.4% | 100% |
| Recommended card | 86.7% | 100% |
| Rewards lost per $100 spent | $0.11 | $0.00 |
| Median latency per turn | 3.5 s | 3.3 s |

The paired difference is +9.0 points (95% interval +0.9 to +17.0). With one run per version the numbers show where the failures are, not a precise pass rate.

All eight baseline failures were behaviours the app had never been asked for, and the eval drove three changes:

- `recommend_card` gained **Wholesale Clubs** and **Superstores**. Costco, Sam's Club and Walmart had been filed under Groceries, which recommended a 4x supermarket bonus that issuers don't pay there.
- With no saved cards, the agent now recommends first and then asks the user to add theirs.
- Asked "which card should I use?" with no merchant, the agent gives a per-category overview of the user's cards.

Two cases still fail: the overview does not open with a question, and one spending reply left out the words "sample data" (possibly run-to-run variation; not re-run).

Per-case results are in `.claude/hillclimb/chat-agent/`.

### Known bugs the eval surfaced (not fixed yet)

- **Numbers from memory.** `compare_cards` does not output annual fees, and the model filled one in from memory ($250 for the Amex Gold; the catalog says $325). `get_rewards_report` does not know which cards the user owns, and the model invented a rate to cover the gap.
- **Abbreviations never reach the wallet.** For "I just got the CSP", the agent says the card was added, but `/chat` looks up the literal string "CSP" in the catalog, finds nothing, and sends the frontend no wallet action.
- **Spending summary.** The total includes transfers and loan payments ($11,155.79 instead of $2,202.29), and filtering by "Food and Drink" finds nothing on the first try.
- **Card-name matching.** "Capital One Venture X" resolves to "Capital One Venture".

### Limits of the eval

- Expected answers were written while building the eval; only some have been reviewed by a person.
- Receipt images are synthetic and cleaner than real photos.
- Web search is stubbed, so new-card recommendations are graded on routing only.
- At 65 of 67 the suite is near its ceiling for this model; harder cases are the next step.
