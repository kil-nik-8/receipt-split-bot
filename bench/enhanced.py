"""Prepare the additional CDEK enhanced cohort after fetch.py. Requires pyarrow."""

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path

import pyarrow.parquet as pq

if __package__:
    from .fetch import BASE, reference
else:
    from fetch import BASE, reference


SHA256 = "ff92623ace2be2344c5d27c988309f5debf05f15a09f893d5209b7efac7bb3a2"


def base_id(key):
    key = re.sub(r"(?:\s+2)?_(?:bin|enh)(?:\s+2)?$", "", key.strip().casefold())
    return "".join(key.split())


def parquet_file(directory):
    path = directory / "test.parquet"
    source = path if path.exists() else path.with_suffix(".parquet.part")
    if source != path:
        subprocess.run([
            "curl", "--fail", "--silent", "--show-error", "--location",
            "--connect-timeout", "20", "--max-time", "600", "--retry", "3",
            "--output", str(source), BASE + "data/test-00000-of-00001.parquet",
        ], check=True)
    with source.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != SHA256:
            raise ValueError(f"Unexpected SHA-256 for {source}")
    if source != path:
        source.replace(path)
    return pq.ParquetFile(path)


def prepare(directory):
    seen = set()
    for split in ("validation", "test"):
        with (directory / split / "gold.jsonl").open(encoding="utf-8") as rows:
            seen.update(base_id(json.loads(line)["id"]) for line in rows)
    target = directory / "enhanced"
    target.mkdir(exist_ok=True)
    gold = []
    columns = ["image_id", "image", "item_sums", "item_texts", "total_text"]
    for batch in parquet_file(directory).iter_batches(batch_size=8, columns=columns):
        for row in batch.to_pylist():
            key = row["image_id"]
            if not re.fullmatch(r"[a-zA-Z0-9._ -]+_enh(?: 2)?", key) or base_id(key) in seen:
                continue
            ref = reference({
                "image_id": key,
                "total": {"text": row["total_text"]},
                "items": [
                    {"text": name, "sum": amount}
                    for name, amount in zip(row["item_texts"], row["item_sums"], strict=True)
                ],
            })
            if not ref["items"]:
                continue
            seen.add(base_id(key))
            gold.append(json.dumps(ref, ensure_ascii=False))
            (target / f"{key}.img").write_bytes(row["image"]["bytes"])
    (target / "gold.jsonl").write_text("\n".join(gold) + "\n", encoding="utf-8")
    print(f"enhanced selected {len(gold)} receipts")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    prepare(parser.parse_args().directory)
