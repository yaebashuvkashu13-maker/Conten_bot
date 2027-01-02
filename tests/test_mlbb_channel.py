import unittest
from unittest.mock import Mock, patch
import mlbb_news as n
import test_mlbb_news as base


class Channel(unittest.TestCase):
    setUp = base.Review.setUp
    decide = base.Review.decide
    slot = base.Review.slot

    def test_numeric_delivery(self):
        self.decide()
        api = Mock(side_effect=[dict(type="channel",username="mlkotleta",id=-123),
             dict(id=19),dict(status='administrator',can_post_messages=True)]*2)
        cid=n.destination(self.db,api)
        self.assertEqual(cid,n.destination(self.db,api))
        self.assertEqual(api.call_args_list[3].kwargs['json']['chat_id'],-123)
        self.api.reset_mock()
        n.dispatch(self.db,7,self.api,self.target,self.slot(),destination_id=cid)
        self.assertEqual(self.api.call_args_list[0].kwargs['json']['chat_id'],-123)

    def test_wrong_channel(self):
        with self.assertRaises(ValueError):
            n.destination(self.db,Mock(return_value=dict(type='channel',username='old',id=-2)))

    def test_explicit_error_back_to_review(self):
        self.decide()
        self.api.side_effect=[RuntimeError("Telegram sendMessage HTTP 403"),None,None]
        n.dispatch(self.db,7,self.api,self.target,self.slot(),destination_id=-123)
        self.assertEqual(self.db.execute("SELECT state,sent_day FROM news").fetchone(),('review',None))

    def test_timeout_recover_never_autosends(self):
        self.decide()
        self.api.side_effect=[TimeoutError(),None,None,None]
        n.dispatch(self.db,7,self.api,self.target,self.slot(),destination_id=-123)
        self.assertEqual(self.db.execute("SELECT state FROM news").fetchone()[0],'sending')
        self.assertIn('возвращён',n.recover(self.db,7,self.api,self.target,8))
        self.assertEqual(self.db.execute("SELECT count(*) FROM schedule").fetchone()[0],0)
        self.assertEqual(self.api.call_args.args[0],'editMessageReplyMarkup')
