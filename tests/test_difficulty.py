import json

import pytest

from prism.core.difficulty import HeuristicClassifier, HybridClassifier, instruction_text
from prism.providers.base import UpstreamResponse
from prism.settings import PROJECT_ROOT

TIER = {"simple": "fast", "complex": "smart"}
classifier = HeuristicClassifier()


def route(prompt: str) -> str:
    return TIER[classifier.classify_sync(prompt).tier]


def eval_cases():
    path = PROJECT_ROOT / "data" / "routing_eval.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_eval_set_accuracy_beats_80_percent():
    cases = eval_cases()
    correct = sum(route(c["prompt"]) == c["expected_tier"] for c in cases)
    assert correct / len(cases) >= 0.8


@pytest.mark.parametrize("case_id", ["route_011", "route_012", "route_013", "route_019", "route_020"])
def test_short_but_hard_traps_go_smart(case_id):
    case = next(c for c in eval_cases() if c["id"] == case_id)
    assert route(case["prompt"]) == "smart"


@pytest.mark.parametrize("case_id", ["route_006", "route_007", "route_010"])
def test_long_but_trivial_traps_go_fast(case_id):
    case = next(c for c in eval_cases() if c["id"] == case_id)
    assert route(case["prompt"]) == "fast"


# Prompts written independently of the eval file, to measure generalization
# honestly. The classifier is not expected to get all of them; the two marked
# "known miss" need judgement the lexical heuristic cannot see.
HELD_OUT = [
    ("What's the boiling point of water in Celsius?", "fast"),
    ("Summarize this sentence in five words: The meeting moved to Tuesday.", "fast"),
    ("List three primary colors.", "fast"),
    ("Fix the grammar: 'their going to the store tomorrow and we was late'.", "fast"),
    ("What year did the Berlin Wall fall?", "fast"),
    ("Give me a synonym for 'happy'.", "fast"),
    ("Sort these numbers ascending: 5, 3, 9, 1.", "fast"),
    ("Here is a config file: host=db1, port=5432, user=app, pool=20, timeout=30s, ssl=on, "
     "replica=db2, retries=3. What port does it use?", "fast"),
    ("Explain the trade-offs between Raft and Paxos for a geo-replicated database.", "smart"),
    ("Why does a hash map degrade to O(n) lookups, and how do modern implementations prevent it?", "smart"),
    ("Design an idempotent payment webhook handler that survives retries and duplicate deliveries.", "smart"),
    ("Our Kafka consumers lag only during peak hours. Diagnose the likely root causes.", "smart"),
    ("Derive a closed form for the sum of the first n squares.", "smart"),
    ("Plan a phased rollout of a new pricing engine with a rollback strategy at each phase.", "smart"),
    ("What happens to our data if we switch Postgres replicas to asynchronous replication? "
     "Walk through the failure modes.", "smart"),  # known miss: no strong lexical signal
    ("Should we use a monorepo or polyrepo for 40 engineers? Recommend one and justify it.", "smart"),  # known miss
]


def test_held_out_generalization_is_at_least_80_percent():
    correct = sum(route(prompt) == expected for prompt, expected in HELD_OUT)
    accuracy = correct / len(HELD_OUT)
    print(f"held-out accuracy: {correct}/{len(HELD_OUT)} = {accuracy:.0%}")
    assert accuracy >= 0.8


def test_quoted_material_is_not_scored_as_instructions():
    prompt = "Translate this to French: 'Design a distributed system and prove it is correct.'"
    assert route(prompt) == "fast"
    assert "prove" not in instruction_text(prompt)


def test_reason_explains_the_decision():
    decision = classifier.classify_sync("Prove that there are infinitely many primes.")
    assert decision.tier == "complex" and "proof" in decision.reason


# ---------------------------------------------------------------------- hybrid / LLM judge


class FakeJudge:
    name = "openrouter"

    def __init__(self, reply: str | None = None, error: Exception | None = None):
        self.reply, self.error, self.calls = reply, error, 0

    async def complete(self, model, body):
        self.calls += 1
        if self.error:
            raise self.error
        return UpstreamResponse({"choices": [{"message": {"content": self.reply}}]}, None)


@pytest.mark.anyio
async def test_hybrid_skips_the_judge_when_heuristic_is_confident():
    judge = FakeJudge('{"tier": "simple", "reason": "x"}')
    decision = await HybridClassifier(classifier, judge, "m").classify("Prove that sqrt(2) is irrational.")
    assert decision.tier == "complex" and judge.calls == 0


@pytest.mark.anyio
async def test_hybrid_asks_the_judge_when_heuristic_is_unsure():
    judge = FakeJudge('{"tier": "complex", "reason": "needs a justified recommendation"}')
    prompt = "Should we use a monorepo or polyrepo for 40 engineers? Recommend one and justify it."
    decision = await HybridClassifier(classifier, judge, "m").classify(prompt)
    assert judge.calls == 1 and decision.tier == "complex" and decision.method == "llm_judge"


@pytest.mark.anyio
async def test_hybrid_falls_back_to_heuristic_when_judge_fails():
    judge = FakeJudge(error=TimeoutError("judge timed out"))
    prompt = "Should we use a monorepo or polyrepo for 40 engineers? Recommend one and justify it."
    decision = await HybridClassifier(classifier, judge, "m").classify(prompt)
    assert decision.method == "heuristic"
