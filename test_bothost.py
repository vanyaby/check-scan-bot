import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

import bot
from migration import ARCHIVE, PRIMARY, export, restore, wait_for_data
from server_fields import server_receipt


class ServerReceiptTests(unittest.TestCase):
    def test_fee_and_total(self):
        lines = ["Итого 110 ₽", "Сумма 100 ₽", "Комиссия 10 ₽"]
        self.assertEqual(server_receipt(lines, self.fail).amount, 10000)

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
        path = wait_for_data(self.root, "777")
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

    def test_no_polling_without_archive(self):
        self.archive.unlink()
        with patch("migration.time.sleep", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            wait_for_data(self.root, "777")
        self.assertFalse((self.root / "accounts").exists())

    def test_server_enters_polling_with_saved_offset(self):
        api = Mock()
        api.call.side_effect = [{"id": 777}, KeyboardInterrupt]
        with patch.dict(os.environ, {"BOT_TOKEN": "777:test"}, clear=True), \
                patch.object(bot, "SERVER", True), patch.object(bot, "RUNTIME", self.root), \
                patch.object(bot, "Telegram", return_value=api), patch("subprocess.run") as run, \
                self.assertRaises(KeyboardInterrupt):
            bot.main()
        self.assertIn("--check", run.call_args.args[0])
        self.assertEqual(api.call.call_args.args, ("getUpdates",))
        self.assertEqual(api.call.call_args.kwargs["offset"], 1234)

    def test_no_interactive_password_on_server(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(bot, "SERVER", True), \
                self.assertRaisesRegex(SystemExit, "BOT_TOKEN"):
            bot.main()


if __name__ == "__main__":
    unittest.main()
