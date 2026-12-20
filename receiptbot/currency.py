"""Currency precision and immutable, exact exchange rates for one operation."""

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction


# ISO 4217 List One (SIX, 2026-09-17), excluding funds and codes without minor units.
# https://www.six-group.com/dam/download/financial-information/data-center/iso-currrency/lists/list-one.xml
CURRENCIES: dict[str, int] = {
    **dict.fromkeys("BIF CLP DJF GNF ISK JPY KMF KRW PYG RWF UGX VND VUV XAF XOF XPF".split(), 0),
    **dict.fromkeys("""
        AED AFN ALL AMD AOA ARS AUD AWG AZN BAM BBD BDT BMD BND BOB BRL BSD BTN BWP BYN BZD
        CAD CDF CHF CNY COP CRC CUP CVE CZK DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS
        GIP GMD GTQ GYD HKD HNL HTG HUF IDR ILS INR IRR JMD KES KGS KHR KPW KYD KZT LAK LBP
        LKR LRD LSL MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN NAD NGN NIO NOK
        NPR NZD PAB PEN PGK PHP PKR PLN QAR RON RSD RUB SAR SBD SCR SDG SEK SGD SHP SLE SOS
        SRD SSP STN SVC SYP SZL THB TJS TMT TOP TRY TTD TWD TZS UAH USD UYU UZS VED VES WST
        XCD XCG YER ZAR ZMW ZWG
    """.split(), 2),
    **dict.fromkeys("BHD IQD JOD KWD LYD OMR TND".split(), 3),
}


def require_currency(code: str) -> str:
    if not isinstance(code, str) or code not in CURRENCIES:
        raise ValueError("Выберите валюту из списка.")
    return code


def _scale(code: str) -> int:
    return 10 ** CURRENCIES[require_currency(code)]


def rescale(amount: int, old_code: str, new_code: str) -> int:
    """Reinterpret a typed number or OCR price in a new currency without exchanging it."""
    if type(amount) is not int:
        raise ValueError("Проверьте сумму.")
    result, remainder = divmod(amount * _scale(new_code), _scale(old_code))
    if remainder:
        if not CURRENCIES[new_code]:
            raise ValueError(f"В валюте {new_code} укажите целую сумму.")
        raise ValueError(f"В валюте {new_code} укажите не более {CURRENCIES[new_code]} знаков после запятой.")
    return result


@dataclass(frozen=True)
class Quote:
    """Group currency per unit of the original currency, fixed at the operation time."""

    currency: str
    group_currency: str
    rate: Decimal
    occurred_at: int
    rate_at: int
    source: str

    def __post_init__(self):
        require_currency(self.currency)
        require_currency(self.group_currency)
        if (not isinstance(self.rate, Decimal) or not self.rate.is_finite() or self.rate <= 0
                or not -100 <= self.rate.as_tuple().exponent <= 20 or self.rate.adjusted() > 20
                or (self.currency == self.group_currency and self.rate != 1)
                or type(self.occurred_at) is not int or type(self.rate_at) is not int
                or not 0 <= self.rate_at <= self.occurred_at or not isinstance(self.source, str)):
            raise ValueError("Некорректный курс или время операции.")

    @property
    def _factor(self) -> Fraction:
        # An exact ratio avoids intermediate rounding even for a long decimal cross-rate.
        return Fraction(self.rate) * _scale(self.group_currency) / _scale(self.currency)

    def convert(self, amount: int) -> int:
        """Convert integer minor units with one half-up rounding at the end."""
        if type(amount) is not int:
            raise ValueError("Проверьте сумму.")
        result = int(abs(amount) * self._factor + Fraction(1, 2))
        return -result if amount < 0 else result

    def allocate(self, shares: dict[int, int | Fraction]) -> dict[int, int]:
        """Distribute the rounded total by largest remainder, ties by Telegram user ID."""
        if any(type(n) not in (int, Fraction) or n < 0 for n in shares.values()):
            raise ValueError("Некорректные доли участников.")
        factor = self._factor
        exact = {uid: part * factor for uid, part in shares.items()}
        result = {uid: int(value) for uid, value in exact.items()}
        extra = int(sum(exact.values()) + Fraction(1, 2)) - sum(result.values())
        order = sorted(exact, key=lambda uid: (result[uid] - exact[uid], uid))
        for uid in order[:extra]:
            result[uid] += 1
        return result

    def as_dict(self) -> dict:
        return dict(currency=self.currency, groupCurrency=self.group_currency, rate=str(self.rate),
                    occurredAt=self.occurred_at, rateAt=self.rate_at, source=self.source)
