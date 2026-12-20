import unittest

from receiptbot.amounts import parse_amount, parse_expense


class TestAmounts(unittest.TestCase):
    def test_receipt_amounts_still_require_a_single_number(self):
        self.assertEqual(parse_amount("0"), 0)
        self.assertEqual(parse_amount("12.3"), 1230)
        for value in ("1 200", "10₽", "12,345", "-1", "100000000"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_amount(value)

    def test_receipt_amounts_use_the_selected_precision(self):
        self.assertEqual(parse_amount("300", "JPY"), 300)
        self.assertEqual(parse_amount("1,236", "BHD"), 1236)
        self.assertEqual(parse_amount("30.5", "EUR"), 3050)
        for value, code in (("100,01", "JPY"), ("1.256", "USD"), ("1.2560", "BHD")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_amount(value, code)

    def test_manual_expense(self):
        cases = [
            ("1200 Такси", 120000, "Такси"),
            ("1 200,50 Такси до дома", 120050, "Такси до дома"),
            ("300₽ Кофе", 30000, "Кофе"),
            ("500", 50000, "Общий расход"),
            ("0.01 ₽", 1, "Общий расход"),
            ("1\u202f250\u00a0000.5₽ Аренда\nдома 22 мая", 125000050, "Аренда дома 22 мая"),
            ("99 999 999,99 ₽ 2 поездки", 9999999999, "2 поездки"),
            ("99999999 " + "а" * 80, 9999999900, "а" * 80),
        ]
        for text, amount, label in cases:
            with self.subTest(text=text):
                self.assertEqual(parse_expense(text.split()), (amount, label, "RUB"))

    def test_input_can_preserve_a_third_digit_until_currency_is_chosen(self):
        self.assertEqual(parse_expense("120.999".split()), (120999, "Общий расход", "KWD"))
        self.assertEqual(parse_expense("1 200,555".split()), (1200555, "Общий расход", "KWD"))

    def test_malformed_or_ambiguous_expenses(self):
        for text in ("", "Такси 1200", "0", "0,00 Кофе", "-10", "1e2", "120.999 ₽", "120.9999",
                     "1 20 такси", "1 200,555 ₽", "1 000 00", "1 2345", "1, 50", "5 ,50",
                     "9999 999", "123 456 789", "100000000", "10₽ ₽", "1 " + "ю" * 81):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "/expense"):
                parse_expense(text.split())
