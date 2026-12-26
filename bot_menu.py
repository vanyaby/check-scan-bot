"""Private Telegram keyboard and per-chat balance operations."""
from html import escape

from receipt_fields import display, money

STOP = "⏸ Стоп"
START = "▶ Старт"
CALIBRATE = "◎ Калибровка"
TOP_UP = "＋ Пополнение"
MILLION = "+1 000 000 ₽"
CUSTOM = "Другая сумма"
CANCEL = "Отмена"
RESET = "Сбросить баланс"
CONFIRM_RESET = "Подтвердить сброс до 0 ₽"


def button(text, style=None):
    result = {"text": text}
    if style:
        result["style"] = style
    return result


class Menu:
    def __init__(self, db, say):
        self.db = db
        self.say = say
        db.executescript("""
            CREATE TABLE IF NOT EXISTS controls(
                id INTEGER PRIMARY KEY CHECK(id=1), active INTEGER NOT NULL DEFAULT 1,
                step TEXT NOT NULL DEFAULT 'home', chat INTEGER, announced INTEGER NOT NULL DEFAULT 0);
            INSERT OR IGNORE INTO controls(id) VALUES(1);
            CREATE TABLE IF NOT EXISTS chat_names(chat INTEGER PRIMARY KEY, title TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS deposits(
                id INTEGER PRIMARY KEY, chat INTEGER NOT NULL, after_mid INTEGER NOT NULL,
                amount INTEGER NOT NULL CHECK(amount>0));
            CREATE INDEX IF NOT EXISTS deposit_chat_anchor ON deposits(chat,after_mid);
            CREATE TABLE IF NOT EXISTS balance_resets(
                chat INTEGER PRIMARY KEY, mid INTEGER NOT NULL, deposit_id INTEGER NOT NULL);
        """)

    def state(self):
        return self.db.execute("SELECT * FROM controls WHERE id=1").fetchone()

    def move(self, step="home", chat=None):
        self.db.execute("UPDATE controls SET step=?,chat=? WHERE id=1", (step, chat))

    def chats(self):
        return self.db.execute("""SELECT seen.chat,n.title FROM (
            SELECT chat FROM written_balances UNION SELECT chat FROM batches WHERE chat IS NOT NULL
            ) seen LEFT JOIN chat_names n ON seen.chat=n.chat ORDER BY n.title,seen.chat""").fetchall()

    def title(self, chat):
        row = self.db.execute("SELECT title FROM chat_names WHERE chat=?", (chat,)).fetchone()
        return escape(row["title"]) if row else f"Чат {chat}"

    def choice(self, row):
        return f"{(row['title'] or 'Чат')[:60]} · {row['chat']}"

    def keyboard(self):
        state = self.state()
        step = state["step"]
        if step == "deposit":
            rows = [[button(MILLION, "success"), button(CUSTOM)], [button(CANCEL)]]
        elif step == "amount":
            rows = [[button(CANCEL)]]
        elif step == "reset":
            rows = [[button(CONFIRM_RESET, "danger")], [button(CANCEL)]]
        elif step in {"pick_calibration", "pick_deposit", "pick_reset"}:
            rows = [[button(self.choice(row))] for row in self.chats()] + [[button(CANCEL)]]
        else:
            toggle = button(STOP, "danger") if state["active"] else button(START, "success")
            rows = [[toggle], [button(CALIBRATE), button(TOP_UP, "primary")], [button(RESET)]]
        placeholder = "Введи сумму в рублях" if step == "amount" else "Выбери действие"
        return {"keyboard": rows, "resize_keyboard": True, "is_persistent": True,
                "input_field_placeholder": placeholder}

    def show(self, text):
        self.say(text, markup=self.keyboard(), html=True)

    def home(self, text=None):
        self.move()
        active = self.state()["active"]
        self.show(text or ("<b>Check Scan</b>\n" + ("🟢 Приём чеков включён" if active else "⏸ Приём чеков на паузе")))

    def anchor(self, chat, before=2**63-1):
        return self.db.execute("""SELECT mid,amount FROM (
            SELECT mid,amount,0 AS priority FROM written_balances WHERE chat=? AND mid<?
            UNION ALL
            SELECT mid,0,1 FROM balance_resets WHERE chat=? AND mid<?
            ) ORDER BY mid DESC,priority DESC LIMIT 1""", (chat, before, chat, before)).fetchone()

    def credits(self, chat, anchor, before):
        return self.db.execute("""SELECT coalesce(sum(amount),0) FROM deposits
            WHERE chat=? AND after_mid>=? AND after_mid<?
            AND id>coalesce((SELECT deposit_id FROM balance_resets WHERE chat=? AND mid=?),0)""",
                               (chat, anchor, before, chat, anchor)).fetchone()[0]

    def snapshot(self, chat):
        row = self.anchor(chat)
        if not row:
            return None
        used = self.db.execute("""SELECT coalesce(sum(r.amount),0) FROM batches b JOIN receipts r
            ON r.batch=b.id WHERE b.chat=? AND b.first_mid>? AND b.state='done'""", (chat, row["mid"])).fetchone()[0]
        funds = self.credits(chat, row["mid"], 2**63-1)
        return row["mid"], row["amount"], row["amount"] + funds - used

    def reset_balance(self, chat):
        mid = self.db.execute("""SELECT coalesce(max(mid),0) FROM (
            SELECT mid FROM written_balances WHERE chat=?
            UNION ALL SELECT first_mid FROM batches WHERE chat=?
            UNION ALL SELECT mid FROM balance_resets WHERE chat=?
        )""", (chat, chat, chat)).fetchone()[0]
        self.db.execute("""INSERT OR REPLACE INTO balance_resets
                           SELECT ?,?,coalesce(max(id),0) FROM deposits""", (chat, mid))
        self.db.execute("""UPDATE batches SET state='cancelled',due=0,revision=revision+1
                           WHERE chat=? AND state='open'""", (chat,))
        self.home(f"Баланс обнулён до <b>0 ₽</b> · {self.title(chat)}")

    def begin(self, operation, chat):
        if operation == "reset":
            self.move("reset", chat)
            self.show(f"<b>Сбросить баланс до 0 ₽?</b> · {self.title(chat)}\n\n"
                      "Открытые расчёты в этом чате будут отменены. История учтённых чеков сохранится.")
            return
        snap = self.snapshot(chat)
        if snap is None:
            self.home("Пока не вижу баланса. Напиши остаток отдельным сообщением собеседнику.")
            return
        _, written, current = snap
        title = self.title(chat)
        if operation == "calibration":
            text = f"<b>◎ Калибровка</b> · {title}\n\nБаланс до начала работы бота\n<code>{display(written)}</code> ₽"
            if written != current:
                text += f"\n\nС учётом подтверждённых операций\n<b>{display(current)} ₽</b>"
            self.home(text)
        else:
            self.move("deposit", chat)
            self.show(f"<b>Пополнение</b> · {title}\n\nТекущий остаток  <b>{display(current)} ₽</b>")

    def handle(self, text):
        state = self.state()
        step = state["step"]
        if text.split(maxsplit=1)[0] in {"/menu", "/start"} or text == CANCEL:
            self.home()
        elif text in {STOP, START}:
            active = int(text == START)
            if active != state["active"]:
                self.db.execute("UPDATE controls SET active=?", (active,))
                self.db.execute("UPDATE batches SET due=?,revision=revision+1 WHERE state='open'", (0 if active else None,))
            self.home()
        elif text == CONFIRM_RESET and step == "reset":
            self.reset_balance(state["chat"])
        elif text in {TOP_UP, CALIBRATE, "/balance", RESET}:
            operation = {TOP_UP: "deposit", RESET: "reset"}.get(text, "calibration")
            chats = self.chats()
            if len(chats) == 1:
                self.begin(operation, chats[0]["chat"])
            elif chats:
                self.move("pick_" + operation)
                self.show("<b>Выбери переписку</b>")
            else:
                self.home("Напиши текущий баланс в подключённом чате, затем нажми кнопку ещё раз.")
        elif step.startswith("pick_"):
            row = next((r for r in self.chats() if self.choice(r) == text), None)
            if row:
                self.begin(step[5:], row["chat"])
            else:
                self.show("Выбери переписку кнопкой внизу.")
        elif step == "deposit" and text == CUSTOM:
            self.move("amount", state["chat"])
            self.show(f"<b>Другая сумма</b> · {self.title(state['chat'])}\n\nВведи сумму в рублях, например <code>25 000,50</code>.")
        elif (step == "deposit" and text == MILLION) or step == "amount":
            try:
                value = 100000000 if text == MILLION and step == "deposit" else money(text.removeprefix("+").strip())
                if value <= 0:
                    raise ValueError
            except ValueError:
                self.show("Введи положительную сумму в рублях или нажми «Отмена».")
                return True
            chat = state["chat"]
            snap = self.snapshot(chat)
            if not snap:
                self.home("Баланс из переписки больше недоступен. Отправь актуальный остаток собеседнику.")
                return True
            mid, _, before = snap
            self.db.execute("INSERT INTO deposits(chat,after_mid,amount) VALUES(?,?,?)", (chat, mid, value))
            self.db.execute("UPDATE batches SET due=0 WHERE chat=? AND first_mid>? AND state='open'", (chat, mid))
            self.home(f"<b>✓ Пополнение учтено</b> · {self.title(chat)}\n\n"
                      f"{display(before)} + {display(value)} = <b>{display(before+value)} ₽</b>\n"
                      f"Для копирования  <code>{display(before+value)}</code>")
        else:
            return False
        return True
