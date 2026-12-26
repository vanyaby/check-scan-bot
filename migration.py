"""One-time handover of Check Scan's SQLite ledgers. No Telegram requests."""
from contextlib import closing
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import zipfile

ARCHIVE = "check-scan.zip"
PRIMARY = "ledger.sqlite3"


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def members(root):
    with closing(readonly(root / PRIMARY)) as db:
        ids = [row[0] for row in db.execute("SELECT owner FROM additional_accounts")]
    return {PRIMARY: None, **{f"account-{uid}.sqlite3": uid for uid in ids}}


def verify(root, *, allow_pairing=False):
    records = members(root)
    for name, owner in records.items():
        with closing(readonly(root / name)) as db:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Повреждена база данных")
            actual = db.execute("SELECT owner FROM account WHERE singleton=1").fetchone()
            if (allow_pairing and name == PRIMARY and actual == (None,) and len(records) == 1
                    and db.execute("SELECT pair FROM account WHERE singleton=1").fetchone()[0]):
                continue
            if not actual or not actual[0] or (owner and actual[0] != owner):
                raise ValueError("Ошибка проверки владельца")
    return len(records)


def export(source, destination, bot_id):
    """Call after stopping the writer so all accounts have the same cutoff."""
    if not bot_id.isdecimal():
        raise ValueError("Неверный идентификатор бота")
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        temp = Path(tmp)
        for name in members(source):
            with closing(readonly(source / name)) as live, closing(sqlite3.connect(temp / name)) as backup:
                live.backup(backup)
        count = verify(temp)
        with zipfile.ZipFile(temp / ARCHIVE, "x", zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr("bot_id", bot_id)
            for name in members(temp):
                bundle.write(temp / name, name)
        os.chmod(temp / ARCHIVE, 0o600)
        os.replace(temp / ARCHIVE, destination)
        return count


def restore(root, bot_id):
    """Install a complete, validated bundle atomically. Never replace a live ledger."""
    target = root / "accounts"
    if target.exists():
        verify(target)
        if (target / "bot_id").read_text() != bot_id:
            raise ValueError("Данные принадлежат другому боту")
        return target
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp) / "accounts"
        stage.mkdir(mode=0o700)
        with zipfile.ZipFile(root / ARCHIVE) as bundle:
            if sum(item.file_size for item in bundle.infolist()) > 128 * 1024**2:
                raise ValueError("Архив слишком большой")
            for item in bundle.infolist():
                if not re.fullmatch(r"bot_id|(?:ledger|account-[0-9]+)\.sqlite3", item.filename):
                    raise ValueError("Неизвестный файл в архиве")
                with (stage / item.filename).open("xb") as out:
                    out.write(bundle.read(item))
        if (stage / "bot_id").read_text() != bot_id:
            raise ValueError("Токен и архив принадлежат разным ботам")
        count = verify(stage)
        if len(list(stage.iterdir())) != count + 1:
            raise ValueError("Список аккаунтов не совпадает")
        stage.rename(target)
    print(f"Перенос завершён. Аккаунтов загружено — {count}.", flush=True)
    return target


def prepare_data(root, bot_id):
    """Start empty on first deploy. Ignore archives, never replace an existing ledger."""
    root.mkdir(parents=True, exist_ok=True)
    target = root / "accounts"
    if target.exists():
        if (target / "bot_id").read_text() != bot_id:
            raise ValueError("Данные принадлежат другому боту")
        verify(target, allow_pairing=True)
        return target

    # Initialize the schema and pairing code before making the directory visible.
    from bot import Accounts, Bot
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp) / "accounts"
        stage.mkdir(mode=0o700)
        (stage / "bot_id").write_text(bot_id)
        with closing(sqlite3.connect(stage / PRIMARY)) as db:
            Accounts(Bot(db, None), stage)
        stage.rename(target)
    return target
