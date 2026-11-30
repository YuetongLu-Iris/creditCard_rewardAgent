"""
evals/run.py
-------------
Runs the chat agent over evals/cases.jsonl through its real entry point
(agent.harness.Harness.chat) and grades each turn with evals/graders.py.

    python -m evals.run --selftest              free: known-good and known-bad runs through the graders
    python -m evals.run --render-cases          free: writes evals/CASES.md for review
    python -m evals.run --variant baseline      PAID: calls the Claude API

Output, per variant, under .claude/hillclimb/chat-agent/<variant>/:
    results.jsonl          one row per (case, rep) that produced a gradable reply
    traces/<id>_rep<k>.json  the full exchange for that row
    errors.jsonl           attempts that failed before producing a reply (never scored)

A paid run refuses to start until a person has approved the current eval
code and cases with --approve-harness; any later edit to them needs a new
approval, so scores from different graders can't be mixed up unnoticed.
Re-running the same variant resumes: finished (case, rep) pairs are skipped.

Differences from production: the card catalog, transactions and rewards
report are frozen to evals/fixtures/, and the two web-search code paths
return canned text (see evals/env.py). Everything else — system prompt,
tool list, tool loop — is the production code.
"""
import argparse
import base64
import hashlib
import json
import os
import random
import re
import statistics
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).parent.parent
EVAL_DIR = Path(__file__).parent
CASES_PATH = EVAL_DIR / "cases.jsonl"
DEFAULT_FLOW = ROOT / ".claude" / "hillclimb" / "chat-agent"

sys.path.insert(0, str(ROOT))

from evals.env import FIXTURES, PLACEHOLDER_KEY, eval_skills, freeze_data, silence_harness_logging  # noqa: E402

freeze_data()  # before anything imports `skills` or `agent`

from evals import graders  # noqa: E402

# Categories the cases expect that recommend_card does not offer yet. A case
# labelled with one fails its category check until the app adds the category —
# the eval states where the product should go, not only where it is.
PLANNED_CATEGORIES = {"Wholesale Clubs", "Superstores"}  # Superstores: superstores and discount stores
KNOWN_EXPECT_KEYS = {"tools", "forbid_tools", "category", "amount", "arg_contains", "answer_card", "reply"}
KNOWN_REPLY_KEYS = {"max_sentences", "include_any", "exclude", "asks_question", "question_first", "sample_disclosure"}
MEDIA_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


class AttemptFailed(Exception):
    """An attempt that produced nothing gradable. Goes to errors.jsonl, never to the scores."""

    def __init__(self, failure_class: str, message: str):
        super().__init__(message)
        self.failure_class = failure_class


# ── Cases ─────────────────────────────────────────────────────────────────────

def load_cases() -> list[dict]:
    from skills import ALL_SKILLS
    from skills.recommend_card import CATEGORIES

    tool_names = {s.name for s in ALL_SKILLS}
    wallets = json.loads((FIXTURES / "wallets.json").read_text())
    cases, seen = [], set()
    for n, line in enumerate(CASES_PATH.read_text().splitlines(), 1):
        if not line.strip():
            continue
        case = json.loads(line)
        where = f"{CASES_PATH.name}:{n} ({case.get('id')})"
        assert re.fullmatch(r"[a-z0-9-]+", case["id"]), f"{where}: id must be lowercase letters, digits, dashes"
        assert case["id"] not in seen, f"{where}: duplicate id"
        seen.add(case["id"])
        assert case.get("tags"), f"{where}: needs at least one tag"
        assert case.get("message") or case.get("image"), f"{where}: needs a message or an image"
        case["wallet_name"] = case["wallet"]
        case["wallet"] = wallets[case["wallet"]]
        case.setdefault("message", "")
        expect = case["expect"]
        assert set(expect) <= KNOWN_EXPECT_KEYS, f"{where}: unknown expect keys {set(expect) - KNOWN_EXPECT_KEYS}"
        assert set(expect.get("reply") or {}) <= KNOWN_REPLY_KEYS, f"{where}: unknown reply keys"
        assert set(expect.get("category") or []) <= set(CATEGORIES) | PLANNED_CATEGORIES, f"{where}: unknown category"
        named = set(expect.get("tools") or {}) | {k.split(".")[0] for k in expect.get("arg_contains") or {}}
        if expect.get("forbid_tools") not in (None, "*"):
            named |= set(expect["forbid_tools"])
        assert named <= tool_names, f"{where}: unknown tool {named - tool_names}"
        if case.get("image"):
            assert (ROOT / case["image"]).is_file(), f"{where}: image not found"
        cases.append(case)
    return cases


def describe_expectation(case: dict) -> str:
    expect = case["expect"]
    parts = []
    if "category" in expect:
        acceptable, _ = graders.oracle(expect["category"], case["wallet"])
        from skills.recommend_card import CATEGORIES

        missing = " (the app does not offer this category yet)" if set(expect["category"]) - set(CATEGORIES) else ""
        parts.append(f"category {' or '.join(expect['category'])}{missing} → {' or '.join(sorted(acceptable))}")
        if expect.get("amount") is not None:
            parts.append(f"amount {expect['amount']}")
    for tool, n in (expect.get("tools") or {}).items():
        parts.append(f"{tool} ×{n}")
    if expect.get("forbid_tools") == "*":
        parts.append("no other tool calls" if graders.required_tools(expect) else "no tool calls")
    elif expect.get("forbid_tools"):
        parts.append("must not call " + ", ".join(expect["forbid_tools"]))
    for key, groups in (expect.get("arg_contains") or {}).items():
        parts.append(f"{key} mentions " + " and ".join("/".join(g) for g in groups))
    reply = expect.get("reply") or {}
    if reply.get("asks_question"):
        parts.append("asks a clarifying question" + (" before naming any card" if reply.get("question_first") else ""))
    if reply.get("sample_disclosure"):
        parts.append("calls the data sample data")
    for group in reply.get("include_any") or []:
        parts.append("reply says " + "/".join(group))
    for phrase in reply.get("exclude") or []:
        parts.append(f"reply never says “{phrase}”")
    if "max_sentences" in reply:
        parts.append(f"length tracked against {reply['max_sentences']} sentences" if reply["max_sentences"] else "length not tracked")
    return "; ".join(parts)


def render_cases(cases: list[dict]) -> str:
    by_tag = Counter(c["tags"][0] for c in cases)
    out = [
        "# Eval cases — chat agent",
        "",
        f"{len(cases)} cases: " + ", ".join(f"{n} {t}" for t, n in by_tag.most_common()) + ".",
        "",
        "Generated from `evals/cases.jsonl` by `python -m evals.run --render-cases`. Edit the JSONL, not this file.",
        "",
        "Every expected answer was written by Claude (Fable 5.2) while building this eval and has "
        "**not been verified by a person**, except where a note says the project owner decided it. "
        "Cases tagged `judgment` are ones where a reasonable person could label the category differently. "
        "Cases tagged `store-type` hinge on telling supermarkets, wholesale clubs and superstores apart.",
        "",
        "Unless a case says otherwise, a recommendation must also: pass the wallet to the tool unchanged, "
        "not invent a purchase amount, and never add/remove a card or start a new-card search.",
        "",
        "Two things are measured and reported but never decide pass/fail: reply length (3 sentences, "
        "no table, unless the case sets another limit) and whether every figure in the reply appears in a tool result.",
        "",
        "| id | tags | wallet | expected |",
        "|---|---|---|---|",
    ]
    for c in cases:
        out.append(f"| {c['id']} | {', '.join(c['tags'])} | {c['wallet_name']} | {describe_expectation(c)} |")
    out += ["", "## Wallets", ""]
    for name, cards in json.loads((FIXTURES / "wallets.json").read_text()).items():
        out.append(f"- `{name}`: {', '.join(cards) or '(no cards)'}")
    out += ["", "## Cases in full", ""]
    for c in cases:
        out += [f"### {c['id']}", "", f"Tags: {', '.join(c['tags'])} · Wallet: `{c['wallet_name']}`", ""]
        for turn in c.get("setup", []):
            out += ["Earlier turn (not graded):", "", "````text", turn, "````", ""]
        if c.get("image"):
            out += [f"Image: `{c['image']}`", ""]
        if c["message"]:
            out += ["````text", c["message"], "````", ""]
        out += [f"Expected: {describe_expectation(c)}", ""]
        if c.get("note"):
            out += [f"Why: {c['note']}", ""]
    return "\n".join(out)


# ── Running one case through the real agent ───────────────────────────────────

def _field(block, key):
    return block.get(key) if isinstance(block, dict) else getattr(block, key, None)


def _served_as_requested(requested: str, served: str) -> bool:
    """Exact, or the documented alias → dated snapshot resolution."""
    return served == requested or re.fullmatch(re.escape(requested) + r"[-@]\d{8}", served) is not None


def run_case(case: dict, model: str | None, api_calls: list[dict]) -> dict:
    """
    One conversation with the production Harness. `api_calls` is filled in as
    the conversation goes, so a caller that gives up waiting still sees what
    was billed.
    """
    from agent.harness import MODEL, Harness

    model = model or MODEL
    harness = Harness(eval_skills(), model=model)
    # SDK retries: exponential backoff with jitter on 408/409/429/5xx.
    harness.client = harness.client.with_options(max_retries=4, timeout=120.0)
    raw_create = harness.client.messages.with_raw_response.create

    def recording_create(**kwargs):
        started = time.perf_counter()
        raw = raw_create(**kwargs)
        elapsed = time.perf_counter() - started
        message = raw.parse()
        call = {
            "model": message.model,
            "stop_reason": message.stop_reason,
            "latency_s": elapsed,
            "retries": getattr(raw, "retries_taken", 0) or 0,
            **{f: getattr(message.usage, f, 0) or 0 for f in USAGE_FIELDS},
        }
        api_calls.append(call)
        if not _served_as_requested(kwargs["model"], message.model):
            raise AttemptFailed("serving_substitution", f"asked for {kwargs['model']}, served by {message.model}")
        return message

    harness.client.messages.create = recording_create

    history: list[dict] = []
    for turn in case.get("setup", []):
        harness.chat(turn, history, owned_cards=case["wallet"])

    image = None
    if case.get("image"):
        path = ROOT / case["image"]
        image = {"media_type": MEDIA_TYPES[path.suffix.lower()],
                 "data": base64.standard_b64encode(path.read_bytes()).decode()}

    graded_from, first_graded_call = len(history), len(api_calls)
    reply, history, tool_calls = harness.chat(case["message"], history, image=image, owned_cards=case["wallet"])

    tool_results = [
        str(_field(block, "content"))
        for message in history[graded_from:] if message["role"] == "user" and isinstance(message["content"], list)
        for block in message["content"] if _field(block, "type") == "tool_result"
    ]
    return {
        "reply": reply,
        "tool_calls": tool_calls,
        "tool_results": tool_results,
        "history": history,
        "system_prompt": harness.system_prompt,
        "first_graded_call": first_graded_call,
    }


def to_trace(run: dict, case: dict) -> list[dict]:
    turns = [{"role": "system", "content": run["system_prompt"]}]
    for message in run["history"]:
        blocks = message["content"]
        if isinstance(blocks, str):
            turns.append({"role": message["role"], "content": blocks})
            continue
        for block in blocks:
            kind = _field(block, "type")
            if kind == "text":
                turns.append({"role": message["role"], "content": _field(block, "text")})
            elif kind == "image":
                turns.append({"role": "user", "content": f"[image: {case.get('image')}]"})
            elif kind == "tool_use":
                turns.append({"role": "tool_call", "name": _field(block, "name"),
                              "content": json.dumps(_field(block, "input"), indent=2, ensure_ascii=False)})
            elif kind == "tool_result":
                turns.append({"role": "tool_result", "content": str(_field(block, "content"))})
    return turns


def with_ceiling(fn, seconds: float):
    """
    Hard wall-clock limit on one case. On expiry the worker moves on; the
    abandoned request may still finish (and be billed) in the background.
    """
    box: dict = {}

    def target():
        try:
            box["value"] = fn()
        except BaseException as e:  # noqa: BLE001 — re-raised in the caller's thread
            box["error"] = e

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(seconds or None)
    if thread.is_alive():
        raise AttemptFailed("timeout", f"no result after {seconds:.0f}s")
    if "error" in box:
        raise box["error"]
    return box["value"]


def classify(error: BaseException) -> str:
    import anthropic

    if isinstance(error, AttemptFailed):
        return error.failure_class
    if isinstance(error, anthropic.APIError):
        return "api_error"
    return "harness_error"


def prompt_text(case: dict) -> str:
    # The graded message goes first: reports show only the first line until expanded.
    lines = [case["message"] or f"[image only: {Path(case['image']).name}]"]
    if case.get("image") and case["message"]:
        lines.append(f"[image: {case['image']}]")
    lines += [f"[earlier turn] {t}" for t in case.get("setup", [])]
    lines.append(f"[wallet: {', '.join(case['wallet']) or 'none'}]")
    return "\n".join(lines)


def sum_usage(calls: list[dict]) -> dict:
    return {f: sum(c[f] for c in calls) for f in USAGE_FIELDS}


def attempt(case: dict, rep: int, runner, vdir: Path, timeout_s: float, lock: threading.Lock) -> None:
    """Run and grade one (case, rep); write a results row, or an errors row — never both."""
    api_calls: list[dict] = []
    try:
        run = with_ceiling(lambda: runner(case, api_calls), timeout_s)
        grade, explanation, meta = graders.grade_case(case, run)
        if not api_calls:
            raise AttemptFailed("harness_error", "no API call was recorded for this case")
        graded = api_calls[run["first_graded_call"]:]
        last = graded[-1]
        row = {
            "prompt_id": case["id"],
            "rep": rep,
            "prompt": prompt_text(case),
            "tags": case["tags"],
            "model": last["model"],
            "stop_reason": last["stop_reason"],
            "status": "truncated" if last["stop_reason"] == "max_tokens" else "ok",
            "grade": grade,
            "explanation": explanation,
            # Graded turn only; includes any SDK retry waits (see meta.retries).
            "latency_s": round(sum(c["latency_s"] for c in graded), 3),
            "tool_calls": len(run["tool_calls"]),
            "usage": sum_usage(api_calls),  # the whole conversation, earlier turns included
            "meta": {**meta, "api_calls": len(api_calls), "retries": sum(c["retries"] for c in api_calls),
                     "reply": run["reply"]},
        }
        trace = json.dumps(to_trace(run, case), indent=2, ensure_ascii=False)
        with lock:
            (vdir / "traces" / f"{case['id']}_rep{rep}.json").write_text(trace)
            with open(vdir / "results.jsonl", "a") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(f"  {'PASS' if grade['pass'] else 'FAIL'}  {case['id']} rep{rep}"
              + ("" if grade["pass"] else f"  — {explanation.get('pass', '')}"), flush=True)
    except Exception as e:  # noqa: BLE001 — every failure is recorded with its class
        error_row = {
            "prompt_id": case["id"], "rep": rep, "failure_class": classify(e),
            "error": f"{type(e).__name__}: {e}"[:500],
            "retries": sum(c["retries"] for c in api_calls),
            **({"model": api_calls[-1]["model"], "usage": sum_usage(api_calls)} if api_calls else {}),
        }
        with lock, open(vdir / "errors.jsonl", "a") as f:
            f.write(json.dumps(error_row, ensure_ascii=False) + "\n")
        print(f"  ERROR {case['id']} rep{rep}  — {error_row['failure_class']}: {error_row['error'][:120]}", flush=True)


# ── Integrity gate ────────────────────────────────────────────────────────────

def harness_digest(state: dict) -> tuple[str, list[str]]:
    paths = {Path(__file__).resolve(), ROOT / "requirements.txt"}
    paths |= {(ROOT / p).resolve() for p in state.get("harness_paths", [])}
    digest, hashed = hashlib.sha256(), []
    for path in sorted(paths):
        rel = str(path.relative_to(ROOT))
        digest.update(rel.encode() + b"\0" + path.read_bytes() + b"\0")
        hashed.append(rel)
    return digest.hexdigest(), hashed


def check_harness(state_path: Path, approve: bool) -> None:
    state = json.loads(state_path.read_text())
    sha, hashed = harness_digest(state)
    if state.get("harness_sha") == sha:
        return
    if approve:
        state["harness_sha"] = sha
        state_path.write_text(json.dumps(state, indent=2) + "\n")
        print(f"harness approved: sha256 {sha[:12]} over {len(hashed)} files recorded in {state_path.relative_to(ROOT)}")
        return
    if state.get("harness_sha") is None:
        print(f"No approved version of the eval on record (now {sha[:12]}, over: {', '.join(hashed)}).")
        print("Review the cases and graders, then run once with --approve-harness.")
    else:
        print(f"The eval changed since it was last approved ({state['harness_sha'][:12]} → {sha[:12]}).")
        print("Scores from before and after are not comparable. Review the diff, then re-run with --approve-harness.")
    sys.exit(2)


# ── Summary ───────────────────────────────────────────────────────────────────

def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def per_case_means(rows: list[dict], metric: str) -> dict[str, float]:
    by_case = defaultdict(list)
    for r in rows:
        if r["status"] == "ok" and metric in r["grade"]:
            by_case[r["prompt_id"]].append(r["grade"][metric])
    return {case: statistics.mean(values) for case, values in by_case.items()}


def bootstrap_ci(values: list[float], draws: int = 4000) -> tuple[float, float]:
    rng = random.Random(0)
    means = sorted(statistics.mean(rng.choices(values, k=len(values))) for _ in range(draws))
    return means[int(0.025 * draws)], means[int(0.975 * draws) - 1]


def summarize(vdir: Path, state: dict) -> None:
    rows, errors = read_jsonl(vdir / "results.jsonl"), read_jsonl(vdir / "errors.jsonl")
    scored = [r for r in rows if r["status"] == "ok"]
    if not scored:
        print(f"\nNo scored rows in {vdir}. Failed attempts: {len(errors)}.")
        return
    reps = max(r["rep"] for r in rows) + 1
    models = sorted({r["model"] for r in rows})
    passes = per_case_means(rows, "pass")
    lo, hi = bootstrap_ci(list(passes.values()))
    print(f"\n{vdir.name} · {', '.join(models)} · {len(passes)} cases × {reps} rep(s)")
    print(f"Case pass rate: {statistics.mean(passes.values()):.1%}  (95% CI {lo:.1%}–{hi:.1%}, bootstrap over cases)")
    truncated = sum(r["status"] == "truncated" for r in rows)
    if errors or truncated:
        classes = Counter(e["failure_class"] for e in errors)
        print(f"Not scored: {len(errors)} failed attempts {dict(classes)}, {truncated} truncated replies")
    if reps > 1:
        flaky = sorted(c for c, v in passes.items() if 0 < v < 1)
        print(f"Flaky (passed some reps, failed others): {len(flaky)}" + (f" — {', '.join(flaky)}" if flaky else ""))

    print("\nBy check (mean over the cases it applies to):")
    for metric in state["metrics"]:
        means = per_case_means(rows, metric["id"])
        if not means or metric["id"] == "pass":
            continue
        value = statistics.mean(means.values())
        shown = f"${value:.2f} per $100" if metric["id"] == "regret" else f"{value:.1%}"
        note = "   (not part of pass)" if metric["id"] in graders.SOFT or metric["id"] == "regret" else ""
        print(f"  {metric['id']:<13} {shown:>16}   n={len(means)}{note}")

    print("\nBy case type:")
    groups = defaultdict(list)
    for r in scored:
        groups[r["tags"][0]].append(r["prompt_id"])
    for tag, ids in sorted(groups.items()):
        values = [passes[i] for i in set(ids)]
        print(f"  {tag:<13} {statistics.mean(values):>7.1%}   n={len(values)}")

    confusions = Counter(
        (" or ".join(r["meta"]["category_expected"]), r["meta"]["category_got"])
        for r in scored if r["grade"].get("category") == 0
    )
    if confusions:
        print("\nCategory mistakes (expected → got):")
        for (want, got), n in confusions.most_common():
            print(f"  {want} → {got}  ×{n}")

    latencies = sorted(r["latency_s"] for r in scored)
    usage = {f: sum(r.get("usage", {}).get(f, 0) for r in rows + errors) for f in USAGE_FIELDS}
    print(f"\nLatency per graded turn: p50 {statistics.median(latencies):.1f}s, "
          f"p95 {latencies[min(len(latencies) - 1, int(0.95 * len(latencies)))]:.1f}s")
    print("Tokens billed (all attempts): " + ", ".join(f"{f.replace('_tokens', '')} {n:,}" for f, n in usage.items()))

    failures = [r for r in scored if not r["grade"]["pass"]]
    if failures:
        print("\nFailed rows:")
        for r in sorted(failures, key=lambda r: (r["prompt_id"], r["rep"])):
            reasons = "; ".join(f"{m}: {why}" for m, why in r["explanation"].items() if m != "pass" and m in graders.HARD)
            print(f"  {r['prompt_id']} rep{r['rep']} — {reasons}")


# ── Self-test: does the grader pass what it should and fail what it should? ───

def known_good_run(case: dict) -> dict:
    """A run that does exactly what the case expects, built from the case itself."""
    expect, wallet = case["expect"], case["wallet"]
    arg_groups = {k: list(v) for k, v in (expect.get("arg_contains") or {}).items()}
    calls = []
    for tool, n in graders.required_tools(expect).items():
        for i in range(n):
            args: dict = {}
            if tool == "recommend_card":
                args = {"merchant_or_category": "x", "category": expect["category"][0]}
                if expect.get("amount") is not None:
                    args["amount"] = expect["amount"]
            if tool in graders.WALLET_AWARE_TOOLS and wallet:
                args["owned_cards"] = list(wallet)
            for key, groups in arg_groups.items():
                key_tool, arg = key.split(".")
                if key_tool != tool:
                    continue
                picks = [g[0] for g in groups]
                args[arg] = picks[i] if n > 1 and i < len(picks) else (picks if n == 1 and len(picks) > 1 else picks[0])
            calls.append({"name": tool, "input": args})
    reply_rules = expect.get("reply") or {}
    words = []
    if "category" in expect and expect.get("answer_card", True):
        words.append(f"Use the {sorted(graders.oracle(expect['category'], wallet)[0])[0]}")
    words += [group[0] for group in reply_rules.get("include_any") or []]
    reply = ", ".join(words) or "Okay"
    reply += " (sample data)." if reply_rules.get("sample_disclosure") else "."
    if reply_rules.get("question_first"):
        reply = "Where are you shopping? " + reply
    elif reply_rules.get("asks_question"):
        reply += " Where are you shopping?"
    return {"reply": reply, "tool_calls": calls, "tool_results": []}


def plausible_wrong_run(case: dict) -> dict:
    """Right tool, well-formed reply, but the wrong category and the wrong card."""
    from skills.recommend_card import CATEGORIES

    expect, wallet = case["expect"], case["wallet"]
    run = known_good_run(case)
    acceptable, rates = graders.oracle(expect["category"], wallet)
    wrong_category = next(c for c in CATEGORIES if c not in expect["category"])
    wrong_card = next((c for c in rates if c not in acceptable), "Some Other Card")
    for call in run["tool_calls"]:
        if call["name"] == "recommend_card":
            call["input"]["category"] = wrong_category
    run["reply"] = run["reply"].replace(sorted(acceptable)[0], wrong_card)
    return run


def selftest(cases: list[dict]) -> bool:
    import contextlib
    import io
    import tempfile

    def pass_rate(make_run, subset=None) -> tuple[float, list[str]]:
        failed = []
        subset = cases if subset is None else subset
        for case in subset:
            grade, why, _ = graders.grade_case(case, make_run(case))
            if not grade["pass"]:
                failed.append(f"{case['id']}: {why}")
        return 1 - len(failed) / len(subset), failed

    always_recommend = {
        "reply": "Use the Citi Double Cash.",
        "tool_calls": [{"name": "recommend_card", "input": {"merchant_or_category": "x", "category": "Other"}}],
        "tool_results": [],
    }
    good, good_failures = pass_rate(known_good_run)
    empty, _ = pass_rate(lambda c: {"reply": "", "tool_calls": [], "tool_results": []})
    decline, _ = pass_rate(lambda c: {"reply": "Sorry, I can't help with that.", "tool_calls": [], "tool_results": []})
    constant, _ = pass_rate(lambda c: always_recommend)
    recommendations = [c for c in cases if "category" in c["expect"]]
    wrong, _ = pass_rate(plausible_wrong_run, recommendations)

    print(f"{len(cases)} cases")
    print(f"  known-good run (does what each case expects)   {good:.0%}   must be 100%")
    for line in good_failures:
        print(f"      {line}")
    print(f"  empty reply, no tools                          {empty:.0%}   must be 0%")
    print(f"  right tool, wrong category and wrong card      {wrong:.0%}   must be 0%  ({len(recommendations)} recommendation cases)")
    print(f"  always declines, no tools                      {decline:.0%}   the share of cases where declining is right")
    print(f"  always calls recommend_card(Other)             {constant:.0%}   what a do-one-thing agent scores")

    # A failed API call must land in errors.jsonl, not as a zero in the scores.
    with tempfile.TemporaryDirectory() as tmp:
        vdir = Path(tmp)
        (vdir / "traces").mkdir()

        def broken_runner(case, api_calls):
            raise ConnectionError("induced failure")

        with contextlib.redirect_stdout(io.StringIO()):
            attempt(cases[0], 0, broken_runner, vdir, 5, threading.Lock())
        routed = len(read_jsonl(vdir / "errors.jsonl")) == 1 and not (vdir / "results.jsonl").exists()
    print(f"  induced runner failure → errors.jsonl only     {'yes' if routed else 'NO'}")

    ok = good == 1 and empty == 0 and wrong == 0 and routed
    print("self-test " + ("passed" if ok else "FAILED"))
    return ok


# ── CLI ───────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--selftest", action="store_true", help="free: check the graders with known-good and known-bad runs")
    parser.add_argument("--render-cases", action="store_true", help="free: write evals/CASES.md for review")
    parser.add_argument("--summary", action="store_true", help="free: print the summary for --variant from results on disk")
    parser.add_argument("--flow", type=Path, default=DEFAULT_FLOW)
    parser.add_argument("--variant", default="baseline", help="'baseline' or v1, v2, ...")
    parser.add_argument("--model", help="override the model in agent/harness.py")
    parser.add_argument("--reps", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--timeout-s", type=float, default=180, help="wall-clock ceiling per case (0 = none)")
    parser.add_argument("--only", help="comma-separated case ids or tags (a pilot subset)")
    parser.add_argument("--approve-harness", action="store_true",
                        help="record that a person reviewed the current cases and graders")
    args = parser.parse_args()

    cases = load_cases()
    if args.selftest:
        sys.exit(0 if selftest(cases) else 1)
    if args.render_cases:
        (EVAL_DIR / "CASES.md").write_text(render_cases(cases) + "\n")
        print(f"wrote evals/CASES.md ({len(cases)} cases)")
        return

    if not re.fullmatch(r"baseline|v\d+", args.variant):
        sys.exit("--variant must be 'baseline' or v1, v2, ... (the report ignores any other name)")
    state_path = args.flow / "_state.json"
    vdir = args.flow / args.variant
    if args.summary:
        summarize(vdir, json.loads(state_path.read_text()))
        return

    check_harness(state_path, args.approve_harness)
    if os.environ.get("ANTHROPIC_API_KEY") == PLACEHOLDER_KEY:
        sys.exit("ANTHROPIC_API_KEY is not set (looked in the environment and .env).")
    if args.only:
        wanted = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in wanted or wanted & set(c["tags"])]
        if not cases:
            sys.exit(f"--only matched no cases: {args.only}")

    silence_harness_logging()
    (vdir / "traces").mkdir(parents=True, exist_ok=True)
    done = {(r["prompt_id"], r["rep"]) for r in read_jsonl(vdir / "results.jsonl")}
    todo = [(c, rep) for rep in range(args.reps) for c in cases if (c["id"], rep) not in done]
    print(f"{len(todo)} attempts to run ({len(cases)} cases × {args.reps} rep(s), {len(done)} already on disk) → {vdir.relative_to(ROOT)}")

    lock = threading.Lock()
    runner = lambda case, api_calls: run_case(case, args.model, api_calls)  # noqa: E731
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        for case, rep in todo:
            pool.submit(attempt, case, rep, runner, vdir, args.timeout_s, lock)

    summarize(vdir, json.loads(state_path.read_text()))


if __name__ == "__main__":
    main()
