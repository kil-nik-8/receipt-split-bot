"""Compare receipt JSONL files offline. Report only counts and gold row numbers."""

import argparse
import json
import unicodedata
from collections import Counter
from difflib import SequenceMatcher


THRESHOLD = 0.8


def load_rows(lines):
    rows = {}
    for number, line in enumerate(lines, 1):
        row = json.loads(line)
        key = row["id"]
        if not isinstance(key, str) or not key or key in rows:
            raise ValueError(f"Invalid or duplicate id on line {number}")
        if not isinstance(row["items"], list) or any(
            not isinstance(i["name"], str) or type(i["amount"]) is not int
            for i in row["items"]
        ):
            raise ValueError(f"Invalid items on line {number}. Use integer kopecks.")
        if row["total"] is not None and type(row["total"]) is not int:
            raise ValueError(f"Invalid total on line {number}. Use integer kopecks or null.")
        rows[key] = row
    return rows


def normalized(name):
    text = unicodedata.normalize("NFKC", name).casefold().replace("ё", "е")
    return "".join(c for c in text if c.isalnum())


def fuzzy_count(expected, actual):
    # Maximum bipartite matching. A greedy match may steal another item's only candidate.
    edges = [
        [
            j for j, (other, price) in enumerate(actual)
            if amount == price and name and other
            and SequenceMatcher(None, name, other, autojunk=False).ratio() >= THRESHOLD
        ]
        for name, amount in expected
    ]
    owner = {}

    def assign(i, seen):
        for j in edges[i]:
            if j in seen:
                continue
            seen.add(j)
            if j not in owner or assign(owner[j], seen):
                owner[j] = i
                return True
        return False

    return sum(assign(i, set()) for i in range(len(expected)))


def compare(number, gold, prediction):
    def items(row):
        return [(normalized(i["name"]), i["amount"]) for i in row["items"]]

    expected, actual = items(gold), items(prediction)
    prices = Counter(amount for _, amount in expected) & Counter(amount for _, amount in actual)
    pairs = Counter(expected) & Counter(actual)
    return {
        "row": number,
        "expected": len(expected),
        "predicted": len(actual),
        "amount": prices.total(),
        "strict": sum(count for (name, _), count in pairs.items() if name),
        "fuzzy": fuzzy_count(expected, actual),
        "total_found": prediction["total"] is not None,
        "total_correct": None if gold["total"] is None else gold["total"] == prediction["total"],
    }


def ratio(n, d):
    return round(n / d, 4) if d else None


def evaluate(gold, predictions):
    if not gold or predictions.keys() - gold.keys():
        raise ValueError("Empty reference or unexpected prediction ids")
    missing = {"items": [], "total": None}
    rows = [
        compare(n, row, predictions.get(key, missing))
        for n, (key, row) in enumerate(gold.items(), 1)
    ]
    # Some CDEK receipts lack line annotations. Keep them for total scoring only.
    labeled = [r for r in rows if r["expected"]]
    totals = [r for r in rows if r["total_correct"] is not None]
    expected = sum(r["expected"] for r in labeled)
    predicted = sum(r["predicted"] for r in labeled)
    found = sum(r["total_found"] for r in totals)
    correct = sum(r["total_correct"] for r in totals)

    def score(metric):
        matched = sum(r[metric] for r in labeled)
        complete = [r for r in labeled if r[metric] == r["expected"] == r["predicted"]]
        return {
            "matched": matched,
            "precision": ratio(matched, predicted),
            "recall": ratio(matched, expected),
            "f1": ratio(2 * matched, predicted + expected),
            "all_items": len(complete),
            "full_receipts": sum(r["total_correct"] is True for r in complete),
        }

    return {
        "receipts": len(rows),
        "with_items": len(labeled),
        "with_items_and_total": sum(r["total_correct"] is not None for r in labeled),
        "item_coverage": ratio(sum(r["predicted"] > 0 for r in labeled), len(labeled)),
        "gold_items": expected,
        "predicted_items": predicted,
        "totals": {
            "known": len(totals), "found": found, "correct": correct,
            "coverage": ratio(found, len(totals)), "accuracy": ratio(correct, len(totals)),
        },
        "amount": score("amount"),
        "strict": score("strict"),
        "fuzzy_threshold": THRESHOLD,
        "fuzzy": score("fuzzy"),
        "per_receipt": rows,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gold")
    parser.add_argument("predictions")
    args = parser.parse_args()
    with open(args.gold, encoding="utf-8") as gold, open(args.predictions, encoding="utf-8") as pred:
        print(json.dumps(evaluate(load_rows(gold), load_rows(pred)), indent=2))
