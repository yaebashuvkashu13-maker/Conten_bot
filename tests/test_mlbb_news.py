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
        self.assertEqual([x.args[0] for x in self.api.call_args_list],["copyMessage","editMessageReplyMarkup"])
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
