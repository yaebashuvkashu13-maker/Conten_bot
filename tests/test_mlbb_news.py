import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import unittest
from unittest.mock import Mock, patch
import datetime as dt
import mlbb_news as n


class Review(unittest.TestCase):
    def setUp(self):
        with patch.object(n, "DB", ":memory:"):
            self.db = n.connect()
        self.api = Mock(return_value={"message_id": 8})
        self.target = "@channel"
        self.q = {"from":{"id":7}, "message":{"chat":{"id":7},"message_id":8},
                  "data":"news:yes:abcd"}
        self.row = dict(timestamp=dt.datetime.now(dt.timezone.utc).isoformat(),
                        shortCode="abcd",caption="Новый скин для героя вышел сегодня")
        self.assertEqual(n.ingest(self.db, self.row), 1)
        with patch.object(n.time, "sleep"):
            n.previews(self.db, 7, self.api, self.target)
        self.assertEqual(self.api.call_args.kwargs["json"]["chat_id"], 7)
        self.api.reset_mock()

    def decide(self):
        return n.decide(self.db,self.q,7,self.api,self.target)

    def test_owner(self):
        self.q["from"]["id"]=77
        self.decide()
        self.api.assert_not_called()

    def test_repeat(self):
        self.decide()
        self.decide()
        self.assertEqual([x.args[0] for x in self.api.call_args_list],["sendMessage","editMessageReplyMarkup"])
        self.assertEqual(n.used(self.db),1)

    def test_no(self):
        self.q["data"]="news:no:abcd"
        self.decide()
        self.assertEqual(self.api.call_args.args[0],"editMessageReplyMarkup")
        self.assertEqual(n.used(self.db),0)

    def test_fail_closed(self):
        self.api.side_effect=[TimeoutError(),None]
        self.decide()
        self.decide()
        self.assertEqual(self.api.call_count,2)

    def test_limit(self):
        for i in range(5):
            self.db.execute("INSERT INTO news(code,sent_day) VALUES(?,?)",(str(i),n.day()))
        self.db.commit()
        self.decide()
        self.api.assert_not_called()

    def test_dedup(self):
        self.assertEqual(n.ingest(self.db,dict(self.row,shortCode="efgh")),0)

    def test_paid(self):
        with patch.object(n,"apify",side_effect=[{"data":{"plan":{"monthlyBasePriceUsd":5}}},{"data":{}}]):
            self.assertEqual(n.collect({}, self.db),"free_limit")

    def test_once(self):
        plan = {"data":{"plan":{"monthlyBasePriceUsd":0,"monthlyUsageCreditsUsd":5}}}
        limits = {"data":{"current":{"monthlyUsageUsd":1},"limits":{"maxMonthlyUsageUsd":5}}}
        with patch.object(n,"apify",side_effect=[plan,limits,[],plan,limits]) as api:
            n.collect({"sources":[]}, self.db)
            self.assertEqual(n.collect({}, self.db),"already")
            self.assertEqual(api.call_count,5)

    def prompt(self, photo=False):
        self.api.return_value = {"message_id": 99}
        self.q["data"] = "news:edit:abcd"
        if photo:
            self.q["message"]["photo"] = [{}]
        self.decide()
        self.assertTrue(self.api.call_args.kwargs["json"]["reply_markup"]["force_reply"])
        self.api.reset_mock()

    def reply(self, text, user=7):
        msg = {"reply_to_message":{"message_id":99},"text":text,"from":{"id":user},"chat":{"id":7}}
        return n.edit_reply(self.db, msg, 7, self.api, self.target)

    def test_caption(self):
        self.prompt(True)
        self.assertFalse(self.reply("нет", 42))
        self.assertTrue(self.reply("Новый облик"))
        args = self.api.call_args_list[0]
        self.assertEqual(args.args[0], "editMessageCaption")
        body = args.kwargs["json"]["caption"]
        self.assertEqual(body,"Новый облик\n\nИсточник https://www.instagram.com/p/abcd/")
        self.assertFalse(self.reply("ещё"))
        self.assertEqual(n.used(self.db), 0)
        self.q["data"]="news:yes:abcd"
        self.assertIn("Проверь", self.decide())
        self.q["data"]=args.kwargs["json"]["reply_markup"]["inline_keyboard"][1][0]["callback_data"]
        self.decide()
        self.assertEqual(n.used(self.db), 1)

        sent = self.api.call_args_list[-2]
        self.assertEqual(sent.args[0], "copyMessage")
        self.assertEqual(sent.kwargs["json"]["caption"], "Новый облик")

    def test_original_photo(self):
        self.q["message"]["photo"] = [{}]
        self.decide()
        sent = self.api.call_args_list[0].kwargs["json"]
        self.assertEqual(sent["caption"], "⚡ Mobile Legends\n\n" + self.row["caption"])
        self.assertEqual(sent["message_id"], 8)

    def test_text(self):
        n.upgrade_buttons(self.db, 7, self.api, self.target)
        self.assertEqual(self.api.call_args.args[0], "editMessageReplyMarkup")
        self.prompt()
        self.reply("Правка")
        self.assertEqual(self.api.call_args_list[0].args[0],"editMessageText")
        self.assertEqual(n.used(self.db),0)

        self.q["data"]="news:yes:abcd:99"
        self.decide()
        sent = self.api.call_args_list[-2]
        self.assertEqual(sent.args[0], "sendMessage")
        self.assertEqual(sent.kwargs["json"], {"chat_id": self.target, "text": "Правка"})

    def test_cancel(self):
        self.prompt(True)
        self.reply("🙂"*520)
        self.reply("/cancel")
        self.assertFalse(self.reply("новость"))
        self.assertTrue(all(c.args[0]=="sendMessage" for c in self.api.call_args_list))

    def test_rejected_post(self):
        self.prompt()
        self.q["data"]="news:no:abcd"
        self.decide()
        self.api.reset_mock()
        self.reply("Правка")
        self.assertEqual(self.api.call_args.args[0],"sendMessage")
