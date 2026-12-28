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

    def test_manual_feed(self):
        n.tg_schema(self.db)
        with self.db:
            self.db.execute("INSERT INTO tg_sources VALUES('TSpiritMLBB',1,0)")
            for i,code in enumerate(['other','TG_tspiritmlbb_1','TG_mlbb_148','TG_team_yandex_mlbb_1009']+['TG_cayen_mlb_'+str(i) for i in range(6)]):
                self.db.execute("INSERT INTO news(code,title,created) VALUES(?,?,?)",(code,'Новый герой '+str(i),n.time.time()))
        with patch.object(n,'telegram_feed',return_value=([],{'tspiritmlbb','mlbb','team_yandex_mlbb'})) as feed:
            self.assertEqual(n.scan_tg(self.db,self.target,manual=True),len(n.TG_BASE))
            self.assertFalse(any(c.args[0].lower()=='tspiritmlbb' for c in feed.call_args_list))
        self.api.side_effect=[dict(message_id=i) for i in range(10,16)]
        with patch.object(n.time,'sleep'):
            self.assertEqual([n.previews(self.db,7,self.api,self.target,manual=True) for _ in range(3)],[5,1,0])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM news WHERE state='review' AND code GLOB 'TG_cayen_mlb_*'").fetchone()[0],6)

    def test_latest_audience(self):
        db=self.db
        n.audience_schema(db)
        db.executescript("CREATE TABLE reels(id,title,slot);CREATE TABLE vk_queue(id,slot);INSERT INTO video_length VALUES(1,20);")
        now=n.time.time()
        db.execute("INSERT INTO reels VALUES(1,'MLBB · Miya',?)",(now-7200,))
        for i in [1,0]:
            n.snapshot(db,1,'instagram',dict(views=100-i,likes=5,igReelsAvgWatchTime=15000),now-i*3600)
        text=n.audience_text(db,True)
        self.assertIn("👁 100 · ❤ 5 · 5.0%",text)
        self.assertIn("15.0 с (75%)",text)
        self.assertEqual(n.daily_watch([dict(views=10,averageViewDuration=10),dict(views=30,averageViewDuration=20)]),(17.5,None))
        self.assertEqual(n.daily_watch([]),(None,None))

    def decide(self):
        return n.decide(self.db,self.q,7,self.api,self.target)

    def test_owner(self):
        self.q["from"]["id"]=77
        self.decide()
        self.api.assert_not_called()

    def slot(self):
        return self.db.execute("SELECT slot FROM schedule").fetchone()[0]

    def publish(self):
        self.api.reset_mock()
        n.dispatch(self.db,7,self.api,self.target,self.slot())

    def test_repeat(self):
        self.decide()
        self.decide()
        self.assertEqual(n.used(self.db),0)
        self.assertEqual(self.api.call_count,1)
        self.assertEqual(self.api.call_args.args[0],"editMessageReplyMarkup")
        slot = self.slot()
        n.dispatch(self.db,7,self.api,self.target,slot-1)
        self.publish()
        n.dispatch(self.db,7,self.api,self.target,slot+1)
        self.assertEqual([x.args[0] for x in self.api.call_args_list],["sendMessage","editMessageReplyMarkup"])
        self.assertEqual(self.db.execute("SELECT state FROM news").fetchone()[0],"sent")

    def test_no(self):
        self.q["data"]="news:no:abcd"
        self.decide()
        self.assertEqual(self.api.call_args.args[0],"editMessageReplyMarkup")
        self.assertEqual(n.used(self.db),0)

    def test_fail_closed(self):
        self.decide()
        slot = self.slot()
        self.api.side_effect=[TimeoutError(),None,None]
        self.publish()
        n.dispatch(self.db,7,self.api,self.target,slot+10)
        self.assertEqual(self.api.call_count,3)

    def test_limit(self):
        now=dt.datetime(2026,12,31,8,tzinfo=n.MSK)
        for i in range(5):
            self.db.execute("INSERT INTO news(code,sent_day) VALUES(?,?)",(str(i),"2026-12-31"))
        self.assertEqual(n.next_slot(self.db,now.timestamp()), (now+dt.timedelta(hours=25)).timestamp())

    def test_slots(self):
        now=dt.datetime(2026,12,31,18,30,tzinfo=n.MSK)
        first=n.next_slot(self.db,now.timestamp())
        self.assertEqual(n.slot_label(first),"🕒 31.12 в 21:00 МСК")
        self.db.execute("INSERT INTO schedule VALUES('test',?,'body',NULL)",(first,))
        self.assertEqual(n.slot_label(n.next_slot(self.db,now.timestamp())),"🕒 01.01 в 09:00 МСК")

    def test_cancel_slot(self):
        self.decide()
        self.q["data"]="news:undo:"+str(self.slot())
        self.decide()
        self.assertEqual(self.db.execute("SELECT state FROM news").fetchone()[0],"review")
        self.assertEqual(self.db.execute("SELECT count(*) FROM schedule").fetchone()[0],0)

    def test_late(self):
        self.decide()
        slot=self.slot()
        n.dispatch(self.db,7,self.api,self.target,slot+301)
        self.assertGreater(self.slot(),slot+301)
        self.assertTrue(all(c.args[0]=="editMessageReplyMarkup" for c in self.api.call_args_list))

    def test_dedup(self):
        self.assertEqual(n.ingest(self.db,dict(self.row,shortCode="efgh")),0)

    def test_paid(self):
        with patch.object(n,"apify",side_effect=[{"data":{"plan":{"monthlyBasePriceUsd":5}}},{"data":{}}]):
            self.assertEqual(n.collect({}, self.db),"free_limit")

    def test_collection_counts(self):
        plan={"data":{"plan":{"monthlyBasePriceUsd":0,"monthlyUsageCreditsUsd":5}}}
        limits={"data":{"current":{"monthlyUsageUsd":1},"limits":{"maxMonthlyUsageUsd":5}}}
        rows=[{"error":"no_items"},self.row,dict(self.row,shortCode='newid',caption='Просто привет'),dict(self.row,shortCode='added',caption='В следующем патче изменят баланс снаряжения')]
        with patch.object(n,'apify',side_effect=[plan,limits,rows]) as api:
            status=n.collect({"sources":list(range(20))},self.db)
            self.assertEqual(api.call_args.kwargs['json']['resultsLimit'],2)
            self.assertEqual(status,'received=4 selected=1 empty=1 duplicate=1 invalid=0 filtered=1')

    def test_ig_only(self):
        with self.db:
            for i in range(8):
                self.db.execute("INSERT INTO news(code,title,created,photo) VALUES(?,?,?,?)",("TG_example_42" if i==7 else f"post{i}","Новости об игре",n.time.time(),""))
        self.api.side_effect=[dict(message_id=i) for i in range(10,17)]
        with patch.object(n.time,'sleep'),patch.object(n,'collect') as collect:
            for _ in range(2):
                n.instagram_batch(self.db,7,self.api,dict(channel=self.target))
            collect.assert_not_called()
        self.assertEqual(self.api.call_count,7)
        self.assertEqual(self.db.execute("SELECT code FROM news WHERE state='ready'").fetchall(),[('TG_example_42',)])

    def test_ig_refresh(self):
        plan={"data":{"plan":{"monthlyBasePriceUsd":0,"monthlyUsageCreditsUsd":5}}}
        limits={"data":{"current":{"monthlyUsageUsd":1},"limits":{"maxMonthlyUsageUsd":5}}}
        with patch.object(n,"apify",side_effect=[plan,limits,[],plan,limits]) as api:
            n.instagram_batch(self.db,7,self.api,dict(channel=self.target,sources=[]))
            self.assertEqual(n.collect({},self.db,extra=True),"recent")
            self.assertEqual(api.call_count,5)
            self.assertFalse(self.db.execute("SELECT * FROM runs").fetchall())
        limits["data"]["current"]["monthlyUsageUsd"]=4.95
        with patch.object(n,"apify",side_effect=[plan,limits]):
            self.assertEqual(n.collect({},self.db,extra=True),"free_limit")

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
            self.q["message"]["photo"] = [{"file_id":"pic"}]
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
        self.publish()

        sent = self.api.call_args_list[-2]
        self.assertEqual(sent.args[0], "sendPhoto")
        self.assertEqual(sent.kwargs["json"]["caption"], "Новый облик")

    def test_original_photo(self):
        self.q["message"]["photo"] = [{"file_id":"pic"}]
        self.decide()
        self.publish()
        sent = self.api.call_args_list[0].kwargs["json"]
        self.assertEqual(sent["caption"], "⚡ Mobile Legends\n\n" + self.row["caption"])
        self.assertEqual(sent["photo"], "pic")

    def test_text(self):

        self.prompt()
        self.reply("Правка")
        self.assertEqual(self.api.call_args_list[0].args[0],"editMessageText")
        self.assertEqual(n.used(self.db),0)

        self.q["data"]="news:yes:abcd:99"
        self.decide()
        self.publish()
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



    def gallery(self, count=3):
        with self.db:
            self.db.execute("INSERT INTO gallery VALUES(?,?,?)",
                ("abcd", n.json.dumps([f"photo{i}" for i in range(count)]), (1<<count)-1))

    def click(self, row, col):
        rev=self.db.execute("SELECT version FROM edits WHERE post=8").fetchone()
        kb=n.buttons(self.db,"abcd",rev[0] if rev else 0)
        self.q["data"]=kb["inline_keyboard"][row][col]["callback_data"]
        return self.decide()

    def test_album(self):
        self.gallery()
        self.click(0,2)
        self.assertIn("Проверь", n.decide(self.db,dict(self.q,data="news:yes:abcd"),7,self.api,self.target))
        self.prompt()
        self.reply("Правка")
        self.click(-1,0)
        self.publish()
        sent=self.api.call_args_list[0]
        self.assertEqual(sent.args[0],"sendMediaGroup")
        self.assertEqual(sent.kwargs["json"]["media"],[
            {"type":"photo","media":"photo0","caption":"Правка"},
            {"type":"photo","media":"photo1"}])

    def test_restore(self):
        self.gallery(2)
        self.click(0,0)
        self.click(0,1)
        self.click(0,1)
        self.click(-1,0)
        self.publish()
        sent=self.api.call_args_list[0]
        self.assertEqual(sent.args[0],"sendPhoto")
        self.assertEqual(sent.kwargs["json"]["photo"],"photo1")

    def test_remove_all(self):
        self.gallery(1)
        self.click(0,0)
        self.click(-1,0)
        self.publish()
        self.assertEqual(self.api.call_args_list[0].args[0],"sendMessage")

    def test_album_preview(self):
        urls=["https://site.cdninstagram.com/"+str(i) for i in range(3)]
        self.assertEqual(n.image_urls(dict(images=urls+urls+["https://bad.org/img"])),urls)
        self.api.return_value=[{"photo":[{"file_id":str(i)}]} for i in range(3)]
        with patch.object(n,"fetch_picture",return_value=(b"img","")):
            self.assertEqual(n.preview_pictures(urls,7,self.api),["0","1","2"])
        self.assertEqual(self.api.call_args.kwargs["data"]["chat_id"],7)

    def test_labels(self):
        bottom,boxes=n.mark_regions([("MLDATE",953,497,123,21),("MLDATE",765,944,107,18)],1408,1760)
        self.assertEqual(len(boxes),2)
        self.assertEqual(bottom,1760)
        bottom,boxes=n.mark_regions([("OTEP",741,549,52,16),("GAMING",800,549,90,16),
            ("STAY",96,1543,50,18),("CONNECTED",151,1543,137,18)],1600,1600)
        self.assertEqual(len(boxes),1)
        self.assertLess(bottom,1543)
        self.assertEqual(n.mark_regions([("EVENT",1,2,70,20),("SHOP",80,2,50,20)],1600,1600),(1600,[]))

    def test_existing(self):
        with self.db:
            self.db.execute("UPDATE news SET photo='https://old.cdninstagram.com/photo'")
        self.api.return_value={"photo":[{"file_id":"previous"}]}
        n.upgrade_buttons(self.db,7,self.api,self.target)
        self.assertEqual(n.gallery(self.db,"abcd"),(["previous"],1))
        self.q["message"]["photo"]=[{"file_id":"previous"}]
        self.click(0,0)
        self.click(-1,0)
        self.publish()
        self.assertEqual(self.api.call_args_list[0].args[0],"sendMessage")


    def test_white_panel(self):
        import numpy as np
        gray=np.full((1000,900),255,dtype=np.uint8)
        self.assertIsNone(n.panel_start(gray))
        gray[:500]=40
        gray[30:470,200:500]=142
        self.assertIsNone(n.panel_start(gray))
        for y in range(520,950,90):
            gray[y:y+30,30:860:3]=0
        self.assertEqual(n.panel_start(gray),500)

    def test_drop_promo(self):
        with patch.object(n,"translate",return_value="Новый облик появится 21 декабря") as tr:
            n.russian_panel("Skin baru 21 Desember. Follow us! Link di bio.")
            tr.assert_called_once_with("Skin baru 21 Desember.")
        with patch.object(n,"translate",return_value="Новый облик появится 25 декабря"):
            with self.assertRaises(ValueError):
                n.russian_panel("Skin baru 21 Desember.")
        with self.assertRaises(ValueError):
            n.russian_panel("Giveaway! Follow us!")

    def test_preview_caption(self):
        self.db.execute("""UPDATE news SET state='ready',text=NULL,msg=NULL,
              photo='["https://a.cdninstagram.com/p"]'""")
        self.db.commit()
        def album(urls,owner,api,descriptions):
            descriptions.append("Подтверждённое обновление игры")
            return ["pic"]
        with patch.object(n,"preview_pictures",side_effect=album),patch.object(n.time,"sleep"):
            n.previews(self.db,7,self.api,self.target)
        self.assertIn("Подтверждённое обновление",self.api.call_args.kwargs["json"]["text"])
        self.decide()
        self.publish()
        caption=self.api.call_args_list[0].kwargs["json"]["caption"]
        self.assertIn("Подтверждённое обновление",caption)
        self.assertNotIn("instagram",caption)

    def test_ocr_fallback(self):
        r=Mock(status_code=200,headers={"Content-Type":"image/jpeg"})
        r.raw.read.return_value=b'original'
        with patch.object(n.requests,"get") as get, patch.object(n,"adapt_panel",side_effect=ValueError):
            get.return_value.__enter__.return_value=r
            self.assertEqual(n.fetch_picture("test",[])[0],b"original")

    def test_promoted_sale(self):
        row=dict(self.row,shortCode="pass1",caption="End Season Sale! Link di bio.",
                 displayUrl="https://a.cdninstagram.com/sale")
        def panel(url,descriptions):
            descriptions.append("Распродажа в конце сезона")
        with patch.object(n,"fetch_picture",side_effect=panel):
            self.assertEqual(n.ingest(self.db,row),1)
        title=self.db.execute("SELECT title FROM news WHERE code='pass1'").fetchone()[0]
        self.assertEqual(title,"Распродажа в конце сезона")

    def test_exact_copy_format(self):
        body=next(iter(n.REVIEWED.values()))
        fields=n.formatting(body,True)["caption_entities"]
        struck=[body.encode("utf-16-le")[2*f["offset"]:2*(f["offset"]+f["length"])].decode("utf-16-le")
                for f in fields if f["type"]=="strikethrough"]
        self.assertEqual(struck,["599","899"])
        self.assertFalse(n.formatting(body+" другой текст"))

    def test_unrelated_sale(self):
        self.assertEqual(n.russian_panel("Распродажа в конце сезона. Link di bio!"),
                         "Распродажа в конце сезона.")

class PublicFeed(unittest.TestCase):
    def test_text_news(self):
        def rows(body):
            html=f"""<title>𝗠𝗟𝗕𝗕</title><div class="tgme_widget_message" data-post="infomlbb/33">
            <time datetime="2026-03-01T10:00:00+00:00"></time>
            <div class="tgme_widget_message_text">{body}</div></div>"""
            return n.parse_feed("infomlbb",html.encode())[0]
        title="На тестовом сервере вышел патч с изменениями баланса героев и новым обликом."
        self.assertEqual(rows(title)[0]["images"],[])
        self.assertFalse(rows(title+" Промокод"))
        self.assertFalse(rows(title+' <a href="https://t.me/shop">Купить</a>'))
        self.assertEqual(rows(title+' <a href="https://t.me/TelegCombine_bot/joinDraw?s">Новогодний розыгрыш на 30.000</a> 💎')[0]["caption"],title)

    def test_preview(self):
        self.assertTrue(n.TG_NAME.fullmatch("mlbb"))
        self.assertFalse(n.TG_NAME.fullmatch("mlbb/../other"))
        html=b"""<title>MLBB</title><div class="tgme_widget_message" data-post="NewsMLBB/212">
        <time datetime="2026-03-01T10:00:00+00:00"></time>
        <div class="tgme_widget_message_text">New hero in patch <a href="https://t.me/OtherMLBB">MLBB</a></div>
        <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn4.telesco.pe/file/abc.jpg')"></a>
        </div>"""
        rows,others=n.parse_feed('newsmlbb',html)
        self.assertEqual(others,{'othermlbb'})
        self.assertEqual(n.origin_url(rows[0]['shortCode']),'https://t.me/newsmlbb/212')
        self.assertEqual(n.image_urls(rows[0]),['https://cdn4.telesco.pe/file/abc.jpg'])
        for bad in (b'redeem code',b'promocode',b'#ad','Промокоды'.encode()):
            self.assertFalse(n.parse_feed('newsmlbb',html.replace(b'New hero',bad))[0])
        self.assertFalse(n.parse_feed('newsmlbb',html.replace(b'cdn4.telesco.pe',b'cdn4.telesco.pe.fake'))[0])

    def test_queue_without_source(self):
        with patch.object(n,'DB',':memory:'):
            db=n.connect()
        code='TG_newsmlbb_212'
        title='Обновление героя в новом патче'
        body=n.render(title,code)
        db.execute("INSERT INTO news(code,title,created,state,msg,text,target) VALUES(?,?,?,'review',8,?,?)",
                   (code,title,n.time.time(),body,'@channel'))
        db.commit()
        q={'from':{'id':7},'message':{'chat':{'id':7},'message_id':8},'data':'news:yes:'+code}
        n.decide(db,q,7,Mock(),'@channel')
        self.assertEqual(db.execute('SELECT body FROM schedule').fetchone()[0],'⚡ Mobile Legends\n\n'+title)
        db.close()


class NewsVideo(unittest.TestCase):
    def setUp(self):
        with patch.object(n, "DB", ":memory:"):
            self.db = n.connect()
        self.row = dict(timestamp=dt.datetime.now(dt.timezone.utc).isoformat(),
                        shortCode="clip1",caption="Обзор механики",type="Video",
                        videoUrl="https://a.cdninstagram.com/movie.mp4?sig=example")

    def test_video_queue(self):
        self.assertEqual(n.ingest(self.db,self.row),1)
        api = Mock()
        msg = dict(message_id=7,chat=dict(id=9),video=dict(file_id="telegram-id"))
        with patch.object(n,"preview_video",return_value=msg), patch.object(n.time,"sleep"):
            self.assertEqual(n.previews(self.db,9,api,"@channel",instagram=True),1)
        self.assertFalse(self.db.execute("SELECT * FROM schedule").fetchone())
        n.decide(self.db,{"message":msg,"from":{"id":9},"data":"news:yes:clip1"},9,api,"@channel")
        slot, = self.db.execute("SELECT slot FROM schedule").fetchone()
        n.dispatch(self.db,9,api,"@channel",slot)
        sent = [c.kwargs["json"] for c in api.call_args_list if c.args[0]=="sendVideo"]
        self.assertEqual([x["video"] for x in sent],["telegram-id"])
        self.assertNotIn("Источник",sent[0]["caption"])

    def test_invalid_origin(self):
        self.assertEqual(n.ingest(self.db,dict(self.row,videoUrl="https://a.fbcdn.net@evil.test/a")),0)

    def test_missing_media(self):
        n.ingest(self.db,self.row)
        api = Mock()
        with patch.object(n,"preview_video",side_effect=ValueError):
            self.assertEqual(n.previews(self.db,9,api,"@channel"),0)
        api.assert_not_called()

class WildCard(unittest.TestCase):
    def test_owner_and_links(self):
        api=Mock()
        msg={"text":"/m8","from":{"id":7},"chat":{"id":7}}
        self.assertFalse(n.handle({"message":msg},8,api))
        api.assert_not_called()
        self.assertTrue(n.handle({"message":msg},7,api))
        self.assertEqual(api.call_args.kwargs["json"]["text"].count("№"),23)

    def test_photo(self):
        with patch.object(n,"DB",":memory:"):
            db=n.connect()
        self.addCleanup(db.close)
        api=Mock(return_value={"message_id":15})
        msg=dict(photo=[dict(file_id="photo")],caption="/mvp 23 4 Test | Hero | 8/2/5")
        n.m8_draft(db,msg,7,api,"channel")
        self.assertEqual(api.call_args.args[0],"sendMessage")
        msg["caption"]=msg["caption"].replace("23 4","23 1")
        n.m8_draft(db,msg,7,api,"channel")
        self.assertEqual(api.call_args.args[0],"sendPhoto")
        n.m8_draft(db,msg,7,api,"channel")
        self.assertEqual(api.call_args.args[0],"sendMessage")
        self.assertFalse(db.execute("select * from schedule").fetchall())
        q={"from":{"id":7},"message":{"chat":{"id":7},"message_id":15,"photo":msg["photo"]},"data":"news:yes:M8_23_1"}
        n.decide(db,q,7,api,"channel")
        body,fid=db.execute("select body,file_id from schedule").fetchone()
        self.assertEqual(fid,"photo")
        self.assertNotIn("youtu",body)
