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
