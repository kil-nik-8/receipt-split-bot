"""Prices are signed integer minor units, never floats."""
from dataclasses import dataclass, field

from .currency import CURRENCIES, require_currency


@dataclass(frozen=True)
class Item:
    name: str
    amount: int
    quantity: int | None = None
    unit_price: int | None = None
    issue: str | None = field(default=None, compare=False)

    def display_price(self, currency: str = "RUB") -> str:
        if self.amount == 0:
            return f"{self.quantity} шт. · Бесплатно" if self.quantity else "Бесплатно"
        if self.quantity and self.quantity > 1 and self.unit_price is not None:
            return f"{self.quantity} × {money(self.unit_price, currency)} = {money(self.amount, currency)}"
        return money(self.amount, currency)


@dataclass(frozen=True)
class Receipt:
    items: list[Item]
    total: int | None
    qr_total: int | None = None
    receipt_id: str | None = None
    skipped: tuple[str, ...] = ()
    # Items retain their printed prices. Allocate a verified bill-wide
    # reduction only after splitting quantities into individual portions.
    discount: int = 0

    @property
    def subtotal(self) -> int:
        return sum(item.amount for item in self.items) - self.discount

    @property
    def effective_total(self) -> int | None:
        return self.qr_total or self.total

    @property
    def matches(self) -> bool:
        return bool(self.items and self.effective_total and self.effective_total > 0
                    and self.subtotal == self.effective_total)


def money(amount: int, currency: str = "RUB") -> str:
    digits = CURRENCIES[require_currency(currency)]
    units, minor = divmod(abs(amount), 10 ** digits)
    whole = f"{units:,}".replace(",", " ")
    fraction = f",{minor:0{digits}d}" if digits else ""
    suffix = "₽" if currency == "RUB" else currency
    return f"{'-' if amount < 0 else ''}{whole}{fraction} {suffix}"
