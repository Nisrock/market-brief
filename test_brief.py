import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import brief
import demo

MODEL_ENV = {"OPENAI_API_KEY": "test-placeholder", "OPENAI_MODEL": "test-model"}


def facts(orders=20, revenue=10000, ads=0, stock=200, before=20):
    rows = [("Товар", before, 0, 0, 200)] * 2 + [("Товар", orders, revenue, ads, stock)]
    return brief.analyze("SKU", rows)["facts"]


class BriefTests(unittest.TestCase):
    def setUp(self):
        self.sample = brief.ROOT / "example.json"
        self.reply = json.loads(self.sample.read_text(encoding="utf-8"))["reply"]
        self.network = patch("brief.HTTPSConnection", side_effect=AssertionError("Сеть запрещена в тестах"))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.day, data = brief.load_days(brief.ROOT / "sales.csv")
        self.items = [brief.analyze(k, v) for k, v in data.items()]

    def test_store(self):
        text, flagged, _ = brief.summary(self.day, self.items)
        self.assertEqual(len(self.items), 12)
        self.assertEqual([i["sku"] for i in flagged], ["TRAY-07", "LAMP-01", "MUG-12", "TOWEL-03"])
        for part in ["460 ₽", "2 дня", "24%", "−40%", "4 из 12"]:
            self.assertIn(part, text)
        self.assertEqual(text.count("TRAY-07"), 1)

    def test_thresholds(self):
        self.assertEqual(facts(ads=1500, stock=140), {})
        self.assertIn("stock", facts(stock=139))
        self.assertIn("ads", facts(ads=1501))
        self.assertIn("15,5%", facts(ads=1550)["ads"])
        self.assertIn("drop", facts(orders=14))
        self.assertNotIn("drop", facts(orders=15))

    def test_no_division_or_false_drop(self):
        self.assertEqual(facts(0, 0, 0, 12, 0), {})
        self.assertEqual(list(facts(0, 0, 540, 0)), ["empty", "no_sales"])
        self.assertNotIn("drop", facts(0, 0, 0, 20, 2))

    def test_incomplete_and_duplicate_csv(self):
        rows = (brief.ROOT / "sales.csv").read_text(encoding="utf-8").splitlines()
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "data.csv"
            for bad in (rows[:-1], rows + rows[1:2], rows + ["bad"]):
                target.write_text("\n".join(bad), encoding="utf-8")
                with self.assertRaises(ValueError):
                    brief.load_days(target)

    def test_demo_is_offline_and_keeps_facts_and_order(self):
        with patch("brief.post") as network:
            text, flagged, mode = brief.summary(self.day, self.items, self.sample)
            plain, original, _ = brief.summary(self.day, self.items)
        network.assert_not_called()
        self.assertEqual(mode, brief.DEMO)
        self.assertIn(brief.DEMO, text)
        self.assertEqual(original, flagged)
        self.assertIn("Сопоставить время показов", text)
        self.assertIn("Сравнить цену клика", text)
        self.assertNotEqual(text.split("\n\n")[1:], plain.split("\n\n")[1:])
        for item in original:
            for fact in item["facts"].values():
                self.assertIn(fact, text)

    def test_live_advice_is_written_for_this_case(self):
        reply = self.reply
        reply["3"]["question"] = "Выросла ли цена клика у отдельных объявлений?"
        reply["3"]["check"] = "Сопоставить ставки с расходами по объявлениям."
        with patch.dict("os.environ", MODEL_ENV, clear=True), patch("brief.ask", return_value=json.dumps(reply)) as call:
            text, flags, mode = brief.summary(self.day, self.items, "live")
        self.assertEqual(mode, brief.LIVE)
        self.assertIn(brief.LIVE, text)
        self.assertIn(reply["3"]["question"], text)
        self.assertIn("24%", text)
        self.assertIn("1 080 ₽", text)
        self.assertEqual(flags, brief.summary(self.day, self.items)[1])
        call.assert_called_once()
        prompt = call.call_args.args[0]
        self.assertNotIn("TRAY-07", prompt)
        self.assertNotIn("Кружка", prompt)
        self.assertEqual(json.loads(prompt.splitlines()[-1])["3"]["series"]["ads"], [1600, 1800, 2880])

    def test_bad_advice_is_rejected_as_a_whole(self):
        base = brief.summary(self.day, self.items)[0].split("\n\n")[1:]
        bad_rows = [
            {"question": "Реклама подорожала на 900 рублей?"},
            {"question": "Цена клика выросла в два раза?"},
            {"check": "Сравнить стоимость клика с данными за пять дней."},
            {"check": "Отключить рекламную кампанию немедленно."},
            {"signal": "empty"},
            {"amount": 0},
            {"check": False},
            {"question": "Выросла ли цена клика?", "check": "Проверить https://example.com."},
            {"question": "Была ли задержка поставки товара?", "check": "Проверить сроки приёмки товара на складе."},
        ]
        bad_json = ["нет ответа", "{}", "[]", '{"1":{},"1":{}}',
                    json.dumps({**self.reply, "5": self.reply["3"]})]
        for fields in bad_rows:
            row = {**self.reply["3"], **fields}
            bad_json.append(json.dumps({**self.reply, "3": row}))
        valid = json.dumps(self.reply)
        bad_json.append('{"1": {},' + valid[1:])
        with patch.dict("os.environ", MODEL_ENV, clear=True):
            for raw in bad_json:
                with self.subTest(raw=raw), patch("brief.ask", return_value=raw):
                    text, _, mode = brief.summary(self.day, self.items, "live")
                    self.assertTrue(mode.startswith("ПРАВИЛА"))
                    self.assertIn(mode, text)
                    self.assertEqual(text.split("\n\n")[1:], base)

    def test_no_model_call_if_missing_settings_or_no_signals(self):
        quiet = [item for item in self.items if not item["facts"]]
        with patch("brief.ask") as ask:
            with patch.dict("os.environ", {}, clear=True):
                text, _, result = brief.summary(self.day, self.items, "live")
                self.assertIn("не настроена", result)
                self.assertIn("ПРАВИЛА", text)
            with patch.dict("os.environ", MODEL_ENV, clear=True):
                text, _, result = brief.summary(self.day, quiet, "live")
                self.assertIn("нет сигналов", result)
            ask.assert_not_called()

    def test_empty_and_overflow(self):
        quiet = [i for i in self.items if not i["facts"]]
        self.assertIn("Сигналов по заданным порогам нет", brief.summary(self.day, quiet)[0])
        rows = [dict(self.items[0], sku=f"SKU-{i}") for i in range(6)]
        text, flagged, _ = brief.summary(self.day, rows)
        self.assertEqual(len(flagged), 6)
        self.assertIn("Ещё 2", text)
        self.assertEqual(text.count("SKU-"), 4)

    def test_local_mode_and_telegram_payload(self):
        with tempfile.TemporaryDirectory() as td, patch("brief.post") as post, redirect_stdout(io.StringIO()):
            args = ["brief.py", "--out", td]
            with patch("sys.argv", args):
                brief.main()
            post.assert_not_called()
            post.return_value = {"ok": True, "result": {"message_id": 7, "chat": {"id": 123}}}
            env = {"TELEGRAM_BOT_TOKEN": "1:FAKE", "TELEGRAM_CHAT_ID": "123"}
            with patch.dict("os.environ", env, clear=True), patch("sys.argv", args + ["--send"]):
                brief.main()
            post.assert_called_once()
            host, path, body = post.call_args.args
            self.assertEqual((host, path), ("api.telegram.org", "/bot1:FAKE/sendMessage"))
            self.assertEqual(body["chat_id"], "123")
            self.assertIn(brief.RULES, body["text"])
            self.assertEqual(body["text"], (Path(td) / "brief.txt").read_text(encoding="utf-8").strip())
            self.assertEqual(len(json.loads((Path(td) / "all.json").read_text(encoding="utf-8"))), 12)

    def test_rejected_delivery_is_not_success(self):
        with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "1:FAKE", "TELEGRAM_CHAT_ID": "123"}):
            with patch("brief.post", return_value={"ok": False}), self.assertRaises(ValueError):
                brief.send("Тест")
            for chat, message in [(777, 7), (123, 0)]:
                reply = {"ok": True, "result": {"message_id": message, "chat": {"id": chat}}}
                with patch("brief.post", return_value=reply), self.assertRaises(ValueError):
                    brief.send("Тест")

    def test_replay_requires_matching_history_even_with_same_signals(self):
        self.items[0]["series"]["revenue"][0] += 100
        result, _, method = brief.summary(self.day, self.items, self.sample)
        self.assertIn("пример не подходит", method)
        self.assertNotIn(brief.DEMO, result)
        self.assertIn(brief.ACTIONS["empty"], result)

    def test_changed_revenue_is_not_flat(self):
        self.assertNotIn("При той же выручке", facts(ads=2200)["ads"])

    def test_bad_csv_never_sent(self):
        with tempfile.TemporaryDirectory() as td, patch("brief.post") as post:
            path = Path(td) / "bad.csv"
            path.write_text("wrong,columns", encoding="utf-8")
            with patch("sys.argv", ["brief.py", str(path), "--ai", "--send"]), self.assertRaises(ValueError):
                brief.main()
            post.assert_not_called()

    def test_pairing_requires_unique_private_sender(self):
        def msg(kind, chat, sender, text="12345678"):
            return {"message": {"chat": {"type": kind, "id": chat}, "from": {"id": sender}, "text": text}}

        bad = [msg("group", 1, 1), msg("private", 2, 3), msg("private", 4, 4, "hello")]
        with self.assertRaises(ValueError):
            demo.private_chat(bad, "12345678")
        one = bad + [msg("private", 5, 5)]
        self.assertEqual(demo.private_chat(one, "12345678"), 5)
        with self.assertRaises(ValueError):
            demo.private_chat(one + [msg("private", 6, 6)], "12345678")

    def test_wrong_bot_stops_before_reading_updates(self):
        with (patch("demo.getpass.getpass", return_value="1:FAKE"),
              patch("demo.telegram", return_value={"username": "other_bot"}) as api,
              redirect_stdout(io.StringIO()) as log, self.assertRaises(demo.DemoError) as error):
            demo.connect("@expected_bot")
        api.assert_called_once_with("1:FAKE", "getMe")
        self.assertNotIn("1:FAKE", log.getvalue() + str(error.exception))

    def test_missing_token_is_local_only(self):
        with (patch("demo.getpass.getpass", return_value=" "), patch("demo.telegram") as api,
              redirect_stdout(io.StringIO()), self.assertRaises(demo.DemoError)):
            demo.connect("expected_bot")
        api.assert_not_called()

    def test_invalid_csv_before_bot_connection(self):
        with (tempfile.TemporaryDirectory() as directory, patch("demo.ROOT", Path(directory)),
              patch("demo.connect") as connect, patch("demo.send") as send):
            (Path(directory) / "sales.csv").write_text("invalid", encoding="utf-8")
            with self.assertRaises(ValueError):
                demo.run(expected_bot="test_bot")
            connect.assert_not_called()
            send.assert_not_called()

    def test_demo_without_telegram_requires_explicit_ai_flag(self):
        reply = {"choices": [{"message": {"content": json.dumps(self.reply)}}]}
        for live, label in [(False, brief.DEMO), (True, brief.LIVE)]:
            with (tempfile.TemporaryDirectory() as temp, patch("demo.ROOT", Path(temp)),
                  patch.dict("os.environ", MODEL_ENV, clear=True), patch("brief.post", return_value=reply) as post,
                  patch("builtins.input", side_effect=["1", "", ""]), redirect_stdout(io.StringIO()) as log):
                for name in ("sales.csv", "example.json", "prompt.txt"):
                    (Path(temp) / name).write_bytes((brief.ROOT / name).read_bytes())
                demo.run(live=live, expected_bot="@test_bot")
                report = (Path(temp) / "out" / "brief.txt").read_text(encoding="utf-8")
                self.assertIn(label, report)
                self.assertIn(label, log.getvalue())
                if live:
                    post.assert_called_once()
                    self.assertEqual(post.call_args.args[0], "api.openai.com")
                else:
                    post.assert_not_called()

    def test_demo_confirms_before_send(self):
        updates = [{"message": {"chat": {"type": "private", "id": 12},
                                "from": {"id": 12}, "text": "10000000"}}]
        for confirm in ("", "1"):
            with (tempfile.TemporaryDirectory() as temp, patch("demo.ROOT", Path(temp)),
                  patch("demo.getpass.getpass", return_value="1:FAKE"), patch("demo.secrets.randbelow", return_value=0),
                  patch("brief.post") as post, redirect_stdout(io.StringIO()) as log,
                  patch("builtins.input", side_effect=["2", "", "", "", confirm])):
                for name in ("sales.csv", "example.json", "prompt.txt"):
                    (Path(temp) / name).write_bytes((brief.ROOT / name).read_bytes())
                post.side_effect = [{"ok": True, "result": {"username": "test_bot"}},
                                    {"ok": True, "result": updates},
                                    {"ok": True, "result": {"message_id": 9, "chat": {"id": 12}}}]
                demo.run(expected_bot="@Test_Bot")
                self.assertNotIn("1:FAKE", log.getvalue())
                self.assertEqual(post.call_count, 3 if confirm else 2)
                if confirm:
                    self.assertEqual(post.call_args.args[2]["chat_id"], "12")
                    self.assertIn("4 из 12", post.call_args.args[2]["text"])
                    self.assertIn(brief.DEMO, post.call_args.args[2]["text"])
                    self.assertIn("№ 9", log.getvalue())

    def test_live_request_and_timeout(self):
        reply = {"choices": [{"message": {"content": json.dumps(self.reply)}}]}
        with patch.dict("os.environ", MODEL_ENV, clear=True), patch("brief.post", side_effect=[reply, TimeoutError]) as client:
            text, _, method = brief.summary(self.day, self.items, "live")
            self.assertEqual(method, brief.LIVE)
            self.assertIn("Сравнить цену клика", text)
            host, endpoint, body, _ = client.call_args.args
            self.assertEqual((host, endpoint), ("api.openai.com", "/v1/chat/completions"))
            self.assertEqual(body["model"], MODEL_ENV["OPENAI_MODEL"])
            fallback, _, method = brief.summary(self.day, self.items, "live")
            self.assertTrue(method.startswith("ПРАВИЛА"))
            self.assertIn(brief.ACTIONS["ads"], fallback)
            self.assertNotIn(brief.LIVE, fallback)
            self.assertEqual(client.call_count, 2)

    def test_missing_prompt_cannot_trigger_live_request(self):
        with (tempfile.TemporaryDirectory() as td, patch.dict("os.environ", MODEL_ENV, clear=True),
              patch("brief.make_prompt", side_effect=FileNotFoundError), patch("brief.post") as network):
            text, method = brief.build(brief.ROOT / "sales.csv", Path(td), "live")
            network.assert_not_called()
            self.assertIn("нет инструкции", method)
            self.assertIn(brief.ACTIONS["empty"], text)

    def test_report_does_not_save_model_credentials(self):
        result = {"choices": [{"message": {"content": json.dumps(self.reply)}}]}
        with (tempfile.TemporaryDirectory() as td, patch.dict("os.environ", MODEL_ENV, clear=True),
              patch("brief.post", return_value=result) as client):
            directory = Path(td)
            text, method = brief.build(brief.ROOT / "sales.csv", directory, "live")
            self.assertEqual(method, brief.LIVE)
            request = (directory / "request.txt").read_text(encoding="utf-8").rstrip()
            self.assertEqual(request, client.call_args.args[2]["messages"][0]["content"])
            self.assertEqual(text, (directory / "brief.txt").read_text(encoding="utf-8").rstrip())
            for output in directory.iterdir():
                self.assertNotIn(MODEL_ENV["OPENAI_API_KEY"], output.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
