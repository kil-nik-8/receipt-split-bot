import asyncio
import json
import unittest
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

from receiptbot import fx
from receiptbot.bot import Draft
from receiptbot.currency import Quote
from receiptbot.types import Item, Receipt


AT = int(datetime.fromisoformat("2026-02-12T00:02:50+00:00").timestamp())
RATES = {"USD": Decimal(1), "EUR": Decimal("0.8"), "RUB": Decimal(80)}


class RatesTest(unittest.IsolatedAsyncioTestCase):
    async def test_native_does_not_send_requests_or_accept_unknown_currency(self):
        with patch.object(fx, "_snapshot") as read:
            same = await fx.get_quote("KWD", "KWD", AT)
            self.assertEqual(same.convert(1234), 1234)
            for value in ([], 0, False, "EUR ", None, "BTC"):
                with self.assertRaises(ValueError):
                    await fx.get_quote(value, value, AT)
            with self.assertRaises(ValueError):
                await fx.get_quote("USD", "EUR", 10**13)
            read.assert_not_awaited()

    async def test_before_collection_at_midnight_uses_previous_hours_rate(self):
        readings = [(AT + 10, AT + 11, RATES), (AT - 170, AT + 30, RATES),
                    (AT - 3770, AT - 3150, RATES)]
        with patch.object(fx, "time", return_value=AT + 11), patch.object(
                fx, "_snapshot", side_effect=readings) as read:
            q = await fx.get_quote("EUR", "RUB", AT)
            self.assertEqual(q.convert(6000), 600000)
            self.assertEqual(q.rate_at, AT - 3770)
            self.assertEqual([x.args[0] for x in read.await_args_list],
                             ["latest.json", "history/2026/02/12/00.json", "history/2026/02/11/23.json"])

    async def test_unsupported_stale_and_future_rates_do_not_use_current_or_identity_rate(self):
        for result in (None, (AT, AT, {}), (AT + 1, AT + 1, RATES), (AT - 4*3600, AT - 100, RATES)):
            with patch.object(fx, "time", return_value=AT + 86400), patch.object(
                    fx, "_snapshot", return_value=result) as read:
                with self.assertRaises(fx.NoRate):
                    await fx.get_quote("EUR", "RUB", AT)
                self.assertNotIn("latest.json", [c.args[0] for c in read.await_args_list])

    async def test_coalesce_current_lookups_and_reuse_snapshot_for_other_pairs(self):
        with patch.object(fx, "_cache", fx.OrderedDict()), patch.object(fx, "time", return_value=AT), \
                patch.object(fx, "_read", return_value=(AT, AT, RATES)) as read:
            await asyncio.gather(*(fx.get_quote("USD", "RUB", AT) for _ in range(10)))
            q = await fx.get_quote("RUB", "EUR", AT)
            self.assertEqual(q.rate, Decimal("0.01"))
            read.assert_called_once_with("latest.json")

    def test_validate_snapshot_structure_and_decimal_rates(self):
        response = MagicMock(status_code=200)
        response.__enter__.return_value = response
        data = {"base": "USD", "timestamp": AT, "rates": {"USD": 1, "EUR": 0.912345, "RUB": -1, "JPY": True},
                "collected_at": "2026-02-12T00:07:22Z"}
        with patch.object(fx.requests, "get", return_value=response):
            response.iter_content.return_value = [json.dumps(data).encode()]
            self.assertEqual(fx._read("history/2026/02/12/00.json"),
                             (AT, AT + 272, {"USD": 1, "EUR": Decimal("0.912345")}))
            for invalid in (dict(base="RUB"), dict(rates=[]), dict(timestamp=False), dict(rates={"USD": 0})):
                response.iter_content.return_value = [json.dumps({**data, **invalid}).encode()]
                self.assertIsNone(fx._read("latest.json"))
            response.iter_content.return_value = [b"a"*65537]
            self.assertIsNone(fx._read("latest.json"))

    async def test_position_fractions_are_converted_before_rounding(self):
        draft = Draft(1, "test", Receipt([Item("Чай", 200, 2, 100), Item("Кофе", 100)], 300))
        fx.prepare_currency(draft, "RUB", AT)
        quote = Quote("JPY", "RUB", Decimal("0.51"), AT, AT - 100, "test")
        with patch.object(fx, "get_quote", return_value=quote):
            await fx.select_currency(draft, "JPY")
        self.assertEqual([p.amount for p in draft.options], [1, 1, 1])
        draft.claims[0] = {1, 2}
        self.assertEqual(fx.debt_shares(draft), {1: 26, 2: 25})
        draft.claims[1] = {2, 3}
        draft.claims[2] = {1, 3}
        self.assertEqual(fx.debt_shares(draft), {1: 51, 2: 51, 3: 51})
        before = deepcopy(vars(draft))
        with patch.object(fx, "get_quote", side_effect=fx.NoRate):
            with self.assertRaises(fx.NoRate):
                await fx.select_currency(draft, "EUR")
        self.assertEqual(before, vars(draft))
        await fx.select_currency(draft, "RUB")
        self.assertEqual(draft.total, 300)
        self.assertEqual(draft.claims, before["claims"])
        self.assertEqual(draft.shares(), fx.debt_shares(draft))

    async def test_fractional_ocr_must_be_corrected_before_whole_unit_currency(self):
        d = Draft(1, "test", Receipt([Item("Вода", 150)], 150))
        fx.prepare_currency(d, "JPY", AT)
        with self.assertRaises(ValueError):
            await fx.select_currency(d, "JPY")
        self.assertTrue(d.pending_currency)
        self.assertEqual(d.total, 150)
        d.correct("total", ["15"])
        d.correct("item", ["1", "15"])
        await fx.select_currency(d, "JPY")
        self.assertEqual(d.total, 15)
        self.assertEqual(d.options[0].amount, 15)
