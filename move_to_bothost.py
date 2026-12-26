"""Interactive cutover on the Mac that currently runs the LaunchAgent."""
import os
from pathlib import Path
import subprocess
import time

LABEL = "local.receipt-balance-bot"
DOMAIN = f"gui/{os.getuid()}"
SERVICE = f"{DOMAIN}/{LABEL}"
PLIST = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")


def launch(*args):
    return subprocess.run(["/bin/launchctl", *args], capture_output=True).returncode == 0


def main():
    os.umask(0o077)
    print("Check Scan  ·  Перенос в BotHost\n")
    print("Заверши расчёты и закрой окно меню Check Scan перед запуском сервера.")
    print("Бот на Mac остановится, автозапуск отключится. Местные данные останутся на Mac.")
    if input("\nДля остановки бота на Mac напиши ДА и нажми Enter  ").strip().lower() != "да":
        return
    was_loaded = launch("print", SERVICE)
    if not launch("disable", SERVICE):
        raise SystemExit("Не удалось отключить автозапуск. Перенос прерван.")
    try:
        if was_loaded and not launch("bootout", SERVICE) and launch("print", SERVICE):
            raise RuntimeError("Не удалось остановить службу")
        for _ in range(40):
            if not launch("print", SERVICE):
                break
            time.sleep(.25)
        else:
            raise RuntimeError("Служба всё ещё запущена")
    except BaseException:
        launch("enable", SERVICE)
        if was_loaded and not launch("print", SERVICE):
            launch("bootstrap", DOMAIN, str(PLIST))
        raise
    print("Бот на Mac остановлен. Теперь запусти Check Scan в BotHost.")
    print("Git URL  https://github.com/vanyaby/check-scan-bot.git")
    print("Выбери Dockerfile и ветку main. Вставь токен в Bot Token.")
    print("Открой ссылку привязки из логов сервера и напиши актуальный баланс в рабочий чат.")


if __name__ == "__main__":
    main()
