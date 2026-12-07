"""Eval for the WBS generator (#48): does a goal become a plan the guard accepts?

agent-pm eval --suite wbs --model qwen3.5

A case passes when the model's plan passes the guard (no skeleton fallback), has a
sensible number of work items, and mentions the words the goal is about.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import yaml

from agentic_pm.evals.brief_summary import Result
from agentic_pm.llm import OpenAICompatibleProvider
from agentic_pm.llm.base import LLMProvider
from agentic_pm.wbs import generate_wbs

DEFAULT_CASES = Path(__file__).with_name("wbs_cases.yaml")


def load_cases(path: str | Path | None = None) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = yaml.safe_load(
        Path(path or DEFAULT_CASES).read_text(encoding="utf-8")
    )
    return cases


async def run_case(provider: LLMProvider, case: dict[str, Any]) -> Result:
    start = time.perf_counter()
    team = [{"handle": h, "role": r} for h, r in (case.get("team") or {}).items()]
    wbs = await generate_wbs(
        provider,
        case["goal"],
        ticket_language=case["ticket_language"],
        team=team,
        valid_owners={t["handle"] for t in team},
    )
    found = list(wbs.problems)
    plan = wbs.plan
    if not wbs.skeleton:
        low, high = case.get("items", [2, 40])
        if not low <= len(plan.items) <= high:
            found.append(f"{len(plan.items)} work items, expected {low}..{high}")
        text = " ".join(
            [plan.goal, *(m.title for m in plan.milestones), *(i.title for i in plan.items)]
            + [i.description for i in plan.items]
        ).lower()
        missing = [w for w in case.get("must_contain", []) if w.lower() not in text]
        if missing:
            found.append(f"missing {missing}")
    shown = (
        f"{len(plan.milestones)} milestones, {len(plan.items)} items, "
        f"{len(plan.questions)} questions"
    )
    return Result(case["id"], not found, time.perf_counter() - start, shown, found)


async def run(
    model: str, base_url: str, reasoning_effort: str | None, cases_path: str | None
) -> int:
    provider = OpenAICompatibleProvider(
        model=model,
        base_url=base_url,
        reasoning_effort=None if reasoning_effort in (None, "", "default") else reasoning_effort,
    )
    results = [await run_case(provider, c) for c in load_cases(cases_path)]
    await provider.aclose()
    passed = sum(r.passed for r in results)
    print(f"WBS generator · {model} · {passed}/{len(results)} passed\n")
    for r in results:
        print(f"{'✅' if r.passed else '❌'} {r.case_id} ({r.seconds:.1f}s)")
        if r.summary:
            print(f"   {r.summary}")
        for p in r.problems:
            print(f"   ↳ {p}")
    return 0 if passed == len(results) else 1
