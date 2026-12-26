"""Interactive cutover on the Mac that currently runs the LaunchAgent."""
import os
from pathlib import Path
import subprocess
import tempfile
import time

from migration import ARCHIVE, export

LABEL = "local.receipt-balance-bot"
DOMAIN = f"gui/{os.getuid()}"
SERVICE = f"{DOMAIN}/{LABEL}"
BASE = Path.home() / "Library/Application Support/ReceiptBalanceBot"
PLIST = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")


def launch(*args):
    return subprocess.run(["/bin/launchctl", *args], capture_output=True).returncode == 0


def main():
    os.umask(0o077)
    print("Check Scan  ·  Перенос в BotHost\n")
    print("Продолжай, когда в логах сервера появится «Жду check-scan.zip».")
    print("Служба на Mac остановится, автозапуск отключится. Закрой старое меню Check Scan.")
    print("Не отправляй чеки до сообщения «Приём обновлений активен» на сервере.")
    if input("\nДля переноса напиши ДА и нажми Enter  ").strip().lower() != "да":
        return
    bot_id = (BASE / "token").read_text().strip().split(":", 1)[0]
    source = BASE / ".runtime"
    # Check permissions, schema and disk space before switching off the Mac.
    out = Path.home() / "Downloads" / "Check Scan - BotHost"
    out.mkdir(exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        export(source, Path(tmp) / ARCHIVE, bot_id)
    if not launch("print", SERVICE):
        raise SystemExit("Локальная служба уже остановлена. Проверь предыдущий архив.")
    if not launch("disable", SERVICE):
        raise SystemExit("Не удалось отключить автозапуск. Перенос прерван.")
    try:
        if not launch("bootout", SERVICE):
            raise RuntimeError("Не удалось остановить службу")
        for _ in range(40):
            if not launch("print", SERVICE):
                break
            time.sleep(.25)
        else:
            raise RuntimeError("Служба всё ещё запущена")
        count = export(source, out / ARCHIVE, bot_id)
    except BaseException:
        launch("enable", SERVICE)
        if not launch("print", SERVICE):
            launch("bootstrap", DOMAIN, str(PLIST))
        raise
    print(f"Mac остановлен. Сохранено аккаунтов — {count}.")
    print(f"Загрузи {out / ARCHIVE} в data через файловый менеджер BotHost.")
    print("Не распаковывай архив и не публикуй его. Он содержит историю и балансы.")
    subprocess.run(["open", "-R", out / ARCHIVE])


if __name__ == "__main__":
    main()
