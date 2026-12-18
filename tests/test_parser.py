import unittest
from receiptbot.parser import parse
from receiptbot.types import Item


class TestParser(unittest.TestCase):
    def test_receipt(self):
        r = parse([
            "Онлайн-касса", "Кассовый чек", "Хлеб 4.50*1 =4.50",
            "НДС 5%", "ТОВАР", "Бульон куриный 89.10*1 =89.10", "Скидка 10% -10.40",
            "ИТОГ =93.60", "СУММА НДС =4.46", "БЕЗНАЛИЧНЫМИ =93.60", "Бонус 25.00",
        ])
        self.assertEqual(r.items, [Item("Хлеб", 450), Item("Бульон куриный", 8910)])
        self.assertEqual(r.total, 9360)
        self.assertTrue(r.matches)

    def test_multiplication_and_kopecks(self):
        r = parse(["Пицца 2 x 450,00 = 900,00", "Кофе 100.50*2", "Чай 2 × 90,00",
                   "Шоколад 0,325 х 49.90", "ИТОГО: 1 297,22 РУБ"])
        self.assertEqual(r.items, [Item("Пицца", 90000, 2, 45000), Item("Кофе", 20100, 2, 10050),
                                   Item("Чай", 18000, 2, 9000), Item("Шоколад", 1622)])
        self.assertTrue(r.matches)

    def test_multiline(self):
        r = parse(["Наименование Кол-во Сумма", "Гренки с сыром", "2 × 175,50 = 351,00",
                   "Фрукты 0,5 кг × 259,98", "=129,99 НДС 10%", "К ОПЛАТЕ", "=480,99"])
        self.assertEqual(r.items, [Item("Гренки с сыром", 35100, 2, 17550), Item("Фрукты", 12999)])
        self.assertTrue(r.matches)

    def test_discount_not_a_payment_or_positive_item(self):
        r = parse(["Пельмени 350,00", "Купон -50,00", "Итог 300,00"])
        self.assertEqual(r.subtotal, 35000)
        self.assertFalse(r.matches)

    def test_stray_tax_note_and_free_item(self):
        r = parse(["Вода 0.00*3 шт. =0.00", "НДС не облагается",
                   "Сырники НДС не облагается 120.00*2 шт. =240.00",
                   "НДС не облагается", "НДС 0% =0.00", "Скидка =0.00", "ИТОГ =240.00"])
        self.assertEqual(r.items, [Item("Вода", 0, 3, 0), Item("Сырники", 24000, 2, 12000)])
        self.assertTrue(r.matches)

    def test_quantity_unreadable_or_conflicts_with_printed_amount(self):
        r = parse(["Подарок 8*0.000 шт. =0.00", "Морс 90.00*7 шт. =180.00", "ИТОГ 180.00"])
        self.assertEqual(r.items, [Item("Подарок", 0), Item("Морс", 18000)])
        self.assertTrue(r.matches)

    def test_numeric_suffix_in_free_item_name(self):
        self.assertEqual(parse(["Набор 12 0.00*2 шт. =0.00"]).items, [Item("Набор 12", 0, 2, 0)])

    def test_total_never_derived_from_items(self):
        r = parse(["Борщ 235,00"])
        self.assertIsNone(r.effective_total)
        self.assertFalse(r.matches)
        self.assertEqual(parse(["Борщ 235,00"], 23500).effective_total, 23500)
        self.assertFalse(parse([]).matches)

    def test_qr_conflict_does_not_change_item_prices(self):
        r = parse(["Кофе =120,00", "ИТОГ: 120,00"], 18000, "hash")
        self.assertEqual((r.total, r.effective_total, r.subtotal), (12000, 18000, 12000))
        self.assertFalse(r.matches)

    def test_duplicates_and_integer_total(self):
        r = parse(["Багет 75.00", "Багет 75.00", "ИТОГ = 150"])
        self.assertEqual(r.items, [Item("Багет", 7500)] * 2)
        self.assertTrue(r.matches)

    def test_filter_service_lines(self):
        r = parse(["16.03.2025 13:15", "НДС 5% =7.55", "Карта 1234567890 20.00",
                   "Итого: 1 000,00", "Сдача 100,00"])
        self.assertEqual(r.items, [])
        self.assertEqual(r.total, 100000)
