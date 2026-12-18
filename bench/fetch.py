"""Download pinned CDEK receipt images and prepare reference JSONL. Requires curl."""

import argparse
import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote


DATASET = "cdek-ocr/receipt-ocr-ru"
REV = "50a7383534b3fe498c49eff9e7bb35b20f300eba"
BASE = f"https://huggingface.co/datasets/{DATASET}/resolve/{REV}/"
MANIFEST = f"https://huggingface.co/api/datasets/{DATASET}/revision/{REV}"


def fetch(url, path):
    if path.exists() and path.stat().st_size:
        return
    temp = path.with_suffix(".part")
    subprocess.run([
        "curl", "--fail", "--silent", "--show-error", "--location",
        "--connect-timeout", "15", "--max-time", "90", "--retry", "4",
        "--retry-delay", "3", "--output", str(temp), url,
    ], check=True)
    if not temp.stat().st_size:
        raise ValueError(f"Empty download for {path.name}")
    temp.replace(path)


def kopecks(text):
    value = re.sub(r"\s+|руб\.?|₽", "", text or "", flags=re.I).replace(",", ".")
    if re.fullmatch(r"-?\d+(?:\.\d{1,2})?", value):
        return int(Decimal(value) * 100)
    return None


def reference(row):
    items = []
    for item in row.get("items") or []:
        name = (item.get("text") or "").strip()
        amount = kopecks(item.get("sum"))
        # Negative discount rows repeat savings already included in line amounts.
        if amount is None or amount < 0 or not name or name.casefold() == "не распознано":
            continue
        items.append({"name": name, "amount": amount})
    total = kopecks((row.get("total") or {}).get("text"))
    return {"id": row["image_id"], "items": items, "total": total}


def prepare(directory, manifest):
    directory.mkdir(parents=True, exist_ok=True)
    fetch(MANIFEST, manifest)
    info = json.loads(manifest.read_text(encoding="utf-8"))
    if info["sha"] != REV:
        raise ValueError("Wrong dataset revision")
    files = {f["rfilename"] for f in info["siblings"]}
    source = {}
    for split in ("validation", "test"):
        annotations = directory / f"{split}.jsonl"
        fetch(BASE + f"annotations/{split}.jsonl", annotations)
        with annotations.open(encoding="utf-8") as src:
            source[split] = [json.loads(line) for line in src]

    test_ids = {row["image_id"] for row in source["test"]}
    for split, rows in source.items():
        target = directory / split
        target.mkdir(exist_ok=True)
        seen = set(test_ids) if split == "validation" else set()
        gold, jobs = [], []
        for row in rows:
            key, image = row["image_id"], row["image"]
            ref = reference(row)
            if key in seen or not ref["items"]:
                continue
            if image not in files or not image.startswith(f"images/{split}/"):
                continue
            if not re.fullmatch(r"[a-zA-Z0-9._ -]+", key):
                raise ValueError("Invalid image id")
            seen.add(key)
            gold.append(json.dumps(ref, ensure_ascii=False))
            jobs.append((BASE + quote(image), target / f"{key}.img"))
            if split == "validation" and len(gold) == 20:
                break

        (target / "gold.jsonl").write_text("\n".join(gold) + "\n", encoding="utf-8")
        print(f"{split} selected {len(gold)} of {len(rows)} receipts", flush=True)
        with ThreadPoolExecutor(max_workers=6) as pool:
            tasks = [pool.submit(fetch, url, path) for url, path in jobs]
            for n, task in enumerate(tasks, 1):
                task.result()
                if n % 10 == 0 or n == len(tasks):
                    print(f"{split} {n}/{len(tasks)}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--manifest", type=Path)
    args = parser.parse_args()
    prepare(args.directory, args.manifest or args.directory / "dataset.json")
