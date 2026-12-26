import os
import subprocess
import sys
from importlib.util import find_spec
import io
from contextlib import redirect_stdout, closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

import bot
from migration import ARCHIVE, PRIMARY, export, restore, prepare_data
from server_fields import server_receipt


class ServerReceiptTests(unittest.TestCase):
    @unittest.skipUnless(find_spec("tesserocr"), "Local Mac uses Vision")
    def test_bundled_models_without_system_tessdata(self):
        worker = Path(__file__).resolve().with_name("server_ocr.py")
        with tempfile.TemporaryDirectory() as temp:
            result = subprocess.run(
                [sys.executable, worker, "--check"], cwd=temp,
                env={**os.environ, "TESSDATA_PREFIX": str(Path(temp) / "missing")},
                text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OCR готов (rus+eng)", result.stdout)
        self.assertIn(str(worker.parent / "tessdata"), result.stdout)

    def test_fee_and_total(self):
        lines = ["Итого 110 ₽", "Сумма 100 ₽", "Комиссия 10 ₽"]
        self.assertEqual(server_receipt(lines, self.fail).amount, 10000)

    def test_yandex_ruble_glyph_requires_corresponding_digits(self):
        def receipt(value, fee="—"):
            return ["Тип операции Исходящий перевод СБП", "Банк отправителя Яндекс Банк",
                    "Сумма операции " + value, "Комиссия " + fee, "Код авторизации TEST"]
        for damaged in ("15700,02", "15700002", "15,700,008"):
            self.assertEqual(server_receipt(receipt(damaged), lambda _: receipt("15 700,00 2", "=")).amount,
                             1570000)
        self.assertIsNone(server_receipt(receipt("15700,02"), lambda _: receipt("16 700,00 ₽")).amount)
        self.assertEqual(server_receipt(receipt("15 700,02 ₽"), self.fail).amount, 1570002)
        self.assertIsNone(server_receipt(receipt("15700,02"), lambda _: receipt("15700,02")).amount)

    def test_payment_order_needs_corresponding_words(self):
        order = ["Платёжное поручение № 12", "Сумма Двенадцать тысяч пять рублей 50 копеек"]
        self.assertEqual(server_receipt(order + ["Сумма 12 005-50"], self.fail).amount, 1200550)
        for lines in (order + ["Сумма 12 009-50"], order + ["Сумма 12005-00"],
                      order, ["Сумма 12005-50"]):
            self.assertIsNone(server_receipt(lines, lambda _: []).amount)

    def test_payment_order_table_borders_and_lookalikes(self):
        order = ["Платежное поручение № 12", "Сумма | Cro две тысячи рублей 00 копеек"]
        self.assertEqual(server_receipt(order + ["Сумма 102000-00"], self.fail).amount, 10200000)
        self.assertIsNone(server_receipt(order + ["Сумма 112000-00"], lambda _: []).amount)

    def test_detail_fallback_does_not_discard_evidence(self):
        first = ["Итого 110 ₽", "Сумма 100 2", "Комиссия 10 ₽"]
        zoom = ["Итого 110 2", "Сумма 100 ₽", "Комиссия 10 ₽"]
        def read(detail):
            return server_receipt(first, {"--detail": detail, "--zoom": zoom}.__getitem__)
        self.assertEqual(read(first).amount, 10000)
        self.assertIsNone(read(["Итого 110 ₽", "Сумма 99 ₽", "Комиссия ?"]).amount)
        self.assertIsNone(read(first + ["Сумма перевода ?"]).amount)
        self.assertTrue(read(first + ["Статус Отклонено"]).blocked)

    def test_wallet_zeros_only_in_the_title(self):
        lines = ["кошелёк", "18 ОООР", "12.07.2026 10:00:00", "Вид операции Перевод по СБП",
                 "Статус операции Выполнено", "Получатель", "Квитанция № 12345678"]
        self.assertEqual(server_receipt(lines, self.fail).amount, 1800000)
        self.assertIsNone(server_receipt(lines + ["Комиссия 12 ₽"], lambda _: []).amount)
        self.assertIsNone(server_receipt(["Сумма 18 ОООР"], lambda _: []).amount)

    def test_two_fields_read_independently(self):
        first = ["Сумма итого 1500 Р", "Вид операции Перевод по СБП", "Сумма операции 15002"]
        retry = ["Сумма итого 15002", first[1], "Сумма операции 1500 Р"]
        self.assertEqual(server_receipt(first, lambda _: retry).amount, 150000)
        self.assertIsNone(server_receipt(first, lambda _: [*retry[:2], "Сумма операции 1600 Р"]).amount)
        self.assertIsNone(server_receipt(first, lambda _: ["Сумма итого 1550 Р", *retry[1:]]).amount)

    def test_missing_table_and_status(self):
        lines = ["СПРАВКА", "по операции", "Операция совершена"]
        table = ["Сумма операции в валюте счета 12,300.55 RUB", "Сумма комиссии в валюте счета 80.00 RUB"]
        self.assertEqual(server_receipt(lines, lambda _: table).amount, 1230055)
        self.assertTrue(server_receipt(lines, lambda _: table + ["Статус В обработке"]).blocked)

    def test_fee_glyph_above_stamp(self):
        lines = ["Сумма операции 12000.00 Р", "Комиссия 0.002", "Печать банка"]
        def retry(mode):
            self.assertEqual(mode, "--detail")
            return [lines[0], "Комиссия 0.00 ₽", lines[2]]
        self.assertEqual(server_receipt(lines, retry).amount, 1200000)

    def test_yoomoney_header_can_have_a_separate_fee(self):
        lines = ["Номер кошелька", "4100000000000000", "Перевод на счет 4100000000000001",
                 "Комиссия: 10 Р", "Детали платежа"]
        second = lines[:3] + ["12000 Р"] + lines[3:] + ["«Ю Ман и»"]
        self.assertEqual(server_receipt(lines, lambda _: second).amount, 1200000)
        self.assertIsNone(server_receipt(lines, lambda _: second[:-1]).amount)

    def test_joined_total_is_still_checked(self):
        fields = ["Сумма:", "12 000,00 руб.", "Сумма комиссии:", "50,00 руб.", "Сумма сучётом комиссии:"]
        self.assertEqual(server_receipt(fields + ["12 050,00 руб."], self.fail).amount, 1200000)
        self.assertIsNone(server_receipt(fields + ["12 000,00 руб."], lambda _: []).amount)

    def test_lost_ruble_is_not_a_two(self):
        for text in ["50002", "100000002"]:
            with self.subTest(text=text):
                self.assertIsNone(server_receipt(["Сумма операции " + text], lambda _: []).amount)

    def test_wallet_header_recovered(self):
        lines = ["(кошелёк", "01.01.2020 10:00:00", "Вид операции Перевод по номеру телефона",
                 "Статус операции Выполнено", "Получатель", "Квитанция № 12345678"]
        retry = lambda _: ["кошелёк", "500 Р"] + lines[1:]
        self.assertEqual(server_receipt(lines, retry).amount, 50000)
        self.assertIsNone(server_receipt(lines + ["Комиссия 10 ₽"], retry).amount)

    def test_retry_cannot_hide_a_status_or_conflicting_amount(self):
        lines = ["Сумма 300 ₽", "Комиссия ?"]
        self.assertTrue(server_receipt(lines + ["Статус В обработке"], self.fail).blocked)
        self.assertTrue(server_receipt(lines, lambda _: ["Отклонено"]).blocked)
        self.assertIsNone(server_receipt(lines, lambda _: ["Сумма 300 ₽"]).amount)
        self.assertIsNone(server_receipt(lines, lambda _: ["Сумма 400 ₽", "Комиссия 0 ₽"]).amount)


class MigrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "mac"
        self.source.mkdir()
        (self.source / "token").write_text("private")
        db = sqlite3.connect(self.source / PRIMARY)
        primary = bot.Bot(db, None)
        accounts = bot.Accounts(primary, self.source)
        with db:
            db.execute("UPDATE account SET owner=7, pair=NULL, offset=1234")
            db.execute("INSERT INTO additional_accounts VALUES (9)")
        secondary = accounts.open_account(9)
        with secondary.db:
            secondary.db.execute("UPDATE account SET balance=1000")
        for account in accounts.bots():
            account.db.close()
        self.archive = self.root / ARCHIVE
        self.assertEqual(export(self.source, self.archive, "777"), 2)

    def test_restore_once(self):
        with zipfile.ZipFile(self.archive) as z:
            self.assertEqual(set(z.namelist()), {"bot_id", PRIMARY, "account-9.sqlite3"})
        path = restore(self.root, "777")
        db = sqlite3.connect(path / "account-9.sqlite3")
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT balance FROM account").fetchone()[0], 1000)
        with db:
            db.execute("UPDATE account SET balance=2000")
        self.assertEqual(restore(self.root, "777"), path)
        self.assertEqual(db.execute("SELECT balance FROM account").fetchone()[0], 2000)
        with self.assertRaises(ValueError):
            restore(self.root, "888")

    def test_wrong_bot_or_unsafe_archive(self):
        with self.assertRaises(ValueError):
            restore(self.root, "888")
        with zipfile.ZipFile(self.archive, "a") as z:
            z.writestr("../test", "invalid")
        with self.assertRaises(ValueError):
            restore(self.root, "777")
        self.assertFalse((self.root / "accounts").exists())

    def start_server(self, expected_offset):
        api = Mock()
        api.call.side_effect = [{"id": 777, "username": "example_bot"}, KeyboardInterrupt]
        output = io.StringIO()
        with patch.dict(os.environ, {"BOT_TOKEN": "777:test"}, clear=True), \
                patch.object(bot, "SERVER", True), patch.object(bot, "RUNTIME", self.root), \
                patch.object(bot, "Telegram", return_value=api), patch("subprocess.run") as run, \
                redirect_stdout(output), self.assertRaises(KeyboardInterrupt):
            bot.main()
        self.assertIn("--check", run.call_args.args[0])
        self.assertEqual(api.call.call_args.args, ("getUpdates",))
        self.assertEqual(api.call.call_args.kwargs["offset"], expected_offset)
        self.assertNotIn("777:test", output.getvalue())
        return output.getvalue()

    def test_no_archive_first_start_and_restart(self):
        self.archive.unlink()
        output = self.start_server(0)
        self.assertIn("https://t.me/example_bot?start=", output)
        self.assertEqual(self.start_server(0), output)
        path = self.root / "accounts"
        with closing(sqlite3.connect(path / PRIMARY)) as db:
            primary = bot.Bot(db, Mock())
            self.assertIn(primary.pair, output)
            self.assertIsNone(primary.account()["owner"])
            hub = bot.Accounts(primary, path)
            hub.update(self.message(1, 3, "/start"), 100)
            self.assertIsNone(primary.account()["owner"])
            hub.update(self.message(2, 7, "/start " + primary.pair), 100)
            self.assertEqual(primary.account()["owner"], 7)
            with db:
                primary.remember(8, 41, 50000, "connection")
        self.assertNotIn("?start=", self.start_server(3))
        with closing(sqlite3.connect(path / PRIMARY)) as db:
            self.assertEqual(db.execute("SELECT amount FROM written_balances").fetchone()[0], 50000)
        with self.assertRaises(ValueError):
            prepare_data(self.root, "888")

    @staticmethod
    def message(seq, uid, text):
        return {"update_id": seq, "message": {"chat": {"type": "private", "id": uid},
                                              "from": {"id": uid}, "text": text}}

    def test_invite_is_private_and_single_use(self):
        api = Mock()
        api.call.return_value = {"username": "example_bot"}
        path = prepare_data(self.root, "777")
        with closing(sqlite3.connect(path / PRIMARY)) as db:
            primary = bot.Bot(db, api)
            hub = bot.Accounts(primary, path)
            hub.update(self.message(1, 7, "/start " + primary.pair), 100)
            api.call.reset_mock()
            hub.update(self.message(2, 9, "/invite"), 100)
            api.call.assert_not_called()
            hub.update(self.message(3, 7, "/invite"), 100)
            sent = api.call.call_args.kwargs
            self.assertEqual(sent["chat_id"], 7)
            token = sent["text"].split("https://t.me/example_bot?start=")[1].split()[0]
            hub.update(self.message(4, 9, "/start " + token), 100)
            self.addCleanup(hub.extra[9].db.close)
            hub.update(self.message(5, 10, "/start " + token), 100)
            self.assertEqual(list(hub.extra), [9])
            api.call.reset_mock()
            hub.update(self.message(6, 9, "/invite"), 100)
            self.assertEqual(db.execute("SELECT count(*) FROM account_invites").fetchone()[0], 0)

    def test_pre_deploy_card_cannot_cancel_new_batch(self):
        with closing(sqlite3.connect(":memory:")) as db:
            primary = bot.Bot(db, Mock())
            db.execute("UPDATE account SET owner=7, pair=NULL")
            db.execute("INSERT INTO batches(id,card_mid,chat,first_mid) VALUES(1,20,8,2)")
            query = {"from": {"id": 7}, "message": {"chat": {"id": 7}, "message_id": 10},
                     "data": "no:1:0:None"}
            primary.callback(query)
            self.assertEqual(db.execute("SELECT state FROM batches").fetchone()[0], "open")
            query["message"]["message_id"] = 20
            primary.callback(query)
            self.assertEqual(db.execute("SELECT state FROM batches").fetchone()[0], "cancelled")

    def test_server_enters_polling_with_saved_offset(self):
        restore(self.root, "777")
        self.start_server(1234)

    def test_archive_is_not_loaded_implicitly(self):
        self.start_server(0)
        self.assertFalse((self.root / "accounts/account-9.sqlite3").exists())

    def test_no_interactive_password_on_server(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(bot, "SERVER", True), \
                self.assertRaisesRegex(SystemExit, "BOT_TOKEN"):
            bot.main()


if __name__ == "__main__":
    unittest.main()
