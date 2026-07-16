#!/usr/bin/env python3
"""Instruction-budget gate: static token estimator over the bundle's
instruction surface, checked against budgets declared in budgets.json.

Deterministic, no-network, no-secrets, Python 3.11+ stdlib ONLY
(no tiktoken, no yaml library -- the budgets file is JSON).

Token estimation
----------------
Estimated tokens = ceil(chars / 4), where chars is the character count of
the file decoded as UTF-8. This heuristic is typically within +/-15% of
provider-reported token counts for English/Markdown prose; treat all
numbers here as estimates, not exact provider counts. Budgets include
headroom to absorb that error band.

Surfaces measured
-----------------
- "root": bundle.md plus all context/*.md summed (NON-recursive glob,
  matching the contract's literal `context/*.md` wording; nested subdirs
  such as context/shared/ are reference material pulled in selectively via
  explicit @mentions, not blanket-included in the assembled instructions).
- each agents/*.md: measured individually against the "agents_each" budget,
  unless the file has an explicit override in "grandfathered".

budgets.json schema (repo root)
-------------------------------
    {
      "root": <int>,                 # budget for the summed root surface
      "agents_each": <int>,          # default per-agent budget
      "grandfathered": {             # explicit per-file overrides
        "agents/<file>.md": <int>
      }
    }

Ratchet policy: budgets only ever ratchet DOWN over time, never up. Raising
a number in budgets.json (or adding a new grandfathered entry) should be
rejected in review absent extraordinary justification.

Note: the task contract's goal text mentions "budgets.yaml", but its
decisions block specifies budgets.json (authoritative) -- JSON is used so
the stdlib json module suffices.

Exit codes: 0 = all surfaces under budget; 1 = one or more breaches
(a per-file table is printed); 2 = configuration error.

Self-test: `python3 tools/check_instruction_budget.py --self-test` builds
temporary under-budget and over-budget fixture trees and asserts pass/fail
behavior. No pytest dependency.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass
class SurfaceResult:
    name: str
    est_tokens: int
    budget: int

    @property
    def over(self) -> bool:
        return self.est_tokens > self.budget


def estimate_tokens(chars: int) -> int:
    """ceil(chars / 4) -- see module docstring for the accuracy caveat."""
    return math.ceil(chars / 4)


def file_chars(path: Path) -> int:
    return len(path.read_text(encoding="utf-8"))


def load_budgets(budgets_path: Path) -> dict:
    try:
        data = json.loads(budgets_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SystemExit(f"config error: budgets file not found: {budgets_path}")
    except json.JSONDecodeError as exc:
        raise SystemExit(f"config error: invalid JSON in {budgets_path}: {exc}")
    for key in ("root", "agents_each", "grandfathered"):
        if key not in data:
            raise SystemExit(f"config error: missing key {key!r} in {budgets_path}")
    return data


def measure(repo_root: Path, budgets: dict) -> list[SurfaceResult]:
    results: list[SurfaceResult] = []

    # Root surface: bundle.md + context/*.md (non-recursive), summed.
    root_chars = 0
    bundle = repo_root / "bundle.md"
    if bundle.is_file():
        root_chars += file_chars(bundle)
    for md in sorted((repo_root / "context").glob("*.md")):
        root_chars += file_chars(md)
    results.append(
        SurfaceResult(
            name="root (bundle.md + context/*.md)",
            est_tokens=estimate_tokens(root_chars),
            budget=int(budgets["root"]),
        )
    )

    # Per-agent surfaces.
    grandfathered = budgets.get("grandfathered") or {}
    agents_each = int(budgets["agents_each"])
    for md in sorted((repo_root / "agents").glob("*.md")):
        rel = md.relative_to(repo_root).as_posix()
        budget = int(grandfathered.get(rel, agents_each))
        results.append(
            SurfaceResult(
                name=rel,
                est_tokens=estimate_tokens(file_chars(md)),
                budget=budget,
            )
        )
    return results


def report(results: list[SurfaceResult]) -> int:
    width = max(len(r.name) for r in results)
    breaches = [r for r in results if r.over]
    header = f"{'surface'.ljust(width)}  {'est_tokens':>10}  {'budget':>8}  status"
    print(header)
    print("-" * len(header))
    for r in results:
        status = "OVER" if r.over else "ok"
        print(f"{r.name.ljust(width)}  {r.est_tokens:>10}  {r.budget:>8}  {status}")
    if breaches:
        print(
            f"\nFAIL: {len(breaches)} surface(s) over budget. "
            "Trim the instruction surface; budgets ratchet down, never up."
        )
        return 1
    print(f"\nOK: all {len(results)} surfaces under budget.")
    return 0


def run_check(repo_root: Path, budgets_path: Path) -> int:
    budgets = load_budgets(budgets_path)
    results = measure(repo_root, budgets)
    return report(results)


# --------------------------- self-test -----------------------------------


def _write_fixture(root: Path, agent_chars: int, budgets: dict) -> None:
    (root / "context").mkdir(parents=True)
    (root / "agents").mkdir()
    (root / "bundle.md").write_text("b" * 400, encoding="utf-8")
    (root / "context" / "shared.md").write_text("c" * 400, encoding="utf-8")
    (root / "agents" / "worker.md").write_text("a" * agent_chars, encoding="utf-8")
    (root / "budgets.json").write_text(json.dumps(budgets), encoding="utf-8")


def self_test() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)

        # Fixture 1: everything comfortably under budget -> expect exit 0.
        under = base / "under"
        _write_fixture(
            under,
            agent_chars=400,  # 100 est tokens vs budget 500
            budgets={"root": 500, "agents_each": 500, "grandfathered": {}},
        )
        rc = run_check(under, under / "budgets.json")
        assert rc == 0, f"under-budget fixture should pass, got exit {rc}"

        # Fixture 2: agent over budget -> expect exit 1.
        over = base / "over"
        _write_fixture(
            over,
            agent_chars=4000,  # 1000 est tokens vs budget 500
            budgets={"root": 500, "agents_each": 500, "grandfathered": {}},
        )
        rc = run_check(over, over / "budgets.json")
        assert rc == 1, f"over-budget fixture should fail, got exit {rc}"

        # Fixture 3: same oversized agent but grandfathered -> expect exit 0.
        gf = base / "grandfathered"
        _write_fixture(
            gf,
            agent_chars=4000,  # 1000 est tokens, grandfathered at 1050
            budgets={
                "root": 500,
                "agents_each": 500,
                "grandfathered": {"agents/worker.md": 1050},
            },
        )
        rc = run_check(gf, gf / "budgets.json")
        assert rc == 0, f"grandfathered fixture should pass, got exit {rc}"

        # Fixture 4: root surface over budget -> expect exit 1.
        rover = base / "root-over"
        _write_fixture(
            rover,
            agent_chars=400,
            budgets={"root": 100, "agents_each": 500, "grandfathered": {}},
        )
        rc = run_check(rover, rover / "budgets.json")
        assert rc == 1, f"root-over fixture should fail, got exit {rc}"

    print("\nself-test: all 4 fixture checks passed.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Instruction-budget gate (stdlib-only, deterministic)."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root (default: parent of tools/).",
    )
    parser.add_argument(
        "--budgets",
        type=Path,
        default=None,
        help="Path to budgets.json (default: <repo-root>/budgets.json).",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run built-in fixture self-test and exit.",
    )
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    budgets_path = args.budgets or (args.repo_root / "budgets.json")
    return run_check(args.repo_root, budgets_path)


if __name__ == "__main__":
    sys.exit(main())
