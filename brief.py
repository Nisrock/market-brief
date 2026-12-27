"""Сводка за последний закрытый день. Python 3.10+, стандартная библиотека."""
import argparse
import csv
import json
import os
import re
import sys
from datetime import date, timedelta
from http.client import HTTPSConnection, HTTPException
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LIMIT = 4
# Порядок задаёт приоритет. Эти проверки работают и без ИИ.
ACTIONS = {
    "empty": "Сверить наличие и проверить, остановлена ли реклама.",
    "no_sales": "Сверить отчёт по заказам с рекламным кабинетом.",
    "stock": "Уточнить дату поставки и сверить её с запасом.",
    "ads": "Сверить долю рекламы с маржой после комиссий.",
    "drop": "Проверить цену и доступность карточки.",
}
DEMO = "ДЕМО · пример из файла, без запроса к модели"
LIVE = "ИИ · получен ответ на живой запрос"
RULES = "ПРАВИЛА · без запроса к модели"


def load_days(path):
    data = {}
    with path.open(encoding="utf-8-sig", newline="") as src:
        reader = csv.DictReader(src)
        if reader.fieldnames != "date sku name orders revenue ads stock".split():
            raise ValueError("Ожидаются столбцы как в sales.csv.")
        for r in reader:
            try:
                d, sku, name = date.fromisoformat(r["date"]), r["sku"], r["name"].strip()
                nums = [int(r[k]) for k in ("orders", "revenue", "ads", "stock")]
                if None in r or not re.fullmatch(r"[A-Za-z0-9_-]{1,30}", sku):
                    raise ValueError
                if min(nums) < 0 or not name.isprintable() or not 1 <= len(name) <= 45:
                    raise ValueError
            except (ValueError, TypeError, AttributeError) as exc:
                raise ValueError(f"Строка {reader.line_num}. Проверьте дату, SKU, название и числа.") from exc
            history = data.setdefault(sku, {})
            if d in history:
                raise ValueError(f"Повтор строки {sku} за {d}.")
            history[d] = (name, *nums)
    days = sorted({d for h in data.values() for d in h})
    if len(days) != 3 or days[-1] - days[0] != timedelta(days=2):
        raise ValueError("Нужны три последовательных полных дня.")
    for sku, h in data.items():
        if len(h) != 3 or len({r[0] for r in h.values()}) != 1:
            raise ValueError(f"{sku}. Пропуск дня или изменилось название.")
    return days[-1], {k: [h[d] for d in days] for k, h in data.items()}


def analyze(sku, rows):
    name, orders, revenue, ads, stock = rows[-1]
    prior = rows[0][1] + rows[1][1]
    total = prior + orders
    facts = {}
    if stock == 0:
        facts["empty"] = ("Последние два дня остаток на конец дня 0 шт." if rows[1][4] == 0
                          else "На конец дня 0 шт.")
    if ads and not revenue:
        facts["no_sales"] = f"Расходы на рекламу {ads} ₽, выручка 0 ₽."
    if stock and total and stock * 3 < 7 * total:
        days = stock * 3 / total
        label = f"{days:.1f}".removesuffix(".0").replace(".", ",")
        unit = "день" if label == "1" else "дня" if label in ("2", "3", "4") or "," in label else "дней"
        cover = {"0": "меньше 0,1 дня", "7": "меньше 7 дней"}.get(label, f"около {label} {unit}")
        if days.is_integer():
            cover = f"{label} {unit}"
        pace = f"{total / 3:.1f}".removesuffix(".0").replace(".", ",")
        facts["stock"] = f"Осталось {stock} шт. Продажи в среднем {pace} шт. в день. Запас {cover}."
    if revenue and ads * 100 > revenue * 15:
        share = 100 * ads / revenue
        label = ">15" if round(share, 1) == 15 else f"{share:.1f}".removesuffix(".0")
        amounts = f"{ads:,} из {revenue:,} ₽".replace(",", " ")
        facts["ads"] = f"На рекламу ушло {label.replace('.', ',')}% выручки ({amounts})."
        delta = ads - rows[1][3]
        if delta > 0 and revenue == rows[1][2]:
            increase = f"{delta:,}".replace(",", " ")
            facts["ads"] += f" При той же выручке расход вырос на {increase} ₽ за день."
    if stock and prior >= 10 and orders * 200 <= 70 * prior:
        drop = (prior - 2 * orders) * 100 / prior
        avg = f"{prior / 2:g}".replace(".", ",")
        facts["drop"] = f"Заказов за день {orders}, в среднем за два предыдущих {avg} (−{drop:.0f}%)."
    # Последовательность дней сохраняем, чтобы отличать скачок от устойчивого тренда.
    series = {key: [row[n] for row in rows]
              for n, key in enumerate(("orders", "revenue", "ads", "stock"), 1)}
    return dict(sku=sku, name=name, facts=facts, orders=orders, revenue=revenue, ads=ads,
                stock=stock, prior=prior, total=total, series=series)


def rank(item):
    # В одной группе раньше показываем меньший запас или более крупную потерю.
    f = next(iter(item["facts"]))
    size = {"stock": item["stock"] * 3 / max(item["total"], 1),
            "ads": 15 * item["revenue"] - 100 * item["ads"],
            "drop": 2 * item["orders"] - item["prior"]}.get(f, -item["ads"])
    return list(ACTIONS).index(f), size, item["sku"]


def model_input(selected):
    # Только данные отобранных позиций. Не передаём заголовки товаров и SKU.
    return {str(i): {"signals": item["facts"], "series": item["series"]}
            for i, item in enumerate(selected, 1)}


def make_prompt(selected):
    instructions = (ROOT / "prompt.txt").read_text(encoding="utf-8").strip()
    if not instructions:
        raise ValueError("Пустая инструкция модели")
    return instructions + "\n" + json.dumps(model_input(selected), ensure_ascii=False)


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Повтор ключа в JSON")
        result[key] = value
    return result


# Модель пишет только качественную часть. Все измерения выводим из facts.
NUMERIC_WORD = re.compile(
    r"\b(?:н[уо]л|один|одн(?:а\b|о\b|ой|ог|ом|у\b|и\b)|перв|дв[аеуо]|втор|три\b|"
    r"тр[её][хм]|трет|четыр|четв[её]рт|пят[ьиое]|шест|сем[ьи]|седьм|восем|восьм|"
    r"девят|десят|тридц|сорок|сто\b|сот|тысяч|милли|процент|рубл|"
    r"вдвое|втрое|вдвойн|удво|утрои|кратн|половин|полтор|пару\b)", re.I)
TOPICS = {
    "empty": r"остат|налич|склад|запас|постав|товар",
    "no_sales": r"реклам|кампан|расход|списан|показ|заказ|выруч",
    "stock": r"постав|запас|склад|партии|пополн|остат",
    "ads": r"\bставк|кампан|расход|реклам|клик|показ|объявлен",
    "drop": r"показ|заказ|конверс|карточ|трафик|продаж|цен[ауы]",
}


def validate(reply, selected):
    keys = {str(i) for i in range(1, len(selected) + 1)}
    if not isinstance(reply, dict) or set(reply) != keys:
        raise ValueError("Неверный набор позиций")
    suggestions = []
    for i, item in enumerate(selected, 1):
        row = reply[str(i)]
        if not isinstance(row, dict) or set(row) != {"signal", "question", "check"}:
            raise ValueError("Неверный формат рекомендации")
        signal, question, check = row["signal"], row["question"], row["check"]
        if not all(isinstance(v, str) for v in (signal, question, check)) or signal not in item["facts"]:
            raise ValueError("Сигнал отсутствует в расчёте")
        if (not re.fullmatch(r"[А-ЯЁ][а-яёА-ЯЁ ,\-]{13,88}\?", question)
                or not 20 <= len(check) <= 100
                or not re.fullmatch(r"(?:Сверить|Сравнить|Проверить|Уточнить|Сопоставить|Запросить) "
                                    r"[а-яёА-ЯЁ ,\-]+\.", check)):
            raise ValueError("Нужны короткий вопрос и проверка без чисел и ссылок")
        advice = question + " " + check
        if NUMERIC_WORD.search(advice) or not re.search(TOPICS[signal], advice, re.I):
            raise ValueError("Возможное числовое утверждение или неверная тема")
        suggestions.append(advice)
    return suggestions


def recommendations(selected, mode, prompt=None):
    base = [ACTIONS[next(iter(it["facts"]))] for it in selected]
    if not selected:
        return base, "ПРАВИЛА · нет сигналов, запрос не нужен"
    if mode is None:
        return base, RULES
    live = mode == "live"
    if live and not all(os.getenv(key, "").strip() for key in ("OPENAI_API_KEY", "OPENAI_MODEL")):
        return base, "ПРАВИЛА · модель не настроена, запрос не выполнялся"
    try:
        if live:
            request = make_prompt(selected) if prompt is None else prompt
            if not request:
                return base, "ПРАВИЛА · нет инструкции, запрос не выполнялся"
            reply = json.loads(ask(request), object_pairs_hook=unique_fields)
        else:
            example = json.loads(Path(mode).read_text(encoding="utf-8-sig"), object_pairs_hook=unique_fields)
            if example["input"] != model_input(selected):
                raise ValueError("Пример относится к другим данным")
            reply = example["reply"]
        return validate(reply, selected), LIVE if live else DEMO
    except (OSError, HTTPException, KeyError, ValueError, TypeError, IndexError, AttributeError, RecursionError):
        why = "ошибка запроса или некорректный ответ ИИ" if live else "пример не подходит к данным"
        return base, "ПРАВИЛА · " + why


def post(host, path, payload, headers=None):
    conn = HTTPSConnection(host, timeout=20)
    try:
        conn.request("POST", path, json.dumps(payload).encode(),
                     {"Content-Type": "application/json", **(headers or {})})
        resp = conn.getresponse()
        if resp.status != 200:
            raise ValueError(f"HTTP {resp.status}")
        return json.loads(resp.read(128000))
    finally:
        conn.close()


def ask(prompt):
    key = os.environ["OPENAI_API_KEY"]
    obj = post("api.openai.com", "/v1/chat/completions",
               {"model": os.environ["OPENAI_MODEL"], "response_format": {"type": "json_object"},
                "messages": [{"role": "user", "content": prompt}]},
               {"Authorization": "Bearer " + key})
    return obj["choices"][0]["message"]["content"]


def telegram(token, method, **params):
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
        raise ValueError("Проверьте токен")
    obj = post("api.telegram.org", f"/bot{token}/{method}", params)
    if obj.get("ok") is not True:
        raise ValueError("Ошибка Bot API")
    return obj["result"]


def send(text, token=None, chat=None):
    token = token or os.environ["TELEGRAM_BOT_TOKEN"]
    chat = str(chat if chat is not None else os.environ["TELEGRAM_CHAT_ID"]).strip()
    if not re.fullmatch(r"-?[1-9]\d*", chat):
        raise ValueError("Нужен числовой ID чата")
    result = telegram(token, "sendMessage", chat_id=chat, text=text)
    if str(result["chat"]["id"]) != chat or result.get("message_id", 0) <= 0:
        raise ValueError("Нет подтверждения")
    return result["message_id"]


def summary(day, items, mode=None, *, save_prompt=None):
    flagged = sorted((i for i in items if i["facts"]), key=rank)
    top = flagged[:LIMIT]
    prompt = None
    if save_prompt is not None:
        try:
            prompt = make_prompt(top)
        except (OSError, ValueError):
            prompt = ""
        save_prompt.write_text(prompt + "\n", encoding="utf-8")
    tips, method = recommendations(top, mode, prompt)
    lines = [f"Магазин · {day:%d.%m.%Y}\nПроверить {len(flagged)} из {len(items)} товаров\n{method}"]
    for i, (item, tip) in enumerate(zip(top, tips), 1):
        facts = " ".join(item["facts"].values())
        lines.append(f"{i}. {item['name']} · {item['sku']}\n{facts}\n{tip}")
    if len(flagged) > LIMIT:
        lines.append(f"Ещё {len(flagged) - LIMIT} поз. в полном отчёте.")
    if not top:
        lines.append("Сигналов по заданным порогам нет.")
    return "\n\n".join(lines), flagged, method


def build(csv_file, out_dir, mode=None):
    day, history = load_days(csv_file)
    items = [analyze(k, rows) for k, rows in history.items()]
    out_dir.mkdir(parents=True, exist_ok=True)
    text, _, method = summary(day, items, mode, save_prompt=out_dir / "request.txt")
    for name, value in [("brief.txt", text), ("all.json", items)]:
        data = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
        (out_dir / name).write_text(data + "\n", encoding="utf-8")
    return text, method


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("csv", type=Path, nargs="?", default=ROOT / "sales.csv")
    ai = parser.add_mutually_exclusive_group()
    ai.add_argument("--ai", action="store_true", help="живой запрос к модели, расходует средства API")
    ai.add_argument("--advice", type=Path, help="демо с образцом JSON без запроса к модели")
    parser.add_argument("--send", action="store_true", help="отправить текст в Telegram")
    parser.add_argument("--out", type=Path, default=ROOT / "out")
    args = parser.parse_args()
    text, _ = build(args.csv, args.out, "live" if args.ai else args.advice)
    print(text)
    if args.send:
        try:
            print("Telegram подтвердил сообщение", send(text))
        except (KeyError, HTTPException, OSError, TypeError, ValueError, AttributeError):
            sys.exit("Доставка не подтверждена. Проверьте настройки и чат перед повтором.")
    else:
        print("Локальный просмотр. В Telegram ничего не отправлено.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, csv.Error) as error:
        sys.exit(f"Ошибка данных или файла. {error}")
