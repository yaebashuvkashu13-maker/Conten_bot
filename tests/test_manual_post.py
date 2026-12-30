import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import mlbb_news as n
import mlbb_translate as tr


class ImportTest(unittest.TestCase):
    def test_owner(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE cursor_state(offset INTEGER)")
        tr.init(db)
        for i, text in enumerate(["https://instagram.com/p/ABCdef/", "/post https://instagram.com/reel/BCDabc/"]):
            u = dict(update_id=i,message={"text":text,"from":{"id":1},"chat":{"id":1},"message_id":i})
            self.assertFalse(tr.handle(db,Mock(),u,2))
            self.assertTrue(tr.handle(db,Mock(),u,1))
        self.assertEqual(db.execute("SELECT count(*) FROM translations WHERE fid LIKE 'post:%'").fetchone()[0],2)

    def test_review(self):
        with tempfile.TemporaryDirectory() as d, patch.object(n,"DB",str(Path(d)/"db")),patch.object(n,"CONFIG") as config, patch.object(n,"preview_pictures",return_value=["photo"]):
            config.read_text.return_value='{"channel":"@test"}'
            api=Mock(return_value={"message_id":34})
            url="https://www.instagram.com/p/ABCdef/"
            provider=Mock(return_value=dict(shortCode="ABCdef",caption="Новый скин",displayUrl="https://s.cdninstagram.com/photo"))
            for _ in range(2):
                n.manual_post(1,api,url,provider,tr.Problem)
            provider.assert_called_once()
            db=n.connect()
            self.assertEqual(db.execute("SELECT count(*) FROM schedule").fetchone()[0],0)
            self.assertIn(url,db.execute("SELECT text FROM news WHERE state='review'").fetchone()[0])
            q={"message":{"message_id":34,"chat":{"id":1}},"from":{"id":1},"data":"news:yes:ABCdef"}
            n.decide(db,q,1,api,"@test")
            self.assertIn(url,db.execute("SELECT body FROM schedule").fetchone()[0])
            self.assertEqual(db.execute("SELECT file_id FROM schedule").fetchone()[0],"photo")
            db.close()
