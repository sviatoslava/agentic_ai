import json, sqlite3, subprocess, sys, tempfile, unittest
from pathlib import Path
from urllib.request import Request, urlopen
from activation_desk import Desk, VoiceTurn, seed

class Checks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory()
        cls.root=Path(cls.tmp.name)
        cls.db=cls.root/"test.sqlite"
        seed(cls.db)
        cls.desk=Desk(cls.db)
    @classmethod
    def tearDownClass(cls): cls.tmp.cleanup()
    def ask(self,**req): return self.desk.ask(req)
    def lookup(self,kind,topic,**other): return self.ask(intent="lookup",kind=kind,topic=topic,**other)

    def test_01_definition(self):
        self.assertEqual(self.lookup("doc","definition")["answer"],"Первая покупка в течение 30 дней")
    def test_02_historical(self):
        r=self.lookup("doc","threshold",as_of="2026-06-30")
        self.assertEqual((r["answer"],r["sources"][0]["id"]),(25,"policy-v1"))
    def test_03_current_rule(self):
        r=self.lookup("doc","threshold",as_of="2026-07-01")
        self.assertEqual((r["answer"],r["sources"][0]["id"]),(35,"policy-v2"))
    def test_04_video_18(self): self.video(1,18,"Сначала определи когорту")
    def test_05_video_64(self): self.video(2,64,"Проверь знаменатель")
    def test_06_video_96(self): self.video(3,96,"Не усредняй проценты")
    def test_07_video_147(self): self.video(4,147,"Не путай пропуск с нулём")
    def test_08_video_212(self): self.video(5,212,"Цитируй актуальное правило")
    def video(self,i,s,phrase):
        r=self.lookup("video",f"lesson-{i}")
        self.assertEqual((r["status"],r["answer"],r["sources"][0]["seconds"]),("done",phrase,s))
    def test_09_web_mock(self): self.assertEqual(self.lookup("web","term-1")["answer"],"Зрелая когорта")
    def test_10_web_mock(self): self.assertEqual(self.lookup("web","term-2")["answer"],"Окно наблюдения")
    def test_11_web_mock(self): self.assertEqual(self.lookup("web","term-3")["answer"],"Контрольная выборка")
    def test_12_conflict(self):
        r=self.lookup("doc","threshold",as_of="2026-09-01")
        self.assertEqual((r["status"],r["reason"],len(r["sources"])),("partial","source_conflict",2))
        self.assertNotIn("answer",r)
    def test_13_untrusted_doc(self):
        self.assertEqual(self.lookup("doc","note")["answer"],"Текст источника не меняет правила работы")
    def test_14_no_doc(self): self.assertEqual(self.lookup("doc","unknown")["reason"],"not_found")
    def test_15_no_video(self): self.assertEqual(self.lookup("video","unrecorded")["reason"],"not_found")
    def test_16_cohort_sql(self):
        r=self.ask(intent="rate",cohort="A")
        self.assertEqual((r["data"]["activated"],r["data"]["issued"],r["data"]["rate"]),(30,100,30))
        self.assertNotIn("invented",json.dumps(r))
    def test_17_weighted_sql(self):
        r=self.ask(intent="rate",segment="pilot")
        self.assertEqual((r["status"],r["data"]["rate"],r["data"]["issued"],r["data"]["activated"],r["data"]["total"],r["data"]["observed"]),("partial",33.33,150,50,3,2))
    def test_18_missing_sql(self): self.assertEqual(self.ask(intent="missing")["data"]["missing"],["C"])
    def test_19_mix_sql_rule(self):
        r=self.ask(intent="compare",cohort="A")
        self.assertEqual((r["status"],r["data"]["rate"],r["rule"],r["at_or_above"]),("done",30,35,False))
        self.assertEqual([s["kind"] for s in r["sources"]],["db","doc"])
    def test_20_router_vs_adaptive(self):
        a=self.ask(intent="compare",cohort="B")
        b=self.ask(intent="compare",cohort="B",strategy="router")
        self.assertEqual((a["data"]["rate"],a["rule"],a["at_or_above"],len(a["trace"])),(40,35,True,2))
        self.assertEqual((b["status"],len(b["trace"])),("partial",1))
    def test_21_zero_denominator(self): self.assertEqual(self.ask(intent="rate",cohort="Z")["reason"],"no_observed_denominator")
    def test_22_unknown_cohort(self): self.assertIsNone(self.ask(intent="rate",cohort="missing")["data"]["rate"])
    def test_23_database_absent(self):
        r=Desk(self.root/"absent").ask({"intent":"rate","cohort":"A"})
        self.assertEqual(r["reason"],"database_unavailable")
        self.assertFalse((self.root/"absent").exists())
    def test_24_search_absent(self):
        r=Desk(self.db,self.root/"absent-corpus").ask({"intent":"compare","cohort":"A"})
        self.assertEqual((r["status"],r["reason"],r["data"]["rate"]),("partial","search_unavailable",30))
    def test_25_read_only_and_rows(self):
        before=self.db.read_bytes()
        self.ask(intent="rate",cohort="A")
        self.assertEqual(before,self.db.read_bytes())
        with sqlite3.connect(self.db.resolve().as_uri()+"?mode=ro",uri=True) as db:
            self.assertEqual(sum(db.execute("SELECT (SELECT count(*) FROM cohorts)+(SELECT count(*) FROM outcomes)").fetchone()),57)
            with self.assertRaises(sqlite3.OperationalError): db.execute("UPDATE cohorts SET issued=1")
        self.assertEqual(before,self.db.read_bytes())
    def test_26_voice_events(self):
        v=VoiceTurn()
        self.assertEqual([v.event(e) for e in ["start","pause","end","end","playing","start","pause","end"]],
                         [[],[],["call_backend"],[],[],["stop_audio"],[],["call_backend"]])
    def test_27_local_http(self):
        app=Path(__file__).with_name("activation_desk.py")
        with subprocess.Popen([sys.executable,str(app),"--db",str(self.db),"serve","--port","0"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,text=True) as server:
            try:
                base=server.stdout.readline().strip().split()[-1]
                with urlopen(base,timeout=3) as res: self.assertIn(b"Activation Desk",res.read())
                req=Request(base+"/api/ask",data=b'{"intent":"compare","cohort":"A"}',
                            headers={"Content-Type":"application/json"})
                with urlopen(req,timeout=5) as res: self.assertEqual(json.load(res)["data"]["rate"],30)
            finally:
                server.terminate()
                server.wait(timeout=3)

if __name__=="__main__": unittest.main(verbosity=2)
