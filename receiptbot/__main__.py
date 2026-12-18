"""Offline inspection for one or more files, without Telegram or the ledger."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

from .ocr import Scanner
from .types import Receipt, money


def preview(label: str, receipt: Receipt) -> str:
    lines = [label]
    for i, item in enumerate(receipt.items, 1):
        lines.append(f"{i:>2}. {item.name}  ·  {item.display_price()}" + (f" ⚠ {item.issue}" if item.issue else ""))
    if not receipt.items:
        lines.append("Позиции не найдены.")
    lines.append(f"Сумма позиций  {money(receipt.subtotal)}")
    for title, value in (("Итог из текста", receipt.total), ("Итог из QR", receipt.qr_total)):
        lines.append(f"{title}  {money(value) if value is not None else 'не найден'}")
    if receipt.total and receipt.qr_total and receipt.total != receipt.qr_total:
        lines.append("Текст и QR расходятся. Приоритет у QR.")
    lines.append("Сумма сошлась. Проверь названия и цены." if receipt.matches
                 else "Нужно проверить итог и позиции вручную.")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Распознать чеки локально, без записи долгов.")
    parser.add_argument("photos", type=Path, nargs="+")
    parser.add_argument("--json", action="store_true", help="Вывести JSONL, все суммы в копейках.")
    parser.add_argument("--lines", action="store_true", help="Показать исходный текст, включая реквизиты.")
    args = parser.parse_args()
    scanner = Scanner()
    errors = 0
    for path in args.photos:
        try:
            receipt, lines = scanner.analyze(path.read_bytes())
            if not args.json:
                print(preview(path.name, receipt))
                if args.lines:
                    print(*lines, sep="\n")
                continue
            result = {
                "file": path.name,
                "items": [asdict(item) for item in receipt.items],
                "skipped": receipt.skipped,
                "subtotal": receipt.subtotal,
                "ocr_total": receipt.total,
                "qr_total": receipt.qr_total,
                "total": receipt.effective_total,
                "sum_matches": receipt.matches,
            }
            if args.lines:
                result["lines"] = lines
            print(json.dumps(result, ensure_ascii=False))
        except (ValueError, OSError) as exc:
            print(f"{path.name} — ошибка чтения ({type(exc).__name__})", file=sys.stderr)
            errors += 1
    return int(errors > 0)


if __name__ == "__main__":
    sys.exit(main())
