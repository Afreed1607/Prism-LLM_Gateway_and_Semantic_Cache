#!/usr/bin/env python3
"""Live verification drills against a running gateway + mock providers.

    python3 scripts/drills.py cache      # paraphrase pairs + near-miss, both cache-enabled keys
    python3 scripts/drills.py failover   # down / slow / flaky / restore on alpha
    python3 scripts/drills.py latency    # gateway-added latency vs calling the mock directly
    python3 scripts/drills.py all

Standard library only, like the provided scripts. Uses fresh salts so earlier
runs never affect results.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import urllib.error
import urllib.request
import uuid

GATEWAY = "http://localhost:8080"
ALPHA = "http://localhost:9001"
RESEARCH_KEY = "prism-sk-research-4d5e6f"


def post(url: str, body: dict, headers: dict | None = None, timeout: float = 30) -> tuple[int, dict, dict]:
    request = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, {k.lower(): v for k, v in response.headers.items()}, json.loads(response.read())
    except urllib.error.HTTPError as err:
        return err.code, {k.lower(): v for k, v in err.headers.items()}, json.loads(err.read() or b"{}")


def chat(key: str, prompt: str, model: str = "fast", extra_headers: dict | None = None):
    return post(f"{GATEWAY}/v1/chat/completions",
                {"model": model, "messages": [{"role": "user", "content": prompt}]},
                {"Authorization": f"Bearer {key}", **(extra_headers or {})})


def set_alpha(**config) -> None:
    post(f"{ALPHA}/admin/config", config)


# --------------------------------------------------------------------------- cache


def drill_cache() -> bool:
    """Runs on the search key (threshold 0.92) and reports each similarity against
    both cache-enabled seed thresholds (search 0.92, free-tier 0.85). The free-tier
    key itself is not used here: its 10 rpm budget belongs to the load test."""
    print("\n== Semantic cache: sample pairs (data/sample_requests.jsonl), key prism-sk-search (0.92) ==")
    key, ok, salt = "prism-sk-search-1a2b3c", True, uuid.uuid4().hex[:8]
    steps = [
        ("req_cache_a1", "How do I reset my password on the dashboard?", "miss"),
        ("req_cache_a2", "What are the steps to reset my dashboard password?", "hit"),
        ("req_cache_a3", "How do I reset my two-factor authentication on the dashboard?", "miss"),
        ("req_cache_b1", "What is the refund policy for annual plans?", "miss"),
        ("req_cache_b2", "If I bought an annual plan, can I get my money back?", "hit (soft)"),
    ]
    print(f"  {'case':<13} {'expected':<11} {'got':<5} {'best sim':<9} {'@0.92':<6} {'@0.85':<6} verdict")
    for case_id, prompt, expected in steps:
        status, headers, _ = chat(key, f"({salt}) {prompt}")
        if status != 200:
            print(f"  {case_id:<13} HTTP {status} - cannot evaluate  FAIL")
            ok = False
            continue
        got = headers.get("x-prism-cache")
        sim = headers.get("x-prism-cache-similarity")
        at = lambda t, similarity=sim: "-" if similarity is None else ("hit" if float(similarity) >= t else "miss")  # noqa: E731
        verdict = "OK" if expected.startswith(got) else ("WARN" if "soft" in expected else "FAIL")
        ok &= verdict != "FAIL"
        print(f"  {case_id:<13} {expected:<11} {got:<5} {sim or '-':<9} {at(0.92):<6} {at(0.85):<6} {verdict}")
    return ok


# --------------------------------------------------------------------------- failover


def drill_failover() -> bool:
    print("\n== Failure drill on provider alpha (key: research, alias: fast) ==")
    ok = True

    def run(label: str, n: int, expect_provider: str, expect_fallback: str | None, max_seconds: float):
        """expect_fallback=None accepts either value (the flaky drill only requires success)."""
        nonlocal ok
        served, fallbacks, worst = [], [], 0.0
        for i in range(n):
            started = time.monotonic()
            status, headers, _ = chat(RESEARCH_KEY, f"drill {label} {i} {uuid.uuid4().hex[:6]}")
            worst = max(worst, time.monotonic() - started)
            served.append(headers.get("x-prism-provider") if status == 200 else f"HTTP {status}")
            fallbacks.append(headers.get("x-prism-fallback"))
        good = all(s.startswith(expect_provider) for s in served)
        good &= expect_fallback is None or all(f == expect_fallback for f in fallbacks)
        good &= worst <= max_seconds
        ok &= good
        print(f"  {label:<34} served by {sorted(set(served))}  fallback={sorted(set(fallbacks))}  "
              f"slowest {worst * 1000:.0f}ms  {'OK' if good else 'FAIL'}")

    try:
        set_alpha(mode="ok", latency_ms=0, fail_rate=0)
        run("baseline (healthy)", 3, "alpha/", "false", 2.0)
        set_alpha(mode="down")
        run("alpha down -> beta", 4, "beta/", "true", 2.0)
        set_alpha(mode="ok", latency_ms=3000)
        time.sleep(5.5)  # let alpha's circuit half-open so the next request really waits on it
        run("alpha slow 3s: 2s timeout -> beta", 1, "beta/", "true", 2.6)
        run("alpha slow 3s: circuit open -> beta", 3, "beta/", "true", 0.5)
        set_alpha(mode="ok", latency_ms=0)
        time.sleep(5.5)  # circuit breaker cooldown
        run("alpha restored -> back to primary", 3, "alpha/", "false", 2.0)
        set_alpha(fail_rate=0.3)
        run("alpha flaky 30% -> retries absorb", 15, "", None, 3.0)  # must succeed; provider may vary
    finally:
        set_alpha(mode="ok", latency_ms=0, fail_rate=0)
    return ok


# --------------------------------------------------------------------------- latency


def drill_latency(samples: int = 60) -> bool:
    print(f"\n== Gateway added latency ({samples} sequential non-streaming requests each) ==")
    body = {"model": "alpha-small", "messages": [{"role": "user", "content": "latency probe"}]}
    direct, via = [], []
    for i in range(samples):
        started = time.monotonic()
        post(f"{ALPHA}/v1/chat/completions", {**body, "messages": [{"role": "user", "content": f"probe {i}"}]},
             {"Authorization": "Bearer x"})
        direct.append((time.monotonic() - started) * 1000)
        started = time.monotonic()
        chat(RESEARCH_KEY, f"probe {i}")  # research key: cache disabled, so every call goes upstream
        via.append((time.monotonic() - started) * 1000)

    def p95(xs):
        return sorted(xs)[int(len(xs) * 0.95) - 1]

    print(
        f"  direct to mock : avg {statistics.mean(direct):6.1f}ms  "
        f"p50 {statistics.median(direct):6.1f}ms  p95 {p95(direct):6.1f}ms"
    )
    print(
        f"  through Prism  : avg {statistics.mean(via):6.1f}ms  "
        f"p50 {statistics.median(via):6.1f}ms  p95 {p95(via):6.1f}ms"
    )
    print(f"  added by Prism : avg {statistics.mean(via) - statistics.mean(direct):6.1f}ms  "
          f"p50 {statistics.median(via) - statistics.median(direct):6.1f}ms")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("drill", choices=["cache", "failover", "latency", "all"])
    args = parser.parse_args()
    results = []
    if args.drill in ("cache", "all"):
        results.append(drill_cache())
    if args.drill in ("failover", "all"):
        results.append(drill_failover())
    if args.drill in ("latency", "all"):
        results.append(drill_latency())
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
