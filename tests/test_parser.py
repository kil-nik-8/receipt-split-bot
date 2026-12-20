import unittest
from receiptbot.parser import parse, totals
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

    def test_subtotal_ends_dishes_but_amount_due_wins_after_points(self):
        lines = ["Суп 380.00", "Чай 110.00", "Всего: 490.00", "Клуб БОНУСЫ -90.00",
                 "Предоплата", "Клуб Бонус 90.00 0.00", "Итого к оплате: 400.00", "Рубли 400.00"]
        self.assertEqual(totals(lines), (2, 40000))
        receipt = parse(lines)
        self.assertEqual([x.name for x in receipt.items], ["Суп", "Чай"])
        self.assertEqual(receipt.total, 40000)
        self.assertEqual(receipt.discount, 9000)
        self.assertTrue(receipt.matches)

    def test_require_the_printed_debit_and_an_independent_final_amount(self):
        body = ["Суп 220.00", "Чай 110.00", "Всего 330.00"]
        for line in (["Скидка 10% -33,00"], ["Списание бонусов", "−33.00"],
                     ["Списано 33 балла"], ["Скидка 20.00", "Оплачено бонусами 13.00"],
                     ["Бонусы −33.00", "Списано бонусами 33.00"]):
            with self.subTest(line=line):
                result = parse(body + line + ["Итого к оплате 297.00"])
                self.assertEqual((result.discount, result.subtotal, result.matches), (3300, 29700, True))
                self.assertEqual(sum(r.amount for r in result.items), 33000)
        self.assertTrue(parse(body + ["Бонусы -33.00"], 29700).matches)
        self.assertTrue(parse(["Рис 2000,00", "Списано бонусами 1 000", "К оплате 1000,00"]).matches)
        self.assertEqual(totals(["Сбор (+10%): 240,00", "Итого к оплате:"])[1], 24000)
        self.assertFalse(parse(["Рис 115.00", "Всего 125.00", "Скидка 15.00", "К оплате 100.00"]).matches)
        for line in ("Начислено 33 бонуса", "Остаток бонусов 33.00", "Бонусы 33.00",
                     "Бонусы -32.00", "Скидка 33%", "Скидка до 33%", "Предоплата 33.00", ""):
            with self.subTest(line=line):
                result = parse(body + [line, "К оплате 297,00"])
                self.assertEqual(result.discount, 0)
                self.assertFalse(result.matches)
        self.assertEqual(parse(body + ["Скидка 33.00", "К оплате 300.00"], 29700).discount, 0)
        self.assertEqual(parse(["Суп 297.00", "Скидка -33.00", "К оплате 297.00"]).discount, 0)

    def test_wrapped_menu_labels_and_a_price_offset_by_one_row(self):
        for a, b in (("Cold 250m1", "Салат 2.00 400.00"), ("Cold 250m1 400.00", "Салат 2.00")):
            with self.subTest(shifted=a):
                r = parse(["Блюдо Кол-во Сумма", "Tea 1.00 120.00", a, b, "с огурцом", "и сыром",
                           "Сок 1.00 100.00", "Всего: 620.00", "Бонусы −20.00", "К оплате 600.00"])
                self.assertTrue(r.matches)
                self.assertEqual(r.items, [Item("Tea Cold 250ml", 12000), Item("Салат с огурцом и сыром", 40000, 2, 20000),
                                           Item("Сок", 10000)])

    def test_standalone_total_and_ocr_lookalikes_are_never_items(self):
        for label in ("Всего:", "BCEГO", "ВСЕГ0", "B C E r O", "** Всего **"):
            for suffix in ([label + " = 1 230,50"], [label, "1 230,50 ₽"]):
                with self.subTest(suffix=suffix):
                    r = parse(["Рыба 1230.50", *suffix])
                    self.assertEqual(r.items, [Item("Рыба", 123050)])
                    self.assertEqual(r.total, 123050)
        self.assertEqual(totals(["Всего 400,00", "Итого 350.00", "K OПЛATE", "=320,00"]), (0, 32000))
        self.assertEqual(totals(["Всего: 1 200", "Начислено бонусов 20.00"]), (0, 120000))
        self.assertEqual(totals(["Всего: 1 200", "ИтогоКоплате 950,00"]), (0, 95000))
        self.assertEqual(totals(["Сумма заказа 500.00", "Списано 80 баллов", "Итого 420.00"]), (0, 42000))

    def test_item_counts_and_loyalty_metadata_are_not_grand_totals(self):
        r = parse(["Всего позиций: 3", "Всего 3 шт.", "Итог скидки: 10,00", "Всего скидок 10,00", "Клуб Бонусы: 45.00",
                   "Списано бонусов 25.00", "Оплачено бонусами: 25.00", "Чай 90,00"])
        self.assertEqual(r.items, [Item("Чай", 9000)])
        self.assertIsNone(r.total)

    def test_no_gross_or_bonus_payment_as_amount_due_after_redemption(self):
        for detail in ("Списание бонусов 20.00", "Скидка: 20.00", "Оплачено баллами: 20.00"):
            with self.subTest(detail=detail):
                lines = ["Сок 150.00", "Всего 150.00", detail]
                self.assertEqual(totals(lines), (1, None))
                self.assertEqual(totals(lines + ["К оплате:"]), (1, None))
                self.assertEqual(totals(lines + ["Оплачено картой 130.00"]), (1, 13000))
                self.assertEqual(totals(lines + ["Итого: 130.00"]), (1, 13000))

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
