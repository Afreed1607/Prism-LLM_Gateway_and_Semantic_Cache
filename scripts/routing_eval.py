#!/usr/bin/env python3
"""One-command routing eval for the ``auto`` alias.

Runs every prompt in data/routing_eval.jsonl through the difficulty classifier
(classification only, no upstream call) and reports accuracy per case, next to
the best possible length-only baseline for comparison.

    python3 scripts/routing_eval.py                       # offline, in-process heuristic
    python3 scripts/routing_eval.py --url http://localhost:8080 \
        --admin-token prism-admin-dev-token               # through the running gateway
                                                          # (uses whatever strategy it runs, e.g. hybrid)

Writes the full JSON report to reports/routing_eval.json. Exit code 1 if
accuracy is below --min-accuracy (default 0.8), so CI can gate on it.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from prism.core.difficulty import HeuristicClassifier  # noqa: E402

TIER_TO_ALIAS = {"simple": "fast", "complex": "smart"}


def load_cases(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def classify_local(prompt: str) -> tuple[str, str]:
    decision = HeuristicClassifier().classify_sync(prompt)
    return TIER_TO_ALIAS[decision.tier], f"[{decision.method}] {decision.reason}"


def classify_remote(url: str, token: str, prompt: str) -> tuple[str, str]:
    request = urllib.request.Request(
        f"{url.rstrip('/')}/admin/routing/classify",
        data=json.dumps({"prompt": prompt}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        body = json.loads(response.read())
    return body["alias"], f"[{body['method']}] {body['reason']}"


def best_length_baseline(cases: list[dict]) -> tuple[float, int]:
    """Accuracy of the best single word-count threshold (an upper bound for length-only routing)."""
    best = (0.0, 0)
    for threshold in range(1, 120):
        correct = sum(
            ("smart" if len(c["prompt"].split()) > threshold else "fast") == c["expected_tier"] for c in cases
        )
        best = max(best, (correct / len(cases), threshold))
    return best


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cases", default=str(ROOT / "data" / "routing_eval.jsonl"))
    parser.add_argument("--url", help="gateway URL; omit to classify in-process")
    parser.add_argument("--admin-token", default="prism-admin-dev-token")
    parser.add_argument("--min-accuracy", type=float, default=0.8)
    parser.add_argument("--out", default=str(ROOT / "reports" / "routing_eval.json"))
    args = parser.parse_args()

    cases = load_cases(Path(args.cases))
    results = []
    for case in cases:
        if args.url:
            actual, reason = classify_remote(args.url, args.admin_token, case["prompt"])
        else:
            actual, reason = classify_local(case["prompt"])
        # expected_tier is read only here, after classification, to grade it.
        results.append({"id": case["id"], "expected": case["expected_tier"], "actual": actual,
                        "correct": actual == case["expected_tier"], "note": case.get("note"), "reason": reason})

    correct = sum(r["correct"] for r in results)
    baseline_accuracy, baseline_threshold = best_length_baseline(cases)
    report = {
        "total": len(results),
        "correct": correct,
        "accuracy": round(correct / len(results), 3),
        "mode": "gateway" if args.url else "in-process heuristic",
        "length_only_baseline": {"accuracy": round(baseline_accuracy, 3), "best_word_threshold": baseline_threshold},
        "cases": results,
    }

    print(f"{'id':<11} {'expected':<8} {'actual':<7} {'':<4} reason")
    for r in results:
        print(
            f"{r['id']:<11} {r['expected']:<8} {r['actual']:<7} "
            f"{'OK' if r['correct'] else 'MISS':<4} {r['reason'][:90]}"
        )
    print(f"\naccuracy: {correct}/{len(results)} = {report['accuracy']:.0%}   "
          f"(best length-only baseline: {baseline_accuracy:.0%} at >{baseline_threshold} words)")
    misses = [r for r in results if not r["correct"]]
    if misses:
        print("misses:", ", ".join(f"{m['id']} ({m['note']})" for m in misses))

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2))
    print(f"report written to {out.relative_to(ROOT) if out.is_relative_to(ROOT) else out}")
    return 0 if report["accuracy"] >= args.min_accuracy else 1


if __name__ == "__main__":
    sys.exit(main())
