"""Measure how well each search method finds the right runbook.

    uv run python evals/retrieval_eval.py
    uv run python evals/retrieval_eval.py --min-hit3 0.9   # exit with an error if quality drops (used by CI)

Each question lists the document(s) that a good search should return. For every
method we report:
  hit@1  how often the first result comes from a right document
  hit@3  how often a right document is somewhere in the top 3 (what the agent sees by default)
  MRR    mean reciprocal rank: 1 if the first right result is at rank 1, 1/2 at rank 2, 1/3 at rank 3...
         averaged over all questions, looking at the top 5. Higher is better; 1.0 is perfect.
Results are also saved to evals/results/retrieval.md.
"""

import os
import sys
import time
from datetime import datetime
from pathlib import Path

# This test measures RUNBOOK search, so leave OpsPilot's own postmortems out of the index.
os.environ.setdefault("OPSPILOT_USE_POSTMORTEMS", "0")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from opspilot.knowledge import METHODS, KnowledgeBase  # noqa: E402

# (question, documents that count as a right answer). Mix of pasted error messages and plain questions.
QUESTIONS = [
    ("TimeoutError calling bank (limit 10 ms)", ["timeouts-and-slow-dependencies"]),
    ("payments timing out when calling the bank", ["timeouts-and-slow-dependencies"]),
    ("the external bank is slow, should I restart payments?", ["timeouts-and-slow-dependencies"]),
    ("container exited with code 137 and OOMKilled is true", ["memory-leaks", "service-down"]),
    ("memory keeps growing until the service gets killed", ["memory-leaks"]),
    ("what does a 503 from another service mean", ["service-catalog", "checkout-failures"]),
    ("sqlite3.OperationalError: database is locked", ["inventory-database-errors"]),
    ("a feature flag was turned on and orders started failing", ["config-changes-and-feature-flags"]),
    ("PricingError: no discount rule for product 'mug'", ["config-changes-and-feature-flags"]),
    ("how do I undo a bad setting change", ["config-changes-and-feature-flags"]),
    ("service is using all of its CPU but traffic is normal", ["cpu-saturation"]),
    ("a background job started and the service got slow", ["cpu-saturation"]),
    ("Prometheus cannot reach the payments service", ["service-down"]),
    ("application crashed with a fatal error and stays down", ["service-down"]),
    ("alarm is still firing but the error rate is already back to normal", ["false-alarms"]),
    ("is it safe to restart the gateway when checkouts fail", ["checkout-failures"]),
    ("customers cannot buy anything, lots of 5xx errors at the gateway", ["checkout-failures"]),
    ("which services does orders depend on", ["service-catalog"]),
]


def first_right_rank(results: list[dict], right: list[str]) -> int | None:
    for rank, result in enumerate(results, start=1):
        if Path(result["source"]).stem in right:
            return rank
    return None


def main() -> None:
    knowledge = KnowledgeBase()
    rows, misses = [], []
    for method in METHODS:
        ranks, started = [], time.perf_counter()
        for question, right in QUESTIONS:
            rank = first_right_rank(knowledge.search(question, k=5, method=method), right)
            ranks.append(rank)
            if method == "hybrid+rerank" and rank != 1:
                misses.append((question, right, rank))
        seconds = (time.perf_counter() - started) / len(QUESTIONS)
        n = len(QUESTIONS)
        rows.append(
            (
                method,
                sum(r == 1 for r in ranks) / n,
                sum(r is not None and r <= 3 for r in ranks) / n,
                sum(1 / r for r in ranks if r) / n,
                seconds * 1000,
            )
        )

    table = ["| Method | hit@1 | hit@3 | MRR | ms per search |", "|---|---|---|---|---|"]
    table += [f"| {m} | {h1:.0%} | {h3:.0%} | {mrr:.2f} | {ms:.0f} |" for m, h1, h3, mrr, ms in rows]
    report = [f"# Retrieval results ({len(QUESTIONS)} questions, {datetime.now():%Y-%m-%d %H:%M})", "", *table, ""]
    if misses:
        report += ["Questions where hybrid+rerank did not put a right document first:", ""]
        report += [f"- {q!r}: wanted {', '.join(r)}; first right result at rank {rank or 'not in top 5'}" for q, r, rank in misses]
    text = "\n".join(report)
    print(text)
    out = Path(__file__).resolve().parent / "results" / "retrieval.md"
    out.parent.mkdir(exist_ok=True)
    out.write_text(text + "\n", encoding="utf-8")
    return {m: h3 for m, _, h3, _, _ in rows}


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--min-hit3", type=float, help="fail if the default method's hit@3 falls below this")
    args = parser.parse_args()
    hit3 = main()
    if args.min_hit3 is not None and hit3["hybrid+rerank"] < args.min_hit3:
        sys.exit(f"Retrieval quality dropped: hit@3 {hit3['hybrid+rerank']:.0%} is below {args.min_hit3:.0%}")
