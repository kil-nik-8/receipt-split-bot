"""Prices are signed integer kopecks, never floats."""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Item:
    name: str
    amount: int
    quantity: int | None = None
    unit_price: int | None = None
    issue: str | None = field(default=None, compare=False)
    note: str | None = field(default=None, compare=False)

    def display_price(self) -> str:
        if self.amount == 0:
            return f"{self.quantity} шт. · Бесплатно" if self.quantity else "Бесплатно"
        if self.quantity and self.quantity > 1 and self.unit_price is not None:
            return f"{self.quantity} × {money(self.unit_price)} = {money(self.amount)}"
        return money(self.amount)


@dataclass(frozen=True)
class Receipt:
    items: list[Item]
    total: int | None
    qr_total: int | None = None
    receipt_id: str | None = None
    skipped: tuple[str, ...] = ()
    title: str | None = None
    date: str | None = None
    source: str = "ocr"
    dropped: tuple[Item, ...] = ()
    discount: int = 0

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
