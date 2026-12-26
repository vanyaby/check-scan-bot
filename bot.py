"""Личный Telegram-бот для учёта исходящих переводов."""
import getpass
import hashlib
import http.client
from html import escape
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, getproxies, proxy_bypass, urlopen

from bot_menu import Menu
from receipt_fields import (Receipt, SBER_TRANSFER, display, money, parse_receipt, receipt_lines,
                            sber_body_payment, sber_ocr_layout, sber_ocr_matches_amount)

ROOT = Path(__file__).resolve().parent
SERVER = sys.platform == "linux" or os.environ.get("CHECK_SCAN_OCR") == "tesseract"
RUNTIME = Path(os.environ.get("DATA_DIR") or "/app/data") if SERVER else ROOT / ".runtime"
HELP = ("Подключи меня в Telegram через Настройки → Автоматизация чатов. "
        "Напиши текущий баланс отдельным сообщением собеседнику, например 150,000, "
        "затем отправь чек туда же. Расчёт придёт сюда. Для общего расчёта отправь фото альбомом.")


def written_balance(msg):
    if msg.get("forward_origin") or msg.get("via_bot"):
        return None
    text = msg.get("text", "").strip()
    match = re.fullmatch(r"(?:(?:баланс|остаток)\s*[:=]?\s*)?([−-]?)(\d[\d .,\u00a0\u202f]*)(?:\s*(?:₽|руб\.?))?", text, re.I)
    if not match:
        return None
    try:
        value = money(match[2])
    except ValueError:
        return None
    return -value if match[1] else value


def receipt_ocr(data, *options):
    try:
        command = [sys.executable, ROOT / "server_ocr.py"] if SERVER else [RUNTIME / "receipt-ocr"]
        proc = subprocess.run([*command, *options], input=data, capture_output=True,
                              check=True, timeout=10 if options else 30)
        return json.loads(proc.stdout)
    except (subprocess.SubprocessError, ValueError):
        return []


def receipt_ocr_lines(data, *, sber_retry=False, mode=None):
    if sber_retry:
        mode = "--sber-retry"
    boxes = receipt_ocr(data, mode) if mode else receipt_ocr(data)
    rows = []
    for box in sorted(boxes, key=lambda b: -b["y"]):
        if not rows or abs(rows[-1][0]["y"] - box["y"]) > 0.55 * min(rows[-1][0]["h"], box["h"]):
            rows.append([])
        rows[-1].append(box)
    return receipt_lines(rows)


def read_receipt(data):
    lines = receipt_ocr_lines(data)
    if not lines:
        return Receipt()
    if SERVER:
        from server_fields import server_receipt
        return server_receipt(lines, lambda mode: receipt_ocr_lines(data, mode=mode))
    result = parse_receipt(lines)
    if result.amount is not None or result.blocked or not sber_ocr_layout(lines):
        return result
    retry_lines = receipt_ocr_lines(data, sber_retry=True)
    if sber_ocr_layout(retry_lines):
        retry = parse_receipt(retry_lines)
        if retry.blocked:
            return retry
        if (retry.amount is not None and sber_ocr_matches_amount(lines, retry.amount)
                and (not result.number or not retry.number or result.number == retry.number)):
            retry.number = retry.number or result.number
            return retry
    phone = "Перевод по номеру телефона" in lines[:6]
    template = any(SBER_TRANSFER.fullmatch(line) for line in lines[:8])
    bodies = receipt_ocr(data, "--sber-body")
    samples = [sber_body_payment(body, phone=phone) for body in bodies]
    if bodies and not any(samples):
        samples = [sber_body_payment(body, phone=phone) for body in receipt_ocr(data, "--sber-body-gray")]
    payments = {payment for payment in samples if payment is not None}
    if len(payments) == 1:
        amount, fee = next(iter(payments))
        agreed = samples.count((amount, fee)) >= 2
        visible = sber_ocr_matches_amount(lines, amount)
        if visible or ((template or phone) and agreed
                       and sber_ocr_matches_amount(lines, amount, corroborated_fee=fee)):
            return Receipt(amount=amount, number=result.number, note="По полю суммы в чеке Сбера.")
    return result


def copy_to_mac(value):
    try:
        subprocess.run(["/usr/bin/pbcopy"], input=value.encode("ascii"), check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"Не удалось скопировать баланс на Mac: {type(error).__name__}", flush=True)
        return False
    return True


class TelegramError(Exception):
    pass


class Telegram:
    def __init__(self, token):
        self.host = "api.telegram.org"
        self.token = token
        self.connection = None
        self.use_proxy = bool(getproxies().get("https") and not proxy_bypass(self.host))

    def request(self, path, body=None, *, retry_read=False):
        headers = {"Content-Type": "application/json"} if body is not None else {}
        if self.use_proxy:
            req = Request("https://" + self.host + path, data=body, headers=headers)
            try:
                with urlopen(req, timeout=35) as response:
                    return response.status, response.read()
            except HTTPError as error:
                with error:
                    return error.code, error.read()

        # Telegram may close idle keep-alive sockets. Only replay reads on a stale socket.
        attempts = 2 if self.connection is not None and retry_read else 1
        for attempt in range(attempts):
            if self.connection is None:
                self.connection = http.client.HTTPSConnection(self.host, timeout=35)
            try:
                self.connection.request("POST" if body is not None else "GET", path, body, headers)
                with self.connection.getresponse() as response:
                    return response.status, response.read()
            except (OSError, http.client.HTTPException) as error:
                self.connection.close()
                self.connection = None
                if attempt + 1 == attempts:
                    raise URLError(type(error).__name__) from None

    def call(self, method, **args):
        path = "/bot" + self.token + "/" + method
        status, data = self.request(path, json.dumps(args).encode(), retry_read=method.startswith("get"))
        try:
            result = json.loads(data)
        except ValueError:
            raise TelegramError(f"HTTP {status}, некорректный ответ Telegram") from None
        if status != 200 or not result.get("ok"):
            raise TelegramError(result.get("description", f"HTTP {status}"))
        return result["result"]

    def image(self, file_id):
        file = self.call("getFile", file_id=file_id)
        path = "/file/bot" + self.token + "/" + file["file_path"]
        status, data = self.request(path, retry_read=True)
        if status != 200:
            raise TelegramError(f"Загрузка фото: HTTP {status}")
        return data


class Bot:
    def __init__(self, db, api, *, copy_balance=None, started_at=None):
        self.db = db
        self.api = api
        self.copy_balance = copy_balance
        self.create_invite = None
        self.started_at = started_at
        self.verified_connection = None
        self.connection_expiry = 0.0
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE IF NOT EXISTS account(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), owner INTEGER, balance INTEGER,
                revision INTEGER DEFAULT 0, offset INTEGER DEFAULT 0);
            INSERT OR IGNORE INTO account(singleton) VALUES(1);
            CREATE TABLE IF NOT EXISTS batches(
                id INTEGER PRIMARY KEY, source TEXT, state TEXT DEFAULT 'open', revision INTEGER DEFAULT 0,
                due REAL, result INTEGER);
            CREATE TABLE IF NOT EXISTS receipts(
                id INTEGER PRIMARY KEY, batch INTEGER, source TEXT UNIQUE, digest TEXT,
                receipt_no TEXT, amount INTEGER);
        """)

        db.execute("""CREATE TABLE IF NOT EXISTS written_balances(
            chat INTEGER NOT NULL, mid INTEGER NOT NULL, amount INTEGER NOT NULL,
            connection TEXT NOT NULL, PRIMARY KEY(chat, mid))""")
        if "chat" not in {r[1] for r in db.execute("PRAGMA table_info(batches)")}:
            with db:
                db.execute("ALTER TABLE batches ADD COLUMN chat INTEGER")
                db.execute("ALTER TABLE batches ADD COLUMN first_mid INTEGER")
                for row in db.execute("SELECT id FROM batches").fetchall():
                    messages = [r[0].rsplit(":", 2) for r in db.execute(
                        "SELECT source FROM receipts WHERE batch=?", (row["id"],))]
                    if messages:
                        db.execute("UPDATE batches SET chat=?, first_mid=?, revision=revision+1 WHERE id=?",
                                   (int(messages[0][1]), min(int(m[2]) for m in messages), row["id"]))
                db.execute("UPDATE batches SET due=0 WHERE state='open'")
        db.execute("CREATE INDEX IF NOT EXISTS batch_chat_order ON batches(chat,first_mid)")

        if "publish_status" not in {r[1] for r in db.execute("PRAGMA table_info(batches)")}:
            with db:
                db.execute("ALTER TABLE batches ADD COLUMN publish_status TEXT")
                db.execute("UPDATE batches SET due=0 WHERE state='open' AND due IS NULL")

        with db:
            batch_columns = {r[1] for r in db.execute("PRAGMA table_info(batches)")}
            if "card_mid" not in batch_columns:
                db.execute("ALTER TABLE batches ADD COLUMN card_mid INTEGER")
            if "published_mid" not in batch_columns:
                db.execute("ALTER TABLE batches ADD COLUMN published_mid INTEGER")

        columns = {r[1] for r in db.execute("PRAGMA table_info(receipts)")}
        with db:
            if "note" not in columns:
                db.execute("ALTER TABLE receipts ADD COLUMN note TEXT DEFAULT ''")
            if "duplicate_note" not in columns:
                db.execute("ALTER TABLE receipts ADD COLUMN duplicate_note TEXT")
            if "skipped" not in columns:
                db.execute("ALTER TABLE receipts ADD COLUMN skipped INTEGER NOT NULL DEFAULT 0")

        with db:
            account_columns = {r[1] for r in db.execute("PRAGMA table_info(account)")}
            if "pair" not in account_columns:
                db.execute("ALTER TABLE account ADD COLUMN pair TEXT")
            if "correction_receipt" not in account_columns:
                db.execute("ALTER TABLE account ADD COLUMN correction_receipt INTEGER")
            db.execute("UPDATE account SET pair=? WHERE owner IS NULL AND pair IS NULL",
                       (secrets.token_hex(16),))
        self.pair = self.account()["pair"]
        self.menu = Menu(db, self.say)

    def account(self):
        return self.db.execute("SELECT * FROM account").fetchone()

    def say(self, text, buttons=None, *, markup=None, html=False):
        if buttons:
            markup = {"inline_keyboard": buttons}
        opts = {"reply_markup": markup} if markup else {}
        if html:
            opts["parse_mode"] = "HTML"
        return self.api.call("sendMessage", chat_id=self.account()["owner"], text=text, **opts)

    def remember_card(self, bid, query):
        msg = query.get("message") or {}
        if msg.get("chat", {}).get("id") == self.account()["owner"] and msg.get("message_id"):
            self.db.execute("UPDATE batches SET card_mid=? WHERE id=? AND card_mid IS NULL",
                            (msg["message_id"], bid))

    def show_card(self, bid, text, buttons):
        row = self.db.execute("SELECT card_mid FROM batches WHERE id=?", (bid,)).fetchone()
        if row["card_mid"] is not None:
            try:
                self.api.call("editMessageText", chat_id=self.account()["owner"], message_id=row["card_mid"],
                              text=text, parse_mode="HTML", reply_markup={"inline_keyboard": buttons})
                return
            except TelegramError as error:
                message = str(error).lower()
                if "message is not modified" in message:
                    return
                if "message to edit not found" not in message and "message can't be edited" not in message:
                    raise
        sent = self.say(text, buttons, html=True)
        if isinstance(sent, dict) and sent.get("message_id"):
            self.db.execute("UPDATE batches SET card_mid=? WHERE id=?", (sent["message_id"], bid))

    def correction_action(self, action, target, query):
        if action == "editcancel":
            cleared = self.db.execute("UPDATE account SET correction_receipt=NULL WHERE correction_receipt=?",
                                      (target,)).rowcount
            if cleared:
                self.db.execute("""UPDATE batches SET due=0 WHERE state='open'
                                   AND id=(SELECT batch FROM receipts WHERE id=?)""", (target,))
            return "Ввод отменён" if cleared else "Ввод уже завершён"
        selection = "b.id" if action == "editamount" else "r.id"
        items = self.db.execute(f"""SELECT r.id,r.amount,r.batch FROM receipts r JOIN batches b ON b.id=r.batch
            WHERE {selection}=? AND b.state='open' AND NOT r.skipped AND r.duplicate_note IS NULL
            ORDER BY r.id""", (target,)).fetchall()
        if not items:
            return "Этот чек или расчёт уже закрыт"
        bid = items[0]["batch"]
        self.remember_card(bid, query)
        if len(items) > 1:
            self.db.execute("UPDATE account SET correction_receipt=NULL")
            buttons = [[{"text": f"Чек {item['id']} · " + (display(item["amount"]) + " ₽"
                         if item["amount"] is not None else "нужна сумма"),
                         "callback_data": f"editreceipt:{item['id']}"}] for item in items]
            self.show_card(bid, "Выбери чек для корректировки суммы.", buttons)
        else:
            item = items[0]["id"]
            self.menu.move()
            self.db.execute("UPDATE account SET correction_receipt=?", (item,))
            self.show_card(bid, f"Отправь новую сумму перевода по чеку №{item} без комиссии, например 8500.",
                     [[{"text": "Отменить ввод", "callback_data": f"editcancel:{item}"}]])
        return None

    def set_receipt_amount(self, item, value):
        row = self.db.execute("""SELECT b.id FROM batches b JOIN receipts r ON b.id=r.batch
                                 WHERE r.id=? AND b.state='open' AND NOT r.skipped AND r.duplicate_note IS NULL""", (item,)).fetchone()
        if not row:
            self.say("Этот чек уже закрыт или номер указан неверно.")
            return
        self.db.execute("UPDATE receipts SET amount=?, note='Введено вручную.' WHERE id=?", (value, item))
        self.db.execute("UPDATE batches SET revision=revision+1, due=0 WHERE id=?", (row["id"],))

    def manual_amount(self, msg, text):
        try:
            value = money(re.sub(r"\s*₽$", "", text))
        except ValueError:
            return False
        selected = self.account()["correction_receipt"]
        if selected is not None:
            if value <= 0:
                self.say("Введи сумму перевода больше нуля.")
            else:
                self.db.execute("UPDATE account SET correction_receipt=NULL")
                self.set_receipt_amount(selected, value)
            return True
        reply = msg.get("reply_to_message") or {}
        card = None
        if reply.get("from", {}).get("is_bot") and reply.get("chat", {}).get("id") == msg["chat"]["id"]:
            card = re.match(r"^(?:Проверка перевода|🧾 (?:Обнаружен новый чек|Обнаружены новые чеки))"
                            r" · №([0-9]{1,18})\n", reply.get("text", ""))
        batch = int(card[1]) if card else None
        pending = self.db.execute("""SELECT r.id FROM receipts r JOIN batches b ON b.id=r.batch
            WHERE b.state='open' AND r.amount IS NULL AND NOT r.skipped AND r.duplicate_note IS NULL AND b.id=coalesce(?, (
                SELECT max(open.id) FROM batches open JOIN receipts waiting ON waiting.batch=open.id
                WHERE open.state='open' AND waiting.amount IS NULL AND NOT waiting.skipped AND waiting.duplicate_note IS NULL
            ))
            ORDER BY r.id LIMIT 2""", (batch,)).fetchall()
        if not pending and not card:
            return False
        if not pending:
            self.say("В этом расчёте больше нет чеков без суммы.")
        elif value <= 0:
            self.say("Введи сумму перевода больше нуля.")
        elif len(pending) > 1:
            self.say("В этом расчёте несколько чеков без суммы. Укажи номер нужного чека, "
                     f"например /fix {pending[0]['id']} 5000.")
        else:
            self.set_receipt_amount(pending[0]["id"], value)
        return True

    def private(self, msg):
        uid = msg.get("from", {}).get("id")
        if msg["chat"]["type"] != "private" or uid != msg["chat"]["id"]:
            return
        text = msg.get("text", "").strip()
        account = self.account()
        if account["owner"] is None and secrets.compare_digest(text.encode(), ("/start " + self.pair).encode()):
            self.db.execute("UPDATE account SET owner=?, pair=NULL", (uid,))
        elif account["owner"] != uid:
            return
        parts = text.split(maxsplit=1)
        if not parts:
            return
        if text == "/invite":
            if self.create_invite is None:
                self.say("Приглашения доступны только основному владельцу.")
            else:
                username = self.api.call("getMe")["username"]
                link = f"https://t.me/{username}?start={self.create_invite()}"
                self.say("Открой ссылку со второго аккаунта и нажми «Старт». "
                         "Ссылка одноразовая, действует 24 часа.\n\n" + link)
            return
        if parts[0] != "/fix" and self.menu.handle(text):
            self.db.execute("UPDATE controls SET announced=1")
            self.db.execute("UPDATE account SET correction_receipt=NULL")
            return
        if parts[0] == "/fix":
            args = text.split(maxsplit=2)
            try:
                item = int(args[1])
                value = money(args[2])
                if value <= 0 or not 0 < item < 2**63:
                    raise ValueError
            except (ValueError, IndexError):
                self.say("Формат: /fix номер_чека сумма")
                return
            self.db.execute("UPDATE account SET correction_receipt=NULL WHERE correction_receipt=?", (item,))
            self.set_receipt_amount(item, value)
        elif not self.manual_amount(msg, text):
            self.menu.home(HELP)

    def refresh_after(self, chat, mid):
        # Only quotes before the next written balance share this starting point.
        self.db.execute("""UPDATE batches SET due=0 WHERE state='open' AND chat=? AND first_mid>?
            AND NOT EXISTS (SELECT 1 FROM written_balances w WHERE w.chat=batches.chat
                            AND w.mid>? AND w.mid<batches.first_mid)""", (chat, mid, mid))

    def remember(self, chat, mid, value, connection):
        previous = self.db.execute("SELECT amount FROM written_balances WHERE chat=? AND mid=?",
                                   (chat, mid)).fetchone()
        if value is None:
            if not previous:
                return
            self.db.execute("DELETE FROM written_balances WHERE chat=? AND mid=?", (chat, mid))
        elif previous and previous["amount"] == value:
            return
        else:
            self.db.execute("INSERT OR REPLACE INTO written_balances VALUES(?,?,?,?)",
                            (chat, mid, value, connection))
        self.refresh_after(chat, mid)

    def connected(self, connection, owner):
        now = time.monotonic()
        if self.verified_connection == (connection, owner) and now < self.connection_expiry:
            return True
        info = self.api.call("getBusinessConnection", business_connection_id=connection)
        if info["is_enabled"] and info["user"]["id"] == owner:
            self.verified_connection = (connection, owner)
            self.connection_expiry = now + 60
            return True
        self.verified_connection = None
        return False

    def ingest(self, msg, edited=False, received_at=None):
        if received_at is None:
            received_at = time.time()
        owner = self.account()["owner"]
        if not owner or msg.get("from", {}).get("id") != owner or msg.get("sender_business_bot"):
            return
        photo = msg.get("photo", [])
        doc = msg.get("document", {})
        media = photo[-1] if photo else doc if doc.get("mime_type", "").startswith("image/") else None
        if media and msg.get("caption", "").strip() == ".":
            return
        # Telegram delivers photos queued during downtime after polling resumes.
        if media and self.started_at is not None and msg["date"] < self.started_at:
            return
        chat = msg["chat"]["id"]
        mid = msg["message_id"]
        value = written_balance(msg)
        reply = msg.get("reply_to_message", {})
        has_reference = (reply.get("chat", {}).get("id") == chat and reply.get("from", {}).get("id") == owner
                         and not reply.get("sender_business_bot") and reply.get("message_id", mid) < mid
                         and (media or msg.get("text", "").strip().lower() == "баланс"))
        if msg["chat"]["type"] != "private" or (not media and value is None and not edited and not has_reference):
            return
        connection = msg["business_connection_id"]
        source = f"{connection}:{msg['chat']['id']}:{msg['message_id']}"
        if not self.connected(connection, owner):
            return
        profile = msg["chat"]
        title = " ".join(profile[k] for k in ("first_name", "last_name") if profile.get(k)) or profile.get("username")
        if title:
            self.db.execute("INSERT OR REPLACE INTO chat_names VALUES(?,?)", (chat, title))
        if has_reference:
            prior = written_balance(reply)
            if prior is not None:
                self.remember(chat, reply["message_id"], prior, connection)
        if edited or value is not None:
            self.remember(chat, mid, value, connection)
        if not self.menu.state()["active"] or not media or edited or self.db.execute("SELECT 1 FROM receipts WHERE source=?", (source,)).fetchone():
            return
        if media.get("file_size", 0) > 20 * 1024**2:
            self.say("Фото слишком большое для загрузки. Отправь чек как обычное фото.")
            return
        data = self.api.image(media["file_id"])
        digest = hashlib.sha256(data).hexdigest()
        receipt = read_receipt(data)
        if receipt.blocked:
            self.say(receipt.note + " Для учёта пришли чек завершённого перевода.")
            return
        duplicate = self.db.execute("""SELECT r.id, r.receipt_no FROM receipts r JOIN batches b ON b.id=r.batch
            WHERE b.state!='cancelled' AND NOT r.skipped AND r.duplicate_note IS NULL
            AND (r.receipt_no=? OR r.digest=?) ORDER BY coalesce(r.receipt_no=?,0) DESC, r.id LIMIT 1""",
            (receipt.number, digest, receipt.number)).fetchone()
        duplicate_note = None
        if duplicate:
            reason = "Совпадает номер операции или квитанции" if receipt.number == duplicate["receipt_no"] and receipt.number else "Совпадает файл"
            duplicate_note = f"{reason} с чеком №{duplicate['id']}."
        group = f"{connection}:{msg['chat']['id']}:album:{msg['media_group_id']}" if "media_group_id" in msg else source
        batch = self.db.execute("SELECT id FROM batches WHERE source=? AND state='open'", (group,)).fetchone()
        if batch:
            bid = batch["id"]
        else:
            bid = self.db.execute("INSERT INTO batches(source,chat,first_mid) VALUES(?,?,?)",
                                  (group, chat, mid)).lastrowid
        self.db.execute("INSERT INTO receipts(batch,source,digest,receipt_no,amount,note,duplicate_note) VALUES(?,?,?,?,?,?,?)",
                        (bid, source, digest, receipt.number, receipt.amount, receipt.note, duplicate_note))
        self.db.execute("UPDATE batches SET due=?, first_mid=min(first_mid,?), revision=revision+1 WHERE id=?",
                        (received_at + 2 if "media_group_id" in msg else 0, mid, bid))

    def basis(self, batch):
        chat, mid = batch["chat"], batch["first_mid"]
        row = self.menu.anchor(chat, mid)
        if not row:
            return None, 0, 0, None
        bounds = (chat, row["mid"], mid)
        earlier = self.db.execute("""SELECT id FROM batches WHERE chat=? AND first_mid>? AND first_mid<?
                                  AND state='open' ORDER BY first_mid LIMIT 1""", bounds).fetchone()
        used = self.db.execute("""SELECT coalesce(sum(r.amount),0) FROM receipts r JOIN batches b ON b.id=r.batch
                                  WHERE b.chat=? AND b.first_mid>? AND b.first_mid<? AND b.state='done'""", bounds).fetchone()[0]
        return row["amount"], self.menu.credits(chat, row["mid"], mid), used, earlier["id"] if earlier else None

    def quote(self, bid):
        batch = self.db.execute("SELECT * FROM batches WHERE id=?", (bid,)).fetchone()
        items = self.db.execute("SELECT id,amount,note,duplicate_note FROM receipts WHERE batch=? AND NOT skipped ORDER BY id", (bid,)).fetchall()
        written, credited, used, earlier = self.basis(batch)
        balance = None if written is None else written + credited - used
        token = f"{bid}:{batch['revision']}:{balance}"
        buttons = []
        heading = "Обнаружен новый чек" if len(items) == 1 else "Обнаружены новые чеки"
        lines = [f"<b>🧾 {heading} · №{bid}</b>", self.menu.title(batch["chat"]), ""]
        for item in items:
            if item["duplicate_note"]:
                item_id = item["id"]
                lines.append(f"<b>Возможный повтор · чек {item_id}</b>")
                lines.append(item["duplicate_note"])
                buttons.append([{"text": f"Учесть всё равно №{item_id}", "callback_data": f"keepdup:{item_id}"},
                                {"text": f"Пропустить №{item_id}", "callback_data": f"skipdup:{item_id}"}])
            if item["amount"] is None:
                lines.append(f"Чек {item['id']} · <b>нужна сумма</b>")
                if item["note"]:
                    lines.append(escape(item["note"]))
            else:
                value = f"<b>{display(item['amount'])} ₽</b>"
                lines.append(value if len(items) == 1 and not item["duplicate_note"] else f"Чек {item['id']} · {value}")
        lines.append("")
        if written is None:
            lines.append("Перед чеком не вижу твоего баланса. В этом же чате ответь словом «баланс» "
                         "на своё прежнее сообщение с остатком.")
        elif earlier:
            lines.append(f"Сначала подтверди или отмени предыдущий расчёт №{earlier} из этого чата.")
        elif all(r["amount"] is not None and not r["duplicate_note"] for r in items):
            total = sum(r["amount"] for r in items)
            if len(items) > 1:
                lines.extend([f"Всего по чекам · <b>{display(total)} ₽</b>", ""])
            lines.extend(["<b>💰 Остаток</b>",
                          f"<code>{display(balance)} − {display(total)} = {display(balance-total)}</code> ₽"])
            buttons.append([{"text": "Подтвердить и отправить в чат", "style": "primary",
                             "callback_data": "send:" + token}])
            buttons.append([{"text": "✓ Подтвердить", "style": "success", "callback_data": "ok:" + token}])
        missing = [item["id"] for item in items if item["amount"] is None and not item["duplicate_note"]]
        if missing:
            lines.append("")
            if len(missing) == 1:
                lines.append("Отправь сюда сумму перевода без комиссии, например <code>5000</code>.")
        if any(not item["duplicate_note"] for item in items):
            buttons.append([{"text": "✏️ Корректировать сумму", "callback_data": f"editamount:{bid}"}])
        if any(button["callback_data"].startswith("ok:") for row in buttons for button in row):
            lines.extend(["", "<b>Выбери действие</b>"])
        buttons.append([{"text": "Отменить", "callback_data": "no:" + token}])
        self.show_card(bid, "\n".join(lines), buttons)
        self.db.execute("UPDATE batches SET due=NULL WHERE id=?", (bid,))

    def newer_balance_exists(self, batch):
        cutoff = (batch["chat"], batch["first_mid"])
        return self.db.execute("""
            SELECT 1 FROM written_balances WHERE chat=? AND mid>?
            UNION ALL SELECT 1 FROM batches WHERE chat=? AND first_mid>? AND state='done'
            UNION ALL SELECT 1 FROM balance_resets WHERE chat=? AND mid>=?
            LIMIT 1""", cutoff * 3).fetchone() is not None

    def resolve_duplicate(self, item, keep, query):
        row = self.db.execute("""SELECT b.id,b.chat,b.first_mid FROM receipts r JOIN batches b ON b.id=r.batch
                                 WHERE b.state='open' AND r.id=? AND r.duplicate_note IS NOT NULL""",
                              (item,)).fetchone()
        if not row:
            return "Чек уже обработан"
        self.remember_card(row["id"], query)
        if keep:
            self.db.execute("UPDATE receipts SET duplicate_note=NULL WHERE id=?", (item,))
        else:
            self.db.execute("UPDATE receipts SET duplicate_note=NULL,skipped=1,amount=0 WHERE id=?", (item,))
        if self.db.execute("SELECT 1 FROM receipts WHERE batch=? AND NOT skipped", (row["id"],)).fetchone():
            self.db.execute("UPDATE batches SET due=0,revision=revision+1 WHERE id=?", (row["id"],))
        else:
            self.db.execute("UPDATE batches SET state='cancelled',due=0 WHERE id=?", (row["id"],))
            self.refresh_after(row["chat"], row["first_mid"])
        return "Чек добавлен в расчёт" if keep else "Чек пропущен"

    def undo_confirmation(self, batch, revision, shown):
        if not batch or batch["state"] != "done" or batch["revision"] != revision or shown != str(batch["result"]):
            return "Этот расчёт уже изменился"
        if self.newer_balance_exists(batch):
            return "Откат недоступен. В чате уже есть более свежий баланс."
        status = batch["publish_status"]
        if status == "uncertain" or (status == "sent" and batch["published_mid"] is None):
            return "Telegram не подтвердил, какое сообщение с балансом удалить."
        if batch["published_mid"] is not None:
            try:
                self.api.call("deleteBusinessMessages",
                              business_connection_id=batch["source"].split(":", 1)[0],
                              message_ids=[batch["published_mid"]])
            except TelegramError as error:
                if "message to delete not found" not in str(error).lower():
                    return "Не удалось удалить остаток. Проверь право «Удалять отправленные сообщения»."
            except (URLError, TimeoutError):
                return "Проверь соединение и нажми «Отменить учёт» ещё раз."
        self.db.execute("""UPDATE batches SET state='open',result=NULL,publish_status=NULL,
                           published_mid=NULL,due=0,revision=revision+1 WHERE id=?""", (batch["id"],))
        self.refresh_after(batch["chat"], batch["first_mid"])
        return "Учёт отменён. Чек снова на проверке."

    def callback(self, query):
        a = self.account()
        if query["from"]["id"] != a["owner"]:
            return
        # Old Telegram cards can have the same batch IDs after a clean deploy.
        message = query.get("message", {})
        if message.get("message_id") and (message.get("chat", {}).get("id") != a["owner"]
                or not self.db.execute("SELECT 1 FROM batches WHERE card_mid=?",
                                       (message["message_id"],)).fetchone()):
            return "Это старый расчёт. Открой актуальную карточку.", None, None
        correction = re.fullmatch(r"(editamount|editreceipt|editcancel):([0-9]{1,18})", query.get("data", ""))
        if correction:
            answer = self.correction_action(correction[1], int(correction[2]), query)
            return answer, None, None
        duplicate = re.fullmatch(r"(keepdup|skipdup):([0-9]{1,18})", query.get("data", ""))
        if duplicate:
            return self.resolve_duplicate(int(duplicate[2]), duplicate[1] == "keepdup", query), None, None
        m = re.fullmatch(r"(ok|send|retry|undo|no):(\d+):(\d+):(-?\d+|None)", query.get("data", ""))
        if not m:
            return
        action, bid, rev, shown = m.groups()
        result = None
        publish = None
        confirming = action != "no"
        batch = self.db.execute("SELECT * FROM batches WHERE id=?", (bid,)).fetchone()
        if batch:
            self.remember_card(bid, query)
        if action == "undo":
            return self.undo_confirmation(batch, int(rev), shown), None, None
        if action == "retry":
            if not batch or batch["state"] != "done" or batch["publish_status"] not in {"failed", "no_permission"}:
                return "Повторная отправка недоступна", None, None
            if batch["revision"] != int(rev) or shown != str(batch["result"]) or self.newer_balance_exists(batch):
                return "В чате уже есть более свежий расчёт", None, None
            self.db.execute("UPDATE batches SET due=0,publish_status='uncertain' WHERE id=?", (bid,))
            return "Перевод учтён", batch["result"], batch
        written, credited, used, earlier = self.basis(batch) if batch else (None, 0, 0, None)
        balance = None if written is None else written + credited - used
        if not batch or batch["state"] != "open":
            answer = "Уже обработано"
        elif confirming and not self.menu.state()["active"]:
            answer = "Приём чеков на паузе. Нажми «Старт»."
        elif batch["revision"] != int(rev) or (confirming and (shown != str(balance) or earlier)):
            self.quote(bid)
            answer = "Расчёт обновлён"
        elif action == "send" and self.newer_balance_exists(batch):
            answer = "В чате уже есть более свежий баланс. Этот расчёт можно подтвердить отдельно."
        elif action == "no":
            self.db.execute("UPDATE batches SET state='cancelled',due=0 WHERE id=?", (bid,))
            answer = "Отменено"
        else:
            amounts = [r[0] for r in self.db.execute("SELECT CASE WHEN duplicate_note IS NULL THEN amount END FROM receipts WHERE batch=? AND NOT skipped", (bid,))]
            if balance is None or None in amounts:
                self.quote(bid)
                answer = "Проверь сумму"
            else:
                result = balance - sum(amounts)
                # Deliver the copy button only after committing the balance.
                if action == "send":
                    publish = batch
                # Commit before sending. If the process stops mid-send, keep delivery unverified.
                self.db.execute("UPDATE batches SET state='done',result=?,due=0,publish_status=? WHERE id=?",
                                (result, "uncertain" if publish else None, bid))
                answer = "Подтверждено"
        if answer in {"Подтверждено", "Отменено"}:
            self.refresh_after(batch["chat"], batch["first_mid"])
        return answer, result, publish

    def acknowledge(self, query, outcome):
        answer, result, publish = outcome
        if result is not None and self.copy_balance and self.copy_balance(display(result)):
            answer = "Подтверждено · остаток скопирован на Mac"
        if publish is not None:
            published_mid = None
            connection = publish["source"].split(":", 1)[0]
            try:
                access = self.api.call("getBusinessConnection", business_connection_id=connection)
            except (TelegramError, URLError, TimeoutError):
                status, answer = "failed", "Не удалось проверить доступ к исходному чату"
            else:
                if (not access.get("is_enabled") or access["user"]["id"] != self.account()["owner"]
                        or not access.get("rights", {}).get("can_reply")):
                    status, answer = "no_permission", "Включи «Ответы на сообщения» для Check Scan"
                else:
                    try:
                        sent = self.api.call("sendMessage", chat_id=publish["chat"],
                                      business_connection_id=connection, text=display(result))
                    except TelegramError:
                        status, answer = "failed", "Telegram отклонил отправку. Проверь доступ к чату."
                    except (URLError, TimeoutError):
                        status, answer = "uncertain", "Проверь, появился ли остаток в чате"
                    else:
                        status, answer = "sent", "Остаток отправлен в чат"
                        if isinstance(sent, dict):
                            published_mid = sent.get("message_id") or None
            with self.db:
                self.db.execute("UPDATE batches SET publish_status=?,published_mid=? WHERE id=?",
                                (status, published_mid, publish["id"]))
        try:
            self.api.call("answerCallbackQuery", callback_query_id=query["id"], **({"text": answer} if answer else {}))
        except (TelegramError, URLError, TimeoutError):
            pass  # The balance was already committed.

    def next_due(self):
        return self.db.execute("""SELECT min(due) FROM batches,controls WHERE due IS NOT NULL
                                  AND (state!='open' OR active)""").fetchone()[0]

    def deliver(self, cutoff=None):
        if cutoff is None:
            cutoff = time.time()
        controls = self.menu.state()
        if self.account()["owner"] and not controls["announced"]:
            with self.db:
                self.menu.home()
                self.db.execute("UPDATE controls SET announced=1")
        for row in self.db.execute("SELECT * FROM batches WHERE due<=? AND (state!='open' OR ?) ORDER BY id",
                                   (cutoff, controls["active"])).fetchall():
            with self.db:
                if row["state"] == "done":
                    value = display(row["result"])
                    total = self.db.execute("SELECT sum(amount) FROM receipts WHERE batch=? AND NOT skipped",
                                            (row["id"],)).fetchone()[0]
                    delivery = {
                        "sent": "\n\nОтправлено в чат.",
                        "failed": "\n\nTelegram не отправил остаток. Проверь доступ к чату и входящие за последние 24 часа.",
                        "no_permission": "\n\nВключи «Ответы на сообщения» для Check Scan в настройках Telegram.",
                        "uncertain": "\n\nДоставка не подтверждена. Проверь переписку перед ручной отправкой.",
                    }.get(row["publish_status"], "")
                    buttons = [[{"text": "Скопировать баланс", "style": "primary",
                                 "copy_text": {"text": value}}]]
                    if row["publish_status"] in {"failed", "no_permission"} and not self.newer_balance_exists(row):
                        buttons.append([{"text": "Повторить отправку",
                                         "callback_data": f"retry:{row['id']}:{row['revision']}:{row['result']}"}])
                    if (row["publish_status"] not in {"uncertain", "sent"} or row["published_mid"]) and not self.newer_balance_exists(row):
                        buttons.append([{"text": "Отменить учёт",
                                         "callback_data": f"undo:{row['id']}:{row['revision']}:{row['result']}"}])
                    self.show_card(row["id"], f"<b>✓ Перевод учтён</b> · {self.menu.title(row['chat'])}\n\n"
                             f"Сумма перевода · <b>{display(total)} ₽</b>\n\n"
                             f"Новый остаток\n<code>{value}</code> ₽{delivery}", buttons)
                    self.db.execute("UPDATE batches SET due=NULL WHERE id=?", (row["id"],))
                elif row["state"] == "cancelled":
                    self.show_card(row["id"], f"<b>Расчёт №{row['id']} отменён</b>", [])
                    self.db.execute("UPDATE batches SET due=NULL WHERE id=?", (row["id"],))
                else:
                    self.quote(row["id"])

    def update(self, event, received_at=None):
        outcome = None
        with self.db:
            if event["update_id"] < self.account()["offset"]:
                return
            if "business_connection" in event:
                self.verified_connection = None
            elif "business_message" in event:
                self.ingest(event["business_message"], received_at=received_at)
            elif "edited_business_message" in event:
                self.ingest(event["edited_business_message"], edited=True)
            elif "deleted_business_messages" in event:
                deleted = event["deleted_business_messages"]
                for mid in deleted["message_ids"]:
                    chat = deleted["chat"]["id"]
                    if self.db.execute("SELECT 1 FROM written_balances WHERE chat=? AND mid=? AND connection=?",
                                       (chat, mid, deleted["business_connection_id"])).fetchone():
                        self.remember(chat, mid, None, deleted["business_connection_id"])
            elif "callback_query" in event:
                outcome = self.callback(event["callback_query"])
            elif "message" in event:
                self.private(event["message"])
            self.db.execute("UPDATE account SET offset=?", (event["update_id"] + 1,))
        if outcome is not None:
            self.acknowledge(event["callback_query"], outcome)


class Accounts:
    """One Telegram update stream, a private ledger and keyboard for each owner."""
    def __init__(self, primary, root):
        self.primary = primary
        primary.create_invite = self.invite
        self.root = root
        self.extra = {}
        primary.db.executescript("""
            CREATE TABLE IF NOT EXISTS additional_accounts(owner INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS account_invites(digest TEXT PRIMARY KEY, expires INTEGER NOT NULL);
        """)
        for row in primary.db.execute("SELECT owner FROM additional_accounts"):
            self.open_account(row["owner"])

    def open_account(self, uid):
        path = self.root / f"account-{uid}.sqlite3"
        db = sqlite3.connect(path)
        bot = Bot(db, self.primary.api, copy_balance=self.primary.copy_balance,
                  started_at=self.primary.started_at)
        with db:
            db.execute("UPDATE account SET owner=?, pair=NULL WHERE owner IS NULL", (uid,))
        if bot.account()["owner"] != uid:
            db.close()
            raise RuntimeError("Владелец базы не совпадает с зарегистрированным аккаунтом.")
        self.extra[uid] = bot
        return bot

    def invite(self):
        token = "join_" + secrets.token_urlsafe(24)
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self.primary.db as db:
            db.execute("DELETE FROM account_invites WHERE expires<=?", (time.time(),))
            db.execute("INSERT INTO account_invites VALUES(?,?)", (digest, int(time.time()) + 86400))
        return token

    def bots(self):
        return [*self.extra.values(), self.primary]

    def next_due(self):
        deadlines = (b.next_due() for b in self.bots())
        return min((d for d in deadlines if d is not None), default=None)

    def deliver(self, cutoff):
        for bot in self.bots():
            bot.deliver(cutoff=cutoff)

    def destination(self, event):
        private = event.get("message", {})
        msg = (private or event.get("business_message") or event.get("edited_business_message")
               or event.get("callback_query") or {})
        uid = msg.get("from", {}).get("id") or event.get("business_connection", {}).get("user", {}).get("id")
        first = self.primary.account()["owner"]
        if first is None or uid == first:
            return self.primary
        if uid in self.extra:
            return self.extra[uid]
        if (private.get("chat", {}).get("type") != "private" or private["chat"]["id"] != uid
                or not isinstance(uid, int) or uid <= 0):
            return None
        match = re.fullmatch(r"/start (join_[A-Za-z0-9_-]{32})", private.get("text", "").strip())
        if not match:
            return None
        digest = hashlib.sha256(match[1].encode()).hexdigest()
        with self.primary.db as db:
            claimed = db.execute("DELETE FROM account_invites WHERE digest=? AND expires>?", (digest,time.time()))
            if claimed.rowcount != 1:
                return None
            db.execute("INSERT INTO additional_accounts(owner) VALUES(?)", (uid,))
        return self.open_account(uid)

    def update(self, event, received_at):
        if event["update_id"] < self.primary.account()["offset"]:
            return
        if "deleted_business_messages" in event:
            # This update has no sender. Each ledger checks the exact business connection and message IDs.
            targets = self.bots()
        else:
            target = self.destination(event)
            targets = [target] if target else []
        for bot in targets:
            bot.update(event, received_at=received_at)
        # A secondary ledger commits its own offset first, so a replay after a crash is harmless.
        if self.primary not in targets:
            with self.primary.db as db:
                db.execute("UPDATE account SET offset=?", (event["update_id"] + 1,))


def main():
    os.umask(0o077)
    token_file = os.environ.get("BOT_TOKEN_FILE")
    token = (Path(token_file).read_text() if token_file else os.environ.get("BOT_TOKEN", "")).strip()
    if SERVER:
        from migration import prepare_data
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise SystemExit("Задай токен Telegram в поле Bot Token (BOT_TOKEN).")
        try:
            subprocess.run([sys.executable, ROOT / "server_ocr.py", "--check"], check=True, timeout=30)
        except subprocess.CalledProcessError:
            raise SystemExit("Проверка OCR не пройдена. Подробности выше.") from None
        api = Telegram(token)
        me = api.call("getMe")
        root = prepare_data(RUNTIME, str(me["id"]))
    else:
        root = RUNTIME
        root.mkdir(exist_ok=True)
        helper = root / "receipt-ocr"
        source = ROOT / "receipt_ocr.swift"
        if not helper.exists() or helper.stat().st_mtime < source.stat().st_mtime:
            subprocess.run(["swiftc", source, "-o", helper], check=True)
        api = Telegram(token or getpass.getpass("Токен от BotFather (скрытый ввод): ").strip())
        me = api.call("getMe")
    bot = Bot(sqlite3.connect(root / "ledger.sqlite3"), api,
              copy_balance=copy_to_mac if not SERVER and sys.platform == "darwin" else None,
              started_at=int(time.time()))
    accounts = Accounts(bot, root)
    if not bot.account()["owner"]:
        if SERVER:
            print("Привязка владельца. Открой ссылку со своего аккаунта и нажми «Старт». "
                  "Никому не передавай ссылку.", flush=True)
            print(f"https://t.me/{me['username']}?start={bot.pair}", flush=True)
        else:
            print(f"Отправь в личку @{me['username']} команду /start {bot.pair}", flush=True)
    print("Бот запущен.", flush=True)
    polling_started = False
    while True:
        try:
            due = accounts.next_due()
            remaining = 20 if due is None else max(0, due - time.time())
            timeout = min(20, int(remaining)) if polling_started else 0
            events = api.call("getUpdates", offset=bot.account()["offset"], timeout=timeout,
                              allowed_updates=["message", "business_connection", "business_message", "edited_business_message", "deleted_business_messages", "callback_query"])
            received_at = time.time()
            if not polling_started:
                print("Соединение с Telegram установлено. Приём обновлений активен.", flush=True)
                polling_started = True
            for event in events:
                accounts.update(event, received_at=received_at)
            # If OCR outlasted the collection window, check for queued album parts
            # before publishing. Immediate single-photo quotes have a zero deadline.
            accounts.deliver(cutoff=received_at)
            if not events and timeout == 0 and due is not None:
                time.sleep(min(0.20, max(0, due - time.time())))
        except (URLError, TimeoutError, TelegramError) as error:
            print("Ошибка Telegram:", error if isinstance(error, TelegramError) else type(error).__name__, flush=True)
            time.sleep(3)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except TelegramError as error:
        raise SystemExit(str(error))
