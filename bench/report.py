"""Write only aggregate metrics. No image identifiers, OCR output or purchase data."""
import argparse
import json
from pathlib import Path
from statistics import median, quantiles

from .evaluate import load_rows, evaluate, ratio


def summarize(directory):
    with (directory / "gold.jsonl").open(encoding="utf-8") as f:
        gold = load_rows(f)
    with (directory / "pred.jsonl").open(encoding="utf-8") as f:
        pred = load_rows(f)
    if pred.keys() != gold.keys():
        raise ValueError("Incomplete run")
    report = evaluate(gold, pred)
    rows = report.pop("per_receipt")
    known = [k for k in gold if gold[k]["total"] is not None]
    report["reference_total_mismatch"] = sum(
        sum(x["amount"] for x in gold[k]["items"]) != gold[k]["total"] for k in known)
    for field in ("ocr_total", "qr_total"):
        found = [k for k in known if pred[k][field] is not None]
        correct = sum(pred[k][field] == gold[k]["total"] for k in found)
        report[field] = {"found": len(found), "correct": correct,
                         "accuracy": ratio(correct, len(known))}
    checked = [r for k, r in zip(gold, rows) if pred[k]["sum_matches"]]
    report["balanced"] = {
        "count": len(checked),
        "fuzzy_all_items": sum(r["fuzzy"] == r["expected"] == r["predicted"] for r in checked),
        "strict_all_items": sum(r["strict"] == r["expected"] == r["predicted"] for r in checked),
    }
    multi = [r for r in rows if r["expected"] > 1]
    report["multi_item"] = {
        "receipts": len(multi),
        "fuzzy_all_items": sum(r["fuzzy"] == r["expected"] == r["predicted"] for r in multi),
        "strict_all_items": sum(r["strict"] == r["expected"] == r["predicted"] for r in multi),
    }
    elapsed = [json.loads((directory / "ocr" / (key + ".json")).read_text(
        encoding="utf-8"))["seconds"] for key in gold]
    report["median_seconds"] = round(median(elapsed), 2)
    if len(elapsed) > 1:
        report["p90_seconds"] = round(quantiles(elapsed, n=10, method="inclusive")[8], 2)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    print(json.dumps({key: summarize(args.directory / key)
                      for key in ("test", "enhanced")}, indent=2))
