import time,unittest
from unittest.mock import patch,Mock
import mlbb_strategies as s
import mlbb_news as n

class Ideas(unittest.TestCase):
    def item(self,**kw):
        return s.candidate(dict(dict(id="ABCDEFGHIJK",title="MLBB Mathilda fast jungle clear",duration=54),**kw))
    def test_filter(self):
        self.assertTrue(self.item())
        for kw in [dict(channel='Gameplay Pro Player'),dict(title='MLBB Savage'),dict(duration=500),dict(title='combo mlbb giveaway'),dict(title='combo chess')]:
            self.assertIsNone(self.item(**kw))
    def test_private(self):
        with patch.object(s,'request') as req:
            n.handle({'message':{'chat':{'id':9},'from':{'id':7},'text':'/strategies'}},7,Mock())
            req.assert_not_called()
            n.handle({'message':{'chat':{'id':7},'from':{'id':7},'text':'/strategies'}},7,Mock())
            req.assert_called_once()
    def test_batch(self):
        db=s.connect(':memory:')
        for i in range(7):
            row=self.item(id=str(i)*11,title=f'MLBB combo duo {i}',view_count=i)
            db.execute("INSERT INTO ideas VALUES(?,?,?,?,?,?,?,?,0)",(*row,time.time()))
        self.assertEqual(len(s.pick(db)),5)
        ids=[r[0] for r in s.pick(db)]
        db.executemany("UPDATE ideas SET sent=1 WHERE id=?",[(x,) for x in ids])
        self.assertEqual(len(s.pick(db)),2)
        db.close()
    def test_instagram(self):
        with s.connect(':memory:') as db:
            for i in range(2):
                s.instagram_item(db,dict(shortCode='ABCDEFGHIJK',caption='combo duo Mathilda',videoUrl=True))
            self.assertEqual([x[0] for x in s.pick(db)],['ig:ABCDEFGHIJK'])
