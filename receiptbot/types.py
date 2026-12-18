"""Prices are signed integer kopecks, never floats."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Item:
    name: str
    amount: int


@dataclass(frozen=True)
class Receipt:
    items: list[Item]
    total: int | None
    qr_total: int | None = None
    receipt_id: str | None = None

    @property
    def subtotal(self) -> int:
        return sum(item.amount for item in self.items)

    @property
    def effective_total(self) -> int | None:
        return self.qr_total or self.total

    @property
    def matches(self) -> bool:
        return bool(self.items and self.effective_total and self.effective_total > 0
                    and self.subtotal == self.effective_total)


def money(amount: int) -> str:
    rubles, kopecks = divmod(abs(amount), 100)
    whole = f"{rubles:,}".replace(",", " ")
    return f"{'-' if amount < 0 else ''}{whole},{kopecks:02d} ₽"
