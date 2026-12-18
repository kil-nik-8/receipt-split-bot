"""One Telegram bot token in the current user's macOS login keychain."""
import re
import subprocess
import sys
import httpx

SERVICE = "io.github.kil-nik-8.receipt-split-bot"
ACCOUNT = "telegram"
TOKEN = re.compile(r"[0-9]{5,16}:[a-zA-Z0-9_-]{30,100}")
SECURITY = "/usr/bin/security"


def read_token():
    result = subprocess.run(
        [SECURITY, "find-generic-password", "-s", SERVICE, "-a", ACCOUNT, "-w"],
        capture_output=True, timeout=30
    )
    token = result.stdout.decode().strip()
    if result.returncode or not TOKEN.fullmatch(token):
        raise RuntimeError("Токен бота недоступен в Связке ключей.")
    return token


def store(token):
    if not TOKEN.fullmatch(token):
        raise ValueError("Неверный формат токена Telegram.")
    # Pass a validated value through a pipe, never in the process argument list.
    command = f"add-generic-password -U -a {ACCOUNT} -s {SERVICE} -w {token}\n"
    subprocess.run([SECURITY, "-i"], input=command.encode(), capture_output=True, timeout=45)
    if read_token() != token:
        raise RuntimeError("Связка ключей не подтвердила запись.")


def ask(expected):
    if not re.fullmatch(r"[a-zA-Z0-9_]{3,64}", expected):
        raise SystemExit("Укажи имя бота без символа @.")
    result = subprocess.run(["/usr/bin/osascript", "-e", '''
        on run argv
        set expected to "@" & item 1 of argv
        tell current application
            activate
            set prompt to "Вставь действующий API Token " & expected & " из @BotFather. Он нужен для подключения к Telegram Bot API. Сохраним его в Связке ключей этого Mac. Пароль от Mac не нужен."
            set entered to display dialog prompt with title "Общий чек · настройка Telegram" default answer "" with hidden answer buttons {"Отмена", "Подключить"} default button "Подключить" cancel button "Отмена"
            return text returned of entered
        end tell
        end run
    ''', expected], capture_output=True)
    if result.returncode:
        raise SystemExit("Ввод закрыт или окно недоступно.")
    return result.stdout.decode().strip()


def verify(token):
    if not TOKEN.fullmatch(token):
        raise ValueError("Ожидался токен из сообщения @BotFather.")
    with httpx.Client(timeout=20, trust_env=False) as client:
        def call(method):
            response = client.get("https://api.telegram.org/bot" + token + "/" + method)
            if response.status_code in (401, 404):
                raise ValueError(f"Telegram отклонил токен ({method}, HTTP {response.status_code}).")
            response.raise_for_status()
            return response.json()["result"]

        bot = call("getMe")
        if not bot["is_bot"] or not re.fullmatch(r"[a-zA-Z0-9_]+", bot["username"]):
            raise ValueError("Не удалось проверить имя бота.")
        if call("getWebhookInfo").get("url"):
            raise ValueError("У бота есть действующий webhook. Нужен отдельный бот.")
        return bot["username"]


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--check"]:
            print("Telegram: @" + verify(read_token()))
        else:
            if len(sys.argv) != 2:
                raise SystemExit("Ожидалось имя бота без @.")
            credential = ask(sys.argv[1])
            name = verify(credential)
            if name.lower() != sys.argv[1].lower():
                raise SystemExit("Это токен другого бота.")
            store(credential)
            print("Подключён @" + name)
    except Exception as exc:
        # Never pass a request URL or a token to terminal/logs.
        if type(exc) in (RuntimeError, ValueError):
            raise SystemExit(str(exc)) from None
        raise SystemExit("Ошибка настройки Telegram (" + type(exc).__name__ + ").") from None
