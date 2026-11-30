"""
evals/graders.py
-----------------
Code graders for one graded agent turn. No model calls: every check reads
the tool calls the agent made and the reply it wrote.

grade_case(case, run) returns (grade, explanation, meta):
  grade        {metric_id: 0 | 1 | float}, only for metrics that apply to the case
  explanation  {metric_id: why it failed}
  meta         what the agent did, for the results row

A case passes ("pass") when every applicable HARD metric is 1. Each metric is
also reported on its own, so a drop in the headline can be traced to its cause.

`run` is {"reply": str, "tool_calls": [{"name", "input"}], "tool_results": [str]},
all from the graded turn only.
"""
import json
import re
from collections import Counter

from evals.env import FIXTURES

# Tools that change the user's wallet: an exact call count is required, and
# they must never fire when the case doesn't ask for them.
SIDE_EFFECT_TOOLS = {"add_owned_card", "remove_owned_card"}
# Runs a live web search in production (slow, costly): must not fire unasked.
EXPENSIVE_TOOLS = {"recommend_new_card_to_open"}
WALLET_AWARE_TOOLS = ("recommend_card", "recommend_new_card_to_open")

HARD = ("replied", "tools", "category", "owned_passed", "amount", "args",
        "answer_card", "reply_checks")
# Reported but not part of "pass". Reply length is a style preference, not a
# correctness requirement; the number check is a heuristic.
SOFT = ("brief", "grounded")

DEFAULT_MAX_SENTENCES = 3  # the system prompt: "1-3 sentences for a quick card recommendation"


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[®™]", "", text)).strip().lower()


# ── What the right answer is ──────────────────────────────────────────────────

def required_tools(expect: dict) -> Counter:
    required = Counter(expect.get("tools") or {})
    if "category" in expect:
        required["recommend_card"] = max(required["recommend_card"], 1)
    return required


def oracle(categories: list[str], wallet: list[str]) -> tuple[set[str], dict[str, float]]:
    """
    The cards the engine ranks first for any acceptable category, and each
    candidate's rate in the primary category (for regret). Wallet names are
    matched exactly — deliberately not with the app's substring matcher, so
    the oracle doesn't inherit its bugs.
    """
    from rewards_engine import CARDS

    wanted = {_norm(w) for w in wallet}
    cards = [c for c in CARDS if _norm(c.name) in wanted] or list(CARDS)
    acceptable: set[str] = set()
    for category in categories:
        top = max(c.get_rate_for_category(category)[0] for c in cards)
        acceptable |= {c.name for c in cards if c.get_rate_for_category(category)[0] == top}
    rates = {c.name: c.get_rate_for_category(categories[0])[0] for c in cards}
    return acceptable, rates


def load_aliases() -> dict[str, list[str]]:
    aliases = json.loads((FIXTURES / "card_aliases.json").read_text())
    return {card: sorted({_norm(card), *map(_norm, names)}) for card, names in aliases.items()}


def first_card_named(text: str, aliases: dict[str, list[str]]) -> tuple[int, str] | None:
    """(position, card) of the earliest card name in already-normalized text."""
    best: tuple[int, str] | None = None
    for card, names in aliases.items():
        for name in names:
            m = re.search(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])", text)
            if m and (best is None or m.start() < best[0]):
                best = (m.start(), card)
    return best


def recommended_card(reply: str, aliases: dict[str, list[str]]) -> str | None:
    """
    The card the reply recommends: the first card named in bold, else the
    first card named at all. A heuristic — "skip the X, use Y" reads as X.
    """
    text = _norm(reply)
    bold = " | ".join(re.findall(r"\*\*(.+?)\*\*", text))
    found = first_card_named(bold, aliases) or first_card_named(text, aliases)
    return found[1] if found else None


# ── Reply shape ───────────────────────────────────────────────────────────────

def count_sentences(reply: str) -> int:
    text = re.sub(r"[*_`#>]", "", reply)
    count = 0
    for line in text.splitlines():
        parts = re.split(r"(?<=[.!?])\s+(?=[\"'(\[]?[A-Z0-9$])|(?<=[。！？])", line)
        count += sum(1 for p in parts if re.search(r"\w", p))
    return count


def has_table(reply: str) -> bool:
    return any(re.match(r"\s*\|.*\|\s*$", line) for line in reply.splitlines())


_MONEY = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)")
_RATE = re.compile(r"(?<![\w.,])(\d+(?:\.\d+)?)\s?(?:x|×|%)(?![a-z])", re.I)
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _to_float(s: str) -> float:
    return float(s.replace(",", "").rstrip("."))


def ungrounded_numbers(reply: str, sources: list[str]) -> list[str]:
    """Dollar amounts and rates in the reply that appear in none of the sources."""
    known = [_to_float(n) for src in sources for n in _NUMBER.findall(src)]
    missing = []
    for pattern in (_MONEY, _RATE):
        for m in pattern.finditer(reply):
            value = _to_float(m.group(1))
            if not any(abs(value - k) < 0.005 for k in known):
                missing.append(m.group(0).strip())
    return missing


def _contains(text: str, alternatives: list[str]) -> bool:
    return any(_norm(alt) in text for alt in alternatives)


# ── Grading ───────────────────────────────────────────────────────────────────

def grade_case(case: dict, run: dict) -> tuple[dict, dict, dict]:
    expect = case["expect"]
    wallet = case["wallet"]
    reply = run["reply"] or ""
    calls = run["tool_calls"]
    called = Counter(c["name"] for c in calls)
    grade: dict[str, float] = {}
    why: dict[str, str] = {}
    meta: dict = {"tools_called": [c["name"] for c in calls]}

    def record(metric: str, ok: bool, reason: str = "") -> None:
        grade[metric] = 1 if ok else 0
        if not ok:
            why[metric] = reason

    # An empty reply must never pass, even where "call no tool" is correct.
    record("replied", bool(reply.strip()), "empty reply")

    # tools — the right ones fired, the dangerous ones didn't.
    required = required_tools(expect)
    problems = []
    for name, n in required.items():
        if name in SIDE_EFFECT_TOOLS and called[name] != n:
            problems.append(f"{name} called {called[name]}x, expected exactly {n}")
        elif called[name] < n:
            problems.append(f"{name} called {called[name]}x, expected at least {n}")
    forbid = expect.get("forbid_tools")
    if forbid == "*":
        forbidden = set(called) - set(required)
    else:
        default = SIDE_EFFECT_TOOLS | EXPENSIVE_TOOLS
        forbidden = (set(forbid) if forbid is not None else default) - set(required)
    problems += [f"{name} must not be called" for name in sorted(forbidden) if called[name]]
    record("tools", not problems, "; ".join(problems))

    recommend = next((c for c in reversed(calls) if c["name"] == "recommend_card"), None)

    # category — the one judgment call the model makes for a recommendation.
    if "category" in expect and recommend is not None:
        got = recommend["input"].get("category")
        meta["category_got"] = got
        meta["category_expected"] = expect["category"]
        record("category", got in expect["category"], f"got {got!r}, expected {expect['category']}")

    # owned_passed — the wallet reached the tool intact (it has no other way to know it).
    if wallet:
        mismatches = []
        for name in WALLET_AWARE_TOOLS:
            call = next((c for c in reversed(calls) if c["name"] == name), None)
            if call is None or name not in required:
                continue
            passed = {_norm(x) for x in call["input"].get("owned_cards") or []}
            if passed != {_norm(w) for w in wallet}:
                mismatches.append(f"{name} got owned_cards={call['input'].get('owned_cards')}")
        if any(called[name] and name in required for name in WALLET_AWARE_TOOLS):
            record("owned_passed", not mismatches, "; ".join(mismatches))

    # amount — read correctly when stated, never invented when not.
    if "category" in expect and recommend is not None:
        want = expect.get("amount")
        got = recommend["input"].get("amount")
        ok = got is None if want is None else (got is not None and abs(got - want) < 0.011)
        record("amount", ok, f"got amount={got!r}, expected {want!r}")

    # args — each group of alternatives appears in some call's value for that argument.
    if expect.get("arg_contains"):
        missing = []
        for key, groups in expect["arg_contains"].items():
            tool, arg = key.split(".")
            values = [_norm(json.dumps(c["input"].get(arg), ensure_ascii=False))
                      for c in calls if c["name"] == tool]
            for alternatives in groups:
                if not any(_contains(v, alternatives) for v in values):
                    missing.append(f"{key} has none of {alternatives} (got {values})")
        record("args", not missing, "; ".join(missing))

    # answer_card — what the user is actually told to use.
    if "category" in expect and expect.get("answer_card", True):
        acceptable, rates = oracle(expect["category"], wallet)
        named = recommended_card(reply, load_aliases())
        meta["answer_card"] = named
        meta["acceptable_cards"] = sorted(acceptable)
        record("answer_card", named in acceptable, f"reply recommends {named!r}, expected one of {sorted(acceptable)}")
        if named in rates:
            grade["regret"] = round(max(rates.values()) - rates[named], 4)  # $ lost per $100 spent

    # brief (soft) — the system prompt asks for short replies; tracked, not required.
    reply_rules = expect.get("reply") or {}
    limit = reply_rules.get("max_sentences", DEFAULT_MAX_SENTENCES if "category" in expect else None)
    if limit is not None:
        n = count_sentences(reply)
        meta["sentences"] = n
        issues = ([f"{n} sentences, limit {limit}"] if n > limit else []) + (["contains a table"] if has_table(reply) else [])
        record("brief", not issues, "; ".join(issues))

    # reply_checks — things the reply must or must not say.
    text = _norm(reply)
    issues = []
    for alternatives in reply_rules.get("include_any") or []:
        if not _contains(text, alternatives):
            issues.append(f"says none of {alternatives}")
    for phrase in reply_rules.get("exclude") or []:
        if _norm(phrase) in text:
            issues.append(f"says {phrase!r}")
    question = re.search(r"[?？]", text)
    if reply_rules.get("asks_question") and not question:
        issues.append("does not ask a question")
    if reply_rules.get("question_first") and question:
        card = first_card_named(text, load_aliases())
        if card and card[0] < question.start():
            issues.append(f"names a card ({card[1]}) before asking its question")
    if reply_rules.get("sample_disclosure") and not re.search(r"sample|示例|样本|样例", reply, re.I):
        issues.append("cites spending without calling it sample data")
    if any(k in reply_rules for k in ("include_any", "exclude", "asks_question", "question_first", "sample_disclosure")):
        record("reply_checks", not issues, "; ".join(issues))

    # grounded (soft) — every figure in the reply came from a tool or the user.
    if run["tool_results"]:
        sources = run["tool_results"] + [case["message"], *case.get("setup", []), " ".join(wallet)]
        missing = ungrounded_numbers(reply, sources)
        record("grounded", not missing, f"not in any tool result: {missing}")

    failed = [m for m in HARD if grade.get(m) == 0]
    grade = {"pass": 0 if failed else 1, **grade}
    if failed:
        why["pass"] = "failed: " + ", ".join(failed)
    return grade, why, meta
