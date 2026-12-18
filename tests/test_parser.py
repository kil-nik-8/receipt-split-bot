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
        self.assertEqual(r.items[1].issue, "7 × 90,00 ₽ = 630,00 ₽")

    def test_quantity_checks_keep_the_printed_charge_and_round_kopecks(self):
        r = parse(["Сок 1250.00*0.400 л =500.00", "Сыр 0.50 кг × 49,91", "=24,96 НДС 10%",
                   "Яблоки 0,325 кг × 49.90", "=16.21", "Какао 2 × 90.00 =170.00",
                   "Лимонад 500.00*0.400 л =210.00", "ИТОГ 921.17"])
        self.assertEqual([x.amount for x in r.items], [50000, 2496, 1621, 17000, 21000])
        self.assertEqual([x.issue for x in r.items], [None, None, "0,325 × 49,90 ₽ = 16,22 ₽",
                                                      "2 × 90,00 ₽ = 180,00 ₽",
                                                      "0,400 × 500,00 ₽ = 200,00 ₽"])
        self.assertTrue(all(x.quantity is None for x in r.items))
        self.assertTrue(r.matches)

    def test_damaged_subtotals_are_review_hints_not_charges(self):
        r = parse(["Лимонад 480.00*3 144000", "Компот 360.00*3 10800",
                   "Чай 480.00*3 =144000", "Морс 3 x 360.00 =10800", "Вода 10.00",
                   "ИТОГ 5050.00", "Коктейль 100.00*3 30000"])
        self.assertEqual(r.items, [Item("Вода", 1000)])
        self.assertEqual(r.skipped, ("Лимонад", "Компот", "Чай", "Морс"))
        self.assertFalse(r.matches)

    def test_quantity_with_decimal_places_never_becomes_a_charge(self):
        r = parse(["Огурцы 120.00*0.50 кг =60", "Сок 115.00*2.00 шт. =230",
                   "Сыр 120.00*0.50 кг =6000", "Слива 120.00*0.50 кг =60.00"])
        self.assertEqual([x.amount for x in r.items], [6000, 23000, 6000])
        self.assertEqual(r.skipped, ("Сыр",))

    def test_review_hints_exclude_payment_metadata_and_free_lines(self):
        r = parse(["ИНН 410.00*3 123000", "Карта 410.00*3 123000",
                   "Лимонад 123456 410.00*3 123000", "mail@example.com 410.00*3 123000",
                   "Соус 0.00*1 000", "НДС 5% =7.55"])
        self.assertEqual(r.items, [])
        self.assertEqual(r.skipped, ())

    def test_short_charges_require_confirmation_by_multiplication(self):
        r = parse(["Вода 90.00*2 =180", "Огурцы 38.90x0.530=20 62", "Кофе 100.00*1 =100.1",
                   "Сок 100.00*1 =10000"])
        self.assertEqual(r.items, [Item("Вода", 18000, 2, 9000), Item("Огурцы", 2062), Item("Кофе", 10000)])
        self.assertIn("цена за единицу", r.items[-1].issue)
        self.assertEqual(r.skipped, ("Сок",))

    def test_tax_fragments_cannot_become_dish_names(self):
        r = parse(["Овощной суп н облагается 320.00*1 =320.00", "НДется 0.00*1 шт. =0.00",
                   "НД не облагается соус 0.00*1 шт. =0.00", "облается 640.00*1 шт. =640.00",
                   "Равиоли", "НДС не облагается 560.00*2 шт. =1120.00", "ИТОГ 2080.00"])
        self.assertEqual(r.items, [Item("Овощной суп", 32000), Item("соус", 0),
                                   Item("Без названия", 64000), Item("Равиоли", 112000, 2, 56000)])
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
