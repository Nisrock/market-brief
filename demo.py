"""Пошаговый показ на учебных данных. Токен остаётся в памяти до выхода."""
import argparse
import getpass
import secrets
import shutil
import sys
import warnings
from http.client import HTTPException
from time import perf_counter

from brief import ROOT, build, load_days, send, telegram


class DemoError(Exception):
    """Сообщение для пользователя без токена, адреса запроса и содержимого чатов."""


def private_chat(updates, code):
    matches = set()
    for update in updates:
        msg = update.get("message", {})
        chat, sender = msg.get("chat", {}), msg.get("from", {})
        if (chat.get("type") == "private" and msg.get("text", "").strip() == code
                and not sender.get("is_bot") and chat.get("id") == sender.get("id")
                and type(chat.get("id")) is int and chat["id"] > 0):
            matches.add(chat["id"])
    if len(matches) != 1:
        raise ValueError("Нет однозначного совпадения")
    return matches.pop()


def connect(expected_bot=None):
    print("Используйте отдельного тестового бота без других подключений.")
    if expected_bot:
        print(f"Ожидаемый бот · @{expected_bot.lstrip('@')}")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        token = getpass.getpass("Вставьте токен бота и нажмите Enter. Символы скрыты. ").strip()
    if not token:
        raise DemoError("Токен не введён. Для показа без Telegram выберите 1 при запуске.")
    try:
        username = telegram(token, "getMe")["username"]
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError):
        raise DemoError("Telegram не подтвердил бота. Проверьте соединение и токен.") from None
    if not username or (expected_bot and username.casefold() != expected_bot.lstrip("@").casefold()):
        raise DemoError("Имя бота не совпало. Подключение остановлено до чтения сообщений.")
    code = str(secrets.randbelow(90_000_000) + 10_000_000)
    print(f"Откройте https://t.me/{username} в личном чате. Нажмите «Старт».")
    print(f"Отправьте боту отдельным сообщением число {code}.")
    input("Когда сообщение появится в чате, нажмите Enter здесь. ")
    try:
        updates = telegram(token, "getUpdates", timeout=3)
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError):
        raise DemoError("Не удалось прочитать код. Проверьте сеть и другие подключения бота.") from None
    try:
        chat = private_chat(updates, code)
    except (ValueError, TypeError, AttributeError):
        raise DemoError("Не найден единственный личный чат с кодом. Повторите с новым кодом.") from None
    print(f"Личный чат с @{username} найден. Сводка пока не отправлена.")
    return token, chat


def show_data(path):
    day, items = load_days(path)
    print(f"\n{path.name}    {day:%d.%m.%Y}    {len(items)} товаров за три дня")
    print("Товар           Заказы, шт.       Выручка, ₽      Реклама, ₽    Остаток, шт.")
    print("               Д1   Д2   Д3       Д2      Д3      Д2      Д3      Д2      Д3")
    for history in items.values():
        name = history[-1][0]
        counts = "".join(f"{r[1]:>5}" for r in history)
        pairs = "".join(f"{r[col]:>8}" for col in (2, 3, 4) for r in history[-2:])
        print(f"{name:<12}{counts} {pairs}")


def run(live=False, expected_bot=None):
    paired = None
    path = ROOT / "sales.csv"
    load_days(path)  # Отклоняем неверный CSV до обращения к Telegram.
    if live:
        print("Выбран живой запрос к модели. При наличии сигналов возможны расходы на API.")
    else:
        print("ДЕМО · локальный пример, к модели не обращаемся.")
    choice = input("1. Без Telegram    2. Подключить тестового бота\nВыберите 1 или 2. ").strip()
    if choice not in ("1", "2"):
        raise DemoError("Нужно выбрать 1 или 2. Подключений не было.")
    if choice == "2":
        paired = connect(expected_bot)
    if sys.stdout.isatty():
        print("\n" * shutil.get_terminal_size().lines)
    print("Выбрано ·", "живой запрос к модели" if live else "демо из файла",
          "· личный чат подключён" if paired else "· без Telegram")
    input("Можно начинать запись. Нажмите Enter, чтобы показать таблицу. ")
    show_data(path)
    input("\nEnter для расчёта сводки. ")
    start = perf_counter()
    text, _ = build(path, ROOT / "out", "live" if live else ROOT / "example.json")
    elapsed = (perf_counter() - start) * 1000
    print(f"\n{text}\n")
    print(f"Сводка и файлы за {elapsed:.1f} мс · Весь ассортимент в out/all.json")
    if paired and input("\nДля отправки одной сводки в подключённый чат введите 1 и нажмите Enter. ").strip() == "1":
        try:
            number = send(text, *paired)
        except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError):
            raise DemoError("Отправка не подтверждена. До повтора проверьте чат, чтобы не было дубля.") from None
        print(f"Telegram принял сводку. Сообщение № {number}. Откройте чат с ботом.")
    else:
        print("Сводка осталась на компьютере.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--ai", action="store_true", help="живой запрос вместо демо, возможны расходы на API")
    parser.add_argument("--expect-bot", help="ожидаемое имя Telegram-бота, с @ или без")
    args = parser.parse_args()
    try:
        run(args.ai, args.expect_bot)
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nПоказ остановлен.")
    except getpass.GetPassWarning:
        sys.exit("Не удалось скрыть ввод токена. Запустите из обычного терминала.")
    except DemoError as error:
        sys.exit(str(error))
    except (OSError, ValueError):
        sys.exit("Проверьте исходную таблицу, расположение файлов и доступ к папке out.")
