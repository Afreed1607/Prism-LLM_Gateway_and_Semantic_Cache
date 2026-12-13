"""Savings ledger, budget soft landing and the streaming cost trailer."""

import sqlite3

import pytest

from prism.models import RequestLogEntry, hash_key
from prism.storage.database import SCHEMA_PATH, Database
from tests.conftest import RESEARCH_KEY, SEARCH_KEY

pytestmark = pytest.mark.anyio

NANOS_PER_USD = 1_000_000_000


async def spend(gateway, key: str, usd: float) -> None:
    """Record prior spend for a key this month, as if earlier requests had been served."""
    await gateway.container.usage_repo.record(
        RequestLogEntry(requested_model="fast", key_hash=hash_key(key), team="seed",
                        cost_nanos=int(usd * NANOS_PER_USD))
    )


# ---------------------------------------------------------------------- savings ledger


async def test_direct_model_choice_saves_nothing(gateway):
    response = await gateway.chat(RESEARCH_KEY, "Prove that the square root of 2 is irrational.", model="smart")
    assert response.headers["x-prism-saved-usd"] == "0"
    assert response.headers["x-prism-downgraded"] == "false"


async def test_auto_routing_to_fast_records_savings_vs_strong_tier(gateway):
    response = await gateway.chat(RESEARCH_KEY, "Translate 'good morning' to Spanish.", model="auto")
    assert response.headers["x-prism-provider"] == "alpha/alpha-small"
    saved = float(response.headers["x-prism-saved-usd"])
    cost = float(response.headers["x-prism-cost-usd"])
    # alpha-large is 20x alpha-small on input and 25x on output.
    assert saved > 15 * cost


async def test_auto_routing_to_smart_saves_nothing(gateway):
    response = await gateway.chat(RESEARCH_KEY, "Prove that the square root of 2 is irrational.", model="auto")
    assert response.headers["x-prism-provider"] == "alpha/alpha-large"
    assert response.headers["x-prism-saved-usd"] == "0"


async def test_cache_hit_saves_what_the_original_answer_cost(gateway):
    first = await gateway.chat(SEARCH_KEY, "How do I reset my password on the dashboard?")
    hit = await gateway.chat(SEARCH_KEY, "What are the steps to reset my dashboard password?")
    assert hit.headers["x-prism-cache"] == "hit"
    assert hit.headers["x-prism-saved-usd"] == first.headers["x-prism-cost-usd"]


async def test_usage_api_sums_savings(gateway):
    a = await gateway.chat(RESEARCH_KEY, "Translate 'good morning' to Spanish.", model="auto")
    b = await gateway.chat(RESEARCH_KEY, "Translate 'thank you' to French.", model="auto")
    usage = (await gateway.admin(f"/admin/usage?key={RESEARCH_KEY}")).json()
    expected = float(a.headers["x-prism-saved-usd"]) + float(b.headers["x-prism-saved-usd"])
    assert usage["saved_usd"] == pytest.approx(expected, abs=1e-9)


# ---------------------------------------------------------------------- budget soft landing


async def test_below_threshold_smart_is_served_as_asked(gateway):
    await spend(gateway, RESEARCH_KEY, 100)  # 20% of the $500 budget
    response = await gateway.chat(RESEARCH_KEY, "hello", model="smart")
    assert response.headers["x-prism-provider"] == "alpha/alpha-large"
    assert response.headers["x-prism-downgraded"] == "false"


async def test_near_budget_smart_is_downgraded_to_fast(gateway):
    await spend(gateway, RESEARCH_KEY, 450)  # 90% of the $500 budget
    response = await gateway.chat(RESEARCH_KEY, "hello", model="smart")
    assert response.status_code == 200
    assert response.headers["x-prism-provider"] == "alpha/alpha-small"
    assert response.headers["x-prism-downgraded"] == "true"
    assert float(response.headers["x-prism-saved-usd"]) > 0

    log_entry = (await gateway.admin(f"/admin/logs?key={RESEARCH_KEY}&limit=1")).json()["logs"][0]
    assert log_entry["downgraded"] is True
    assert "budget guard: 90%" in log_entry["route_reason"]
    usage = (await gateway.admin(f"/admin/usage?key={RESEARCH_KEY}")).json()
    assert usage["downgrades"] == 1


async def test_near_budget_auto_hard_prompt_is_downgraded(gateway):
    await spend(gateway, RESEARCH_KEY, 450)
    response = await gateway.chat(RESEARCH_KEY, "Prove that the square root of 2 is irrational.", model="auto")
    assert response.headers["x-prism-provider"] == "alpha/alpha-small"
    assert response.headers["x-prism-downgraded"] == "true"


async def test_fast_is_never_downgraded(gateway):
    await spend(gateway, RESEARCH_KEY, 450)
    response = await gateway.chat(RESEARCH_KEY, "hello", model="fast")
    assert response.headers["x-prism-downgraded"] == "false"


async def test_hard_budget_wall_still_applies_after_downgrade(gateway):
    await spend(gateway, RESEARCH_KEY, 500)
    response = await gateway.chat(RESEARCH_KEY, "hello", model="smart")
    assert response.status_code == 402


# ---------------------------------------------------------------------- streaming cost


async def test_stream_header_says_pending_and_final_cost_arrives_before_done(gateway):
    response = await gateway.chat(RESEARCH_KEY, "Translate 'good morning' to Spanish.", model="auto", stream=True)
    assert response.headers["x-prism-cost-usd"] == "pending"
    lines = [line for line in response.text.splitlines() if line]
    trailer = next(line for line in lines if line.startswith(": x-prism-cost-usd="))
    assert lines.index(trailer) == len(lines) - 2 and lines[-1] == "data: [DONE]"

    fields = dict(part.split("=") for part in trailer[2:].split())
    await gateway.container.chat_service.drain()
    log_entry = (await gateway.admin(f"/admin/logs?key={RESEARCH_KEY}&limit=1")).json()["logs"][0]
    assert float(fields["x-prism-cost-usd"]) == pytest.approx(log_entry["cost_usd"], abs=1e-9)
    assert float(fields["x-prism-saved-usd"]) == pytest.approx(log_entry["saved_usd"], abs=1e-9)
    assert log_entry["saved_usd"] > 0


# ---------------------------------------------------------------------- migration


def test_old_database_gains_new_columns(tmp_path):
    path = tmp_path / "old.db"
    old_schema = "\n".join(line for line in SCHEMA_PATH.read_text().splitlines()
                           if not line.strip().startswith(("saved_nanos", "downgraded")))
    conn = sqlite3.connect(path)
    conn.executescript(old_schema)
    conn.close()

    db = Database(path)
    columns = db.run_sync(lambda c: {r["name"] for r in c.execute("PRAGMA table_info(request_logs)")})
    db.close()
    assert {"saved_nanos", "downgraded"} <= columns
