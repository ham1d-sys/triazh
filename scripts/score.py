"""Run batch triage on gold-labelled input CSVs and score against gold labels.

Run from anywhere, no arguments:  python scripts/score.py
Gold labels:  data/<input file name>_gold_labels.csv, one per input file (e.g. support_tickets_test.csv
              is scored with data/support_tickets_test_gold_labels.csv).
Reads   data/input/<input file name>.csv and data/<input file name>_gold_labels.csv
Writes  data/scoring/<timestamp>_<input stem>/{summary.json,misses.csv}, one folder per input, and prints a
        combined score.
"""

import asyncio
import csv
import json
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv
from openai import AsyncOpenAI

from triazh.api.schema import TicketSchema
from triazh.application.settings import Settings
from triazh.application.triage import TriageAbortedError, TriageProcessor
from triazh.application.validate import validate_tickets

OVERALL_TARGET = 0.90
EDGE_TARGET = 0.80

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
INPUT_DIR = DATA_DIR / "input"
GOLD_SUFFIX = "_gold_labels.csv"
SCORING_DIR = DATA_DIR / "scoring"

TICKET_SCHEMA = TicketSchema(
    fieldnames=("ticket_id", "sender", "subject", "body", "received_at"),
    timestamp_format="%Y-%m-%d %H:%M:%S",
)


def ticket_id_key(row: dict[str, str]) -> str:
    """Match tickets across files by ticket_id."""
    return str(row.get("ticket_id", ""))


def load_tickets_csv(path: Path) -> list[dict[str, str]]:
    with open(path, encoding="utf-8", newline="") as csv_file:
        return list(csv.DictReader(csv_file))


def index_by_ticket_id(
    rows: list[dict[str, str]],
) -> dict[str, dict[str, str]]:
    return {ticket_id_key(row): row for row in rows}


def normalize_label(value: str | None) -> str:
    return (value or "").strip().lower()


def format_percentage(count: int, total: int) -> str:
    return f"{count}/{total} = {100 * count / total:.1f}%" if total else "n/a"


def score_results(
    run_label: str,
    gold_path: Path,
    triaged_rows: list[dict[str, str]],
    invalid_rows: list[dict[str, str]],
    review_rows: list[dict[str, str]],
) -> Counter[str]:
    """Score one input's triage results against one gold file, print and save the results."""
    triaged = index_by_ticket_id(triaged_rows)
    invalid = index_by_ticket_id(invalid_rows)
    review = index_by_ticket_id(review_rows)

    gold = load_tickets_csv(gold_path)
    valid = [row for row in gold if row["status"] == "valid"]
    bad = [row for row in gold if row["status"] == "invalid"]

    both = cat_ok = urg_ok = 0
    edge_total = edge_both = normal_total = normal_both = 0
    misses: list[tuple[str, bool, str, str]] = []

    for gold_row in valid:
        ticket_id = ticket_id_key(gold_row)
        is_edge = gold_row["is_edge"] == "yes"
        edge_total += is_edge
        normal_total += not is_edge
        if ticket_id in triaged:
            triaged_row = triaged[ticket_id]
            got_cat = normalize_label(triaged_row["category"])
            got_urg = normalize_label(triaged_row["urgency"])
            category_match = got_cat == gold_row["category"]
            urgency_match = got_urg == gold_row["urgency"]
            cat_ok += category_match
            urg_ok += urgency_match
            if category_match and urgency_match:
                both += 1
                edge_both += is_edge
                normal_both += not is_edge
            else:
                misses.append(
                    (
                        gold_row["ticket_id"],
                        is_edge,
                        gold_row["subject"],
                        f"expected {gold_row['category']}/{gold_row['urgency']}, got {got_cat}/{got_urg}",
                    )
                )
        elif ticket_id in review:
            misses.append(
                (
                    gold_row["ticket_id"],
                    is_edge,
                    gold_row["subject"],
                    f"in needs_review: {review[ticket_id]['reason']}",
                )
            )
        elif ticket_id in invalid:
            misses.append(
                (
                    gold_row["ticket_id"],
                    is_edge,
                    gold_row["subject"],
                    "wrongly rejected by validator",
                )
            )
        else:
            misses.append(
                (
                    gold_row["ticket_id"],
                    is_edge,
                    gold_row["subject"],
                    "not found in triage output",
                )
            )

    caught = 0
    validation_fails: list[tuple[str, str]] = []
    for gold_row in bad:
        ticket_id = ticket_id_key(gold_row)
        if ticket_id in invalid:
            caught += 1
            if gold_row["invalid_reason"] not in invalid[ticket_id]["reason"]:
                validation_fails.append(
                    (
                        gold_row["ticket_id"],
                        f"rejected, but reason differs: {invalid[ticket_id]['reason']}",
                    )
                )
        else:
            where = (
                "triaged"
                if ticket_id in triaged
                else "needs_review"
                if ticket_id in review
                else "no output"
            )
            validation_fails.append(
                (gold_row["ticket_id"], f"NOT rejected (found in {where})")
            )

    overall = both / len(valid)
    edge = edge_both / edge_total if edge_total else 0.0
    print(f"Scoring {gold_path.name} ({run_label})\n")
    print("=== Triage (valid tickets, category AND urgency must match) ===")
    overall_status = "PASS" if overall >= OVERALL_TARGET else "FAIL"
    edge_status = "PASS" if edge >= EDGE_TARGET else "FAIL"
    print(
        f"Overall : {format_percentage(both, len(valid))}   target {OVERALL_TARGET:.0%}  -> {overall_status}"
    )
    print(
        f"Edge    : {format_percentage(edge_both, edge_total)}   target {EDGE_TARGET:.0%}  -> {edge_status}"
    )
    print(f"Normal  : {format_percentage(normal_both, normal_total)}")
    print(f"Category only: {format_percentage(cat_ok, len(valid))}")
    print(f"Urgency only : {format_percentage(urg_ok, len(valid))}")
    print("\n=== Validation (invalid tickets) ===")
    print(f"Rejected correctly: {format_percentage(caught, len(bad))}")
    for tid, msg in validation_fails:
        print(f"  {tid}: {msg}")
    print(f"\n=== Misses ({len(misses)}) ===")
    for tid, is_edge, subj, msg in misses:
        print(f"  {tid} [{'edge' if is_edge else 'normal'}] {subj!r}: {msg}")

    results_dir = SCORING_DIR / run_label
    results_dir.mkdir(parents=True, exist_ok=True)

    summary = {
        "run": run_label,
        "overall": {
            "correct": both,
            "total": len(valid),
            "target": OVERALL_TARGET,
            "passed": overall >= OVERALL_TARGET,
        },
        "edge": {
            "correct": edge_both,
            "total": edge_total,
            "target": EDGE_TARGET,
            "passed": edge >= EDGE_TARGET,
        },
        "normal": {"correct": normal_both, "total": normal_total},
        "category_only": {"correct": cat_ok, "total": len(valid)},
        "urgency_only": {"correct": urg_ok, "total": len(valid)},
        "validation": {"correct": caught, "total": len(bad)},
    }
    with open(
        results_dir / "summary.json", "w", encoding="utf-8"
    ) as summary_file:
        json.dump(summary, summary_file, indent=2)

    with open(
        results_dir / "misses.csv", "w", encoding="utf-8", newline=""
    ) as misses_file:
        writer = csv.writer(misses_file)
        writer.writerow(["ticket_id", "kind", "is_edge", "subject", "detail"])
        for tid, is_edge, subj, msg in misses:
            writer.writerow(
                [tid, "triage", "yes" if is_edge else "no", subj, msg]
            )
        for tid, msg in validation_fails:
            writer.writerow([tid, "validation", "", "", msg])
    print(f"\nResults saved to {results_dir.relative_to(ROOT)}/")
    return Counter(
        valid=len(valid),
        both=both,
        cat_ok=cat_ok,
        urg_ok=urg_ok,
        edge_total=edge_total,
        edge_both=edge_both,
        normal_total=normal_total,
        normal_both=normal_both,
        bad=len(bad),
        caught=caught,
    )


def print_combined(totals: Counter[str], file_count: int) -> None:
    overall = totals["both"] / totals["valid"]
    edge = (
        totals["edge_both"] / totals["edge_total"]
        if totals["edge_total"]
        else 0.0
    )
    overall_status = "PASS" if overall >= OVERALL_TARGET else "FAIL"
    edge_status = "PASS" if edge >= EDGE_TARGET else "FAIL"
    print(f"\n{'=' * 60}\n=== Combined ({file_count} input files) ===")
    print(
        f"Overall : {format_percentage(totals['both'], totals['valid'])}   "
        f"target {OVERALL_TARGET:.0%}  -> {overall_status}"
    )
    print(
        f"Edge    : {format_percentage(totals['edge_both'], totals['edge_total'])}   "
        f"target {EDGE_TARGET:.0%}  -> {edge_status}"
    )
    print(
        f"Normal  : {format_percentage(totals['normal_both'], totals['normal_total'])}"
    )
    print(
        f"Category only: {format_percentage(totals['cat_ok'], totals['valid'])}"
    )
    print(
        f"Urgency only : {format_percentage(totals['urg_ok'], totals['valid'])}"
    )
    print(
        f"Validation rejected correctly: {format_percentage(totals['caught'], totals['bad'])}"
    )


async def run_and_score() -> None:
    gold_paths = sorted(DATA_DIR.glob(f"*{GOLD_SUFFIX}"))
    if not gold_paths:
        sys.exit(f"No *{GOLD_SUFFIX} files found in {DATA_DIR}.")

    inputs: list[tuple[Path, Path]] = []
    for gold_path in gold_paths:
        input_path = INPUT_DIR / (
            gold_path.name.removesuffix(GOLD_SUFFIX) + ".csv"
        )
        if not input_path.exists():
            sys.exit(
                f"Missing input CSV {input_path} for gold file {gold_path.name}."
            )
        inputs.append((input_path, gold_path))

    settings = Settings.from_environment()
    client = AsyncOpenAI(
        api_key=settings.openai_api_key,
        timeout=settings.api_timeout_seconds,
        max_retries=0,
    )

    timestamp = datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%SZ")
    totals: Counter[str] = Counter()

    for input_path, gold_path in inputs:
        tickets = load_tickets_csv(input_path)
        valid_tickets, invalid_tickets = validate_tickets(
            tickets, TICKET_SCHEMA
        )
        processor = TriageProcessor(
            settings, client, valid_tickets, TICKET_SCHEMA.fieldnames
        )
        try:
            await processor.triage_tickets()
        except TriageAbortedError as error:
            sys.exit(f"Aborted while triaging {input_path.name}: {error}")

        run_label = f"{timestamp}_{input_path.stem}"
        totals += score_results(
            run_label,
            gold_path,
            processor.triaged,
            invalid_tickets,
            processor.needs_review,
        )
        print()

    if len(inputs) > 1:
        print_combined(totals, len(inputs))


def main() -> None:
    load_dotenv()
    asyncio.run(run_and_score())


if __name__ == "__main__":
    main()
