import datetime as dt
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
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
            s.save(db, row, (time.time()-i,"exact"))
        self.assertEqual(len(s.pick(db)),5)
        ids=[r[0] for r in s.pick(db)]
        db.executemany("UPDATE ideas SET sent=1 WHERE id=?",[(x,) for x in ids])
        self.assertEqual(len(s.pick(db)),2)
        db.close()
    def test_instagram(self):
        with s.connect(':memory:') as db:
            for i in range(2):
                s.instagram_item(db,dict(shortCode='ABCDEFGHIJK',caption='combo duo Mathilda',videoUrl=True,timestamp=time.time()-60))
            self.assertEqual([x[0] for x in s.pick(db)],['ig:ABCDEFGHIJK'])

class PublicationDates(unittest.TestCase):
    def setUp(self):
        self.now=dt.datetime(2027,1,3,22,10,tzinfo=dt.timezone.utc).timestamp()
        clock=patch.object(s.time,"time",return_value=self.now)
        self.clock=clock.start()
        self.addCleanup(clock.stop)
        self.db=s.connect(":memory:")
        self.addCleanup(self.db.close)

    def entry(self,i,**kw):
        return dict(dict(id=str(i)*11,title=f'MLBB combo duo {i}',duration=41),**kw)

    def test_newest_before_popular_cross_year(self):
        rows=[self.entry(i, timestamp=self.now-i*86400,view_count=1000000*i) for i in range(7)]
        s.cache_search(self.db, rows[::-1])
        self.assertEqual([x[0] for x in s.pick(self.db)], [str(i)*11 for i in range(5)])
        self.assertIn('after:2026-12-27',s.query('combo'))
        self.assertIn('≈',s.publication_label(*s.pick(self.db)[0][-2:]))
        self.clock.return_value += s.WEEK
        self.assertEqual(s.pick(self.db), [])

    def test_bad_future_old_and_reuploads(self):
        rows=[self.entry(0,timestamp=self.now+30),self.entry(1,timestamp=self.now-s.WEEK),
              self.entry(2,upload_date='20261215'),self.entry(3,timestamp=self.now,title='MLBB combo old patch'),
              self.entry(4,timestamp=self.now,title='MLBB combo перезалив'),
              self.entry(5,timestamp=self.now,live_status='is_upcoming')]
        with patch.object(s,'details') as meta:
            s.cache_search(self.db,rows)
            meta.assert_not_called()
        self.assertEqual(s.pick(self.db), [])
        for raw in ('not a date','20270231','2027010'):
            self.assertIsNone(s.publication({'upload_date':raw}))

    def test_detail_budget_and_missing_date(self):
        with patch.object(s,'details',side_effect=[self.entry(1,upload_date='20270102'),self.entry(2)]) as meta:
            s.cache_search(self.db,[self.entry(i,duration=None) for i in range(1,7)])
        self.assertEqual(meta.call_count,2)
        rows=s.pick(self.db)
        self.assertEqual([x[0] for x in rows],['1'*11])
        self.assertEqual(s.publication_label(*rows[0][-2:]),'02.01.2027 UTC')

    def test_old_cache_and_sent_history(self):
        for i in range(2):
            self.db.execute('INSERT INTO ideas VALUES(?,?,?,?,?,?,?,?,?)',
                            (*s.candidate(self.entry(i)),self.now,i))
        self.assertFalse(s.pick(self.db))
        s.cache_search(self.db,[self.entry(i,timestamp=self.now-300) for i in range(2)])
        s.cache_search(self.db,[self.entry(0,timestamp=self.now)])
        self.assertEqual([x[7] for x in s.pick(self.db)],[self.now-300])
        self.assertEqual(self.db.execute("SELECT sum(sent) FROM ideas").fetchone()[0],1)

    def test_instagram_iso_and_invalid(self):
        for i,raw in enumerate([None,'invalid','2027-01-03T22:00:00.000Z','2026-12-01T22:00:00Z']):
            s.instagram_item(self.db,dict(shortCode=str(i)*11,caption='combo Mathilda',videoUrl=True,timestamp=raw))
        rows=s.pick(self.db)
        self.assertEqual([x[0] for x in rows],['ig:'+'2'*11])
        self.assertEqual(s.publication_label(*rows[0][-2:]),'04.01.2027 01:00 МСК')

    def test_delivery_with_cached_instagram_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            ideas=Path(tmp)/'ideas.sqlite3'
            source=Path(tmp)/'news.sqlite3'
            with closing(sqlite3.connect(source)) as db:
                db.execute("CREATE TABLE news(code,title,created,photo,state)")
                db.execute("INSERT INTO news VALUES('ABCDEFGHIJK','combo duo',?,'video:example','ready')",(self.now-300,))
                db.commit()
            s.collect(source,ideas)
            with patch.object(s,'connect',return_value=s.connect(ideas)):
                api=Mock()
                with patch.object(s,'lock'):
                    s.deliver(7,api)
                text=api.call_args.kwargs['json']['text']
                self.assertIn('Опубликовано 04.01.2027 01:05 МСК',text)
                self.assertIn('instagram.com/p/ABCDEFGHIJK/',text)
            with closing(s.connect(ideas)) as db:
                self.assertFalse(s.pick(db))

    def test_flat_date_enabled(self):
        with patch('yt_dlp.YoutubeDL') as y:
            y.return_value.__enter__.return_value.extract_info.return_value={'entries':[]}
            s.search('duo')
            self.assertIn('approximate_date', y.call_args.args[0]['extractor_args']['youtubetab'])
            call=y.return_value.__enter__.return_value.extract_info.call_args
            self.assertIn('after:2026-12-27',call.args[0])
            self.assertFalse(call.kwargs['download'])

    def test_limit_moscow_and_pause(self):
        for i in range(22):
            key=str(i).zfill(11)
            s.save(self.db,s.candidate(dict(id=key,title=f'MLBB combo {i}',duration=30)),(self.now-i,'exact'))
        self.assertIsNone(s.reserve(self.db,self.now,True))
        self.assertEqual(len(set(s.reserve(self.db,self.now,False) for i in range(20))),20)
        self.assertIsNone(s.reserve(self.db,self.now,False))
        self.assertIsNotNone(s.reserve(self.db,self.now+86400,False))

    def test_selection(self):
        for i in range(7):
            s.save(self.db,s.candidate(self.entry(i)),(self.now-i,'exact'))
        for i,score in [(0,2),(6,9),(5,7)]:
            self.db.execute("INSERT INTO checks VALUES(?,?,'speech',?,'example',5)",(str(i)*11,'2027-01-04',score))
        got=[r[0] for r in s.pick(self.db)]
        self.assertEqual(got[:2],['6'*11,'5'*11])
        self.assertNotIn('0'*11,got)
        self.assertEqual(len(got),5)

    def test_subtitles_skip_download(self):
        with patch('yt_dlp.YoutubeDL') as y, patch.object(s,'classify',return_value=(7,'example')):
            yt=y.return_value.__enter__.return_value
            yt.extract_info.return_value={'id':'A'*11,'duration':61,'subtitles':{'en':[dict(ext='json3',url='test')]}}
            yt.urlopen.return_value.__enter__.return_value.read.return_value=s.json.dumps({'events':[{'segs':[{'utf8':'example '*40}]}]})
            self.assertEqual(s.inspect_clip('A'*11),('captions',7,'example'))
            yt.process_info.assert_not_called()
