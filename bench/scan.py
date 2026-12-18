"""Run PaddleOCR once, keep raw text local for repeatable parser experiments."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys
import time


def scan(directory):
    from receiptbot.ocr import Scanner
    scanner = Scanner()
    cache = directory / "ocr"
    cache.mkdir(exist_ok=True)
    for path in sorted(directory.glob("*.img")):
        dest = cache / f"{path.stem}.json"
        if dest.exists():
            continue
        start = time.monotonic()
        try:
            lines, qr, _ = scanner.read(path.read_bytes())
        except (ValueError, OSError) as exc:
            print(f"{path.name}: {type(exc).__name__}", file=sys.stderr)
            lines, qr = [], None
        elapsed = time.monotonic() - start
        dest.write_text(json.dumps({"lines": lines, "qr": qr, "seconds": elapsed},
                                   ensure_ascii=False), encoding="utf-8")
        print(path.name, len(lines), round(elapsed, 2), file=sys.stderr, flush=True)


def predict(directory):
    from receiptbot.parser import parse
    gold = (directory / "gold.jsonl").read_text(encoding="utf-8").splitlines()
    with (directory / "pred.jsonl").open("w", encoding="utf-8") as out:
        for record in gold:
            key = json.loads(record)["id"]
            cached = json.loads((directory / "ocr" / f"{key}.json").read_text(encoding="utf-8"))
            receipt = parse(cached["lines"], cached["qr"])
            row = {"id": key, **asdict(receipt), "ocr_total": receipt.total,
                   "total": receipt.effective_total, "sum_matches": receipt.matches}
            out.write(json.dumps(row, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--ocr-only", action="store_true")
    args = parser.parse_args()
    scan(args.directory)
    if not args.ocr_only:
        predict(args.directory)
