"""
Faz 7.5 - Ajan Kontrol Merkezi uçları, günde 1 kez tarama, LLM devre kesicisi ve arama gürültüsü süzgeci.

Çalıştırma: python -m unittest tests.test_agent_control_center -v
"""

import asyncio
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

# Test, .env içindeki gerçek veritabanı adresine asla bağlanmasın (main import'u tablo oluşturur)
os.environ["SQLALCHEMY_DATABASE_URL"] = "sqlite://"
os.environ.setdefault("WEB_EVIDENCE_OFFLINE", "1")
os.environ.setdefault("WEB_EVIDENCE_NO_DELAY", "1")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateTable

import models
from api.deps import get_current_user
from config.settings import Settings
from database import Base, get_db
from main import app
from services import agent_learning as al
from services import market_price_agent as mpa
from services import web_evidence as we
from services.llm_extractor import GeminiServiceError, all_models_overloaded, generate_gemini_text_with_fallback
from services.pricing_engine import PricingAgentEngine
from services.scheduler import LAST_AUTO_SCAN_KEY, PRICE_SCAN_JOB_ID, AgentSchedulerManager

BASE = "/api/admin/agents"


class Http503(Exception):
    code = 503


class Http504(Exception):
    code = 504


class DbTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = self.SessionLocal()
        self.addCleanup(self.db.close)
        self.admin = models.User(username="patron", hashed_password="x", role="admin", is_active=True)
        self.staff = models.User(username="usta", hashed_password="x", role="mechanic", is_active=True)
        self.db.add_all([self.admin, self.staff])
        self.db.commit()
        app.dependency_overrides[get_db] = lambda: self.db
        self.addCleanup(app.dependency_overrides.clear)
        self.client = TestClient(app)
        for target in ("services.scheduler.send_telegram_message", "services.pricing_engine.send_telegram_message"):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        mpa.reset_runtime_state()
        self.addCleanup(mpa.reset_runtime_state)

    def login(self, user):
        app.dependency_overrides[get_current_user] = lambda: user

    def add(self, *rows):
        self.db.add_all(rows)
        self.db.commit()
        return rows[0]

    def part(self, name="Rot Mili", **kw):
        kw.setdefault("buy_price", Decimal("100"))
        kw.setdefault("sell_price", Decimal("150"))
        return self.add(models.SparePart(name=name, **kw))

    def domain(self, name="bloklu.com", **kw):
        values = dict(total_attempts=10, valid_price_count=2, zero_or_empty_count=3, bot_block_count=5, approved_count=1,
                      rejected_count=4, reliability_score=Decimal("20"),
                      cooldown_until=datetime.now(timezone.utc) + timedelta(hours=5))
        return self.add(models.DomainReliability(domain=name, **{**values, **kw}))


class TestDailySchedule(DbTestCase):
    def manager(self):
        m = AgentSchedulerManager()
        with patch.object(m.scheduler, "start"):
            m.start()
        return m

    def test_price_scan_registered_once_at_noon_istanbul(self):
        jobs = self.manager().scheduler.get_jobs()
        scans = [j for j in jobs if j.id == PRICE_SCAN_JOB_ID]
        self.assertEqual(len(scans), 1)
        self.assertEqual(len(jobs), 2)  # + haftalık rapor
        trigger = scans[0].trigger
        self.assertEqual(datetime.now(trigger.timezone).utcoffset(), timedelta(hours=3))
        # Konteyner UTC olsa da bir gün içinde tek tetikleme: 09:00 UTC = 12:00 TSİ
        now, fired = datetime(2026, 12, 29, 21, 0, tzinfo=timezone.utc), []
        for _ in range(3):
            now = trigger.get_next_fire_time(None, now)
            fired.append(now.astimezone(timezone.utc))
            now += timedelta(seconds=1)
        self.assertEqual(fired, [datetime(2026, 12, d, 9, 0, tzinfo=timezone.utc) for d in (30, 31)]
                         + [datetime(2027, 1, 1, 9, 0, tzinfo=timezone.utc)])

    def test_old_env_value_cannot_restore_second_scan(self):
        self.assertEqual((Settings.SCHEDULER_CRON_HOURS, Settings.SCHEDULER_CRON_MINUTE), ("12", "0"))
        with open(os.path.join(BACKEND_DIR, "config", "settings.py"), encoding="utf-8") as f:
            self.assertNotIn('getenv("SCHEDULER_CRON', f.read())

    def test_restart_same_day_does_not_scan_again(self):
        with patch("services.scheduler.SessionLocal", side_effect=self.SessionLocal):
            for _ in range(2):  # her tur yeni konteyner
                m = AgentSchedulerManager()
                m.execute_agent_job = AsyncMock()
                asyncio.run(m.run_daily_scan())
                first = getattr(self, "_first", None) or m.execute_agent_job.await_count
                self._first = first
            self.assertEqual((first, m.execute_agent_job.await_count), (1, 0))
            # Ertesi gün yeniden çalışır
            row = self.db.query(models.AppSetting).filter_by(key=LAST_AUTO_SCAN_KEY).one()
            row.value = "2020-01-01"
            self.db.commit()
            asyncio.run(m.run_daily_scan())
            self.assertEqual(m.execute_agent_job.await_count, 1)

    def test_running_manual_scan_does_not_consume_the_day(self):
        m = AgentSchedulerManager()
        m.is_running_task = True
        with patch("services.scheduler.SessionLocal", side_effect=self.SessionLocal):
            asyncio.run(m.run_daily_scan())
        self.assertEqual(self.db.query(models.AppSetting).count(), 0)

    def test_crash_text_is_not_leaked(self):
        m = AgentSchedulerManager()
        with patch("services.scheduler.SessionLocal", side_effect=self.SessionLocal), \
                patch("services.scheduler.pricing_engine.run_full_scan_cycle",
                      new=AsyncMock(side_effect=RuntimeError("postgresql://u:GIZLI@db"))), \
                patch("services.scheduler.send_telegram_message") as sent, \
                self.assertLogs("onpar_scheduler", level="ERROR") as logs:
            asyncio.run(m.execute_agent_job())
        self.assertNotIn("GIZLI", "".join(logs.output) + str(sent.call_args_list))


class TestLlmCircuitBreaker(unittest.TestCase):
    def setUp(self):
        mpa.reset_runtime_state()
        self.addCleanup(mpa.reset_runtime_state)
        env = patch.dict(os.environ, {"WEB_EVIDENCE_OFFLINE": "0", "PRICE_AGENT_DDGS": "0"})
        env.start()
        self.addCleanup(env.stop)

    def client(self, errors):
        calls = []

        def generate_content(model, contents, **kw):
            calls.append(model)
            exc = errors[(len(calls) - 1) % len(errors)]
            raise exc

        fake = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        patcher = patch("services.llm_extractor.create_configured_gemini_client", return_value=fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def research(self, oem, **kw):
        return mpa.research_prices(oem, "TEKNOROT", "ROT MİLİ ÖN", api_key="GIZLIANAHTAR", use_cache=False,
                                   fetch=lambda u: (404, ""), search_fn=lambda q: [], optional_search_fn=lambda q: [], **kw)

    def test_overloaded_models_are_tried_once_per_scan(self):
        calls = self.client([Http503("503 UNAVAILABLE"), Http504("504 DEADLINE_EXCEEDED")])
        first = self.research("1341021080")
        used = len(calls)
        self.assertLessEqual(used, 4)
        second = self.research("9999921080")
        self.assertEqual(len(calls), used)  # ikinci üründe hiç beklenmedi
        for res in (first, second):
            self.assertTrue(res["llm_unavailable"])
            self.assertEqual(res["reason_code"], "LLM_UNAVAILABLE")
        self.assertNotIn("GIZLIANAHTAR", json.dumps([first, second]))

    def test_judge_overload_falls_back_to_heuristic(self):
        calls = self.client([Http503("503 UNAVAILABLE")])

        def g(api_key, prompt, tag):
            return [{"url": "https://a.example/1", "price": 500, "title": "Teknorot 1341021080 rot mili"}], [{"url": "u"}], "m"

        with patch.dict(os.environ, {"GEMINI_RETRY_BASE_DELAY_SECONDS": "0"}):
            res = self.research("1341021080", grounding_fn=g)
            used = len(calls)
            self.research("1341021080", grounding_fn=g)
        self.assertEqual(len(calls), used)
        self.assertEqual((res["judge_mode"], res["match_type"], res["llm_unavailable"]), ("HEURISTIC", "EXACT", True))

    def test_circuit_closes_after_cooldown(self):
        mpa.llm_breaker.failure("gemini")
        self.assertTrue(mpa.llm_circuit_open())
        with patch("services.web_evidence.time.monotonic", return_value=we.time.monotonic() + mpa.LLM_COOLDOWN_SEC + 1):
            self.assertFalse(mpa.llm_circuit_open())
            self.assertTrue(mpa.llm_breaker.allow("gemini"))

    def test_other_errors_do_not_open_circuit(self):
        self.client([Http503("503"), ValueError("bozuk yanıt")])
        self.assertFalse(self.research("1341021080")["llm_unavailable"])
        self.assertFalse(all_models_overloaded([]))
        self.assertFalse(all_models_overloaded([404]))
        self.assertFalse(all_models_overloaded([503, 429]))
        self.assertTrue(all_models_overloaded([404, 503, 504]))

    def test_text_fallback_marks_overload(self):
        self.client([Http503("503 UNAVAILABLE")])
        with self.assertRaises(GeminiServiceError) as ctx:
            generate_gemini_text_with_fallback("k", "p", max_retries_per_model=1)
        self.assertTrue(ctx.exception.overloaded)


class TestSearchNoise(unittest.TestCase):
    CTX = {"part_name": "ROT MİLİ ON", "brand": "TEKNOROT", "oem_code": "1341021080", "mpn": None, "barcode": None}

    def setUp(self):
        mpa.reset_runtime_state()

    def reason(self, title, url="https://www.trendyol.com/x", by_name=False, ctx=None):
        return mpa.noise_reason(ctx or self.CTX, {"title": title, "url": url}, by_name)

    def test_turkish_upper_case_part_type(self):
        self.assertEqual(mpa.base_part_type("ROT MİLİ ON", "TEKNOROT"), "rot mili")

    def test_name_step_quotes_confusable_type(self):
        steps = mpa.build_query_ladder("1341021080", None, "TEKNOROT", "rot mili", part_name="ROT MİLİ ON", vehicle="Fiat")
        self.assertEqual(steps[-1]["query"], 'TEKNOROT "ROT MİLİ" ON Fiat')

    def test_other_part_type_is_dropped_unless_code_matches(self):
        self.assertIn("rotil", self.reason("Teknorot Alt Rotil Sağ"))
        self.assertIn("rot başı", self.reason("Teknorot Rot Başı"))
        self.assertIsNone(self.reason("Teknorot Rot Mili Ön"))
        self.assertIsNone(self.reason("Teknorot Alt Rotil 134 102 10 80"))
        self.assertIsNone(self.reason("Rot Başı + Rot Mili Takımı"))
        self.assertIsNone(self.reason("Fiat Albea ön takım"))

    def test_name_search_requires_part_word(self):
        self.assertIsNotNone(self.reason("Teknorot anahtarlık", by_name=True))
        self.assertIsNone(self.reason("Teknorot anahtarlık"))

    def test_off_sector_domains(self):
        ctx = {"part_name": "Motor Takozu", "brand": "UCEL", "oem_code": "31227"}
        self.assertEqual(self.reason("Ücel takoz", "https://www.ucelelektrik.com.tr/p", ctx=ctx), "Sektör dışı site")
        self.assertIsNone(self.reason("Ücel 31227 takoz", "https://www.ucelelektrik.com.tr/p", ctx=ctx))
        for ok in ("otoelektrikci.com", "yedekparcaelektrik.com", "ucelotomotiv.com", "trendyol.com"):
            self.assertFalse(mpa.is_off_sector(f"https://{ok}/x"), ok)

    def test_853_scenario_noise_never_reaches_judge(self):
        rows = [{"url": f"https://www.trendyol.com/{i}", "price": 300 + i, "title": f"Teknorot Alt Rotil {i}"} for i in range(60)]
        rows.append({"url": "https://a.example/1", "price": 400, "title": "Teknorot 1341021080 Rot Mili"})
        judged = []

        def judge(ctx, cands):
            judged.extend(c["title"] for c in cands)
            return None

        res = mpa.research_prices("1341021080", "TEKNOROT", "ROT MİLİ ON", api_key="", use_cache=False,
                                  fetch=lambda u: (404, ""), search_fn=lambda q: [], optional_search_fn=lambda q: [],
                                  grounding_fn=lambda k, p, t: (rows, [{"url": "u"}], "m"), judge_fn=judge, buy_price=350)
        self.assertEqual(judged, ["Teknorot 1341021080 Rot Mili"])
        self.assertEqual((res["match_type"], res["median"]), ("EXACT", 400))
        self.assertEqual(res["ladder"][0]["noise_filtered"], 60)
        self.assertTrue(res["rejected_samples"])

    def test_uncoded_listings_are_capped(self):
        offers = [{"title": f"Rot Mili {i}"} for i in range(50)] + [{"title": "1341021080"}]
        kept = mpa._limit_uncoded(self.CTX, offers)
        self.assertEqual(len(kept), mpa.MAX_UNCODED_PER_STEP + 1)
        self.assertEqual(kept[-1]["title"], "1341021080")

    def test_anchor_limits_unchanged(self):
        self.assertEqual((mpa.ANCHOR_LOW, mpa.ANCHOR_HIGH), (0.70, 3.50))
        kept, out = mpa.apply_buy_price_anchor([{"price": 69}, {"price": 70}, {"price": 350}, {"price": 351}], 100)
        self.assertEqual(([o["price"] for o in kept], [o["price"] for o in out]), ([70, 350], [69, 351]))

    def test_ddgs_single_retry_and_spacing(self):
        env = {"WEB_EVIDENCE_OFFLINE": "0", "WEB_EVIDENCE_NO_DELAY": "0", "PRICE_AGENT_DDGS": "1"}
        hit = [{"url": "https://a.example"}]
        with patch.dict(os.environ, env), patch.object(we, "DDGS", object()), patch.object(we.time, "sleep") as sleep:
            with patch.object(we, "ddgs_search", side_effect=[[], hit]) as s:
                self.assertEqual(we.patient_ddgs_search("x"), hit)
                self.assertEqual(s.call_count, 2)
                self.assertGreater(sleep.call_args[0][0], 2)
            with patch.object(we, "ddgs_search", return_value=[]) as s:
                self.assertEqual(we.patient_ddgs_search("x"), [])
                self.assertEqual(s.call_count, 2)


class TestAdminAgentEndpoints(DbTestCase):
    ENDPOINTS = [
        ("get", "/feedback-logs"), ("get", "/domains"), ("post", "/domains/bloklu.com/reset-cooldown"),
        ("post", "/domains/bloklu.com/reset-score"), ("get", "/memory/barcodes"), ("delete", "/memory/barcodes/1"),
        ("get", "/memory/supplier-aliases"), ("delete", "/memory/supplier-aliases/1"), ("get", "/diagnostics"),
    ]

    def alias(self):
        supplier = self.add(models.Supplier(name="Dinamik Oto"))
        part = self.part(oem_code="1341021080")
        return self.add(models.SupplierProductAlias(
            supplier_id=supplier.id, alias_key="C:X1", supplier_code="X1", raw_name="ROT MILI FIAT", spare_part_id=part.id))

    def barcode(self, code="8691234567890", name="Hava Filtresi", oem="7701208265"):
        return self.add(models.VerifiedBarcodeCache(barcode=code, part_name=name, brand="Mann", oem_codes=[oem]))

    def test_401_403_200(self):
        self.domain()
        self.barcode()
        self.alias()
        for method, path in self.ENDPOINTS:
            with self.subTest(path=path):
                app.dependency_overrides.pop(get_current_user, None)
                self.assertEqual(getattr(self.client, method)(BASE + path).status_code, 401)
                self.login(self.staff)
                self.assertEqual(getattr(self.client, method)(BASE + path).status_code, 403)
        self.assertEqual(self.db.query(models.VerifiedBarcodeCache).count(), 1)
        self.login(self.admin)
        for method, path in self.ENDPOINTS:
            with self.subTest(path=path):
                self.assertEqual(getattr(self.client, method)(BASE + path).status_code, 200)
        self.assertEqual(self.client.get("/admin/agents/domains/").status_code, 200)
        self.assertEqual(self.client.get(BASE + "/metrics").status_code, 200)

    def test_feedback_filters_and_paging(self):
        supplier = self.add(models.Supplier(name="Dinamik Oto"))
        part = self.part()
        now = datetime.now(timezone.utc)
        for i in range(5):
            self.add(models.AgentFeedbackLog(
                agent_name="PRICING", decision="REJECTED", error_type="OUTLIER", source_domain="a.com", input_ref=str(part.id),
                raw_ai_output={"market_price": str(i)}, user_final_output={"action": "REJECT"},
                created_by_user_id=self.admin.id, created_at=now - timedelta(minutes=i)))
        self.add(models.AgentFeedbackLog(agent_name="INVOICE_PARSER", decision="CORRECTED", supplier_id=supplier.id,
                                         created_at=now - timedelta(days=40)))
        self.login(self.admin)

        def get(**params):
            return self.client.get(BASE + "/feedback-logs", params=params).json()

        page = get(limit=2, offset=2, agent_name="pricing")
        self.assertEqual((page["total"], [r["raw_ai_output"]["market_price"] for r in page["items"]]), (5, ["2", "3"]))
        self.assertEqual((page["items"][0]["part_name"], page["items"][0]["username"]), ("Rot Mili", "patron"))
        self.assertEqual(get()["total"], 6)
        self.assertEqual(get(days=30)["total"], 5)
        self.assertEqual(get(decision="CORRECTED")["items"][0]["supplier_name"], "Dinamik Oto")
        self.assertEqual(get(supplier_id=supplier.id)["total"], 1)
        self.assertEqual(get(error_type="OUTLIER", source_domain="www.a.com")["total"], 5)
        self.assertEqual(get(source_domain="b.com")["total"], 0)
        self.assertEqual(self.client.get(BASE + "/feedback-logs?limit=1000").status_code, 422)

    def test_reset_cooldown(self):
        self.domain()
        we.site_breaker.trip("bloklu.com")
        self.login(self.admin)
        self.assertTrue(self.client.get(BASE + "/domains").json()["items"][0]["in_cooldown"])
        body = self.client.post(BASE + "/domains/bloklu.com/reset-cooldown").json()
        self.assertIsNone(body["domain"]["cooldown_until"])
        self.assertFalse(body["domain"]["in_cooldown"])
        self.assertEqual(body["domain"]["bot_block_count"], 5)
        self.assertTrue(we.site_breaker.allow("bloklu.com"))
        self.assertEqual(self.client.post(BASE + "/domains/yok.com/reset-cooldown").status_code, 404)
        self.assertEqual(self.db.query(models.AuditLog).filter_by(action="AGENT_DOMAIN_COOLDOWN_RESET").count(), 1)

    def test_reset_score_keeps_counters_and_survives_next_scan(self):
        self.domain()
        self.login(self.admin)
        body = self.client.post(BASE + "/domains/bloklu.com/reset-score").json()["domain"]
        self.assertEqual((body["reliability_score"], body["rejected_count"], body["total_attempts"]), (50.0, 4, 10))
        al.record_scan_outcomes(self.db, {"bloklu.com": al.OUTCOME_VALID})
        self.db.commit()
        row = self.db.query(models.DomainReliability).one()
        self.assertEqual((row.reliability_score, row.total_attempts), (Decimal("50.00"), 11))
        al.record_scan_outcomes(self.db, {"bloklu.com": al.OUTCOME_EMPTY})
        self.assertEqual(row.reliability_score, al.compute_score(0, 0, 1, 0))
        self.assertEqual(self.client.post(BASE + "/domains/yok.com/reset-score").status_code, 404)

    def test_barcode_memory_search_and_delete(self):
        row = self.barcode()
        self.barcode("4006633000000", "Yağ_Filtresi", "OC90")
        part = self.part(barcode="8691234567890")
        self.login(self.admin)
        url = BASE + "/memory/barcodes"
        self.assertEqual(self.client.get(url).json()["total"], 2)
        self.assertEqual(self.client.get(url, params={"q": "77012082"}).json()["items"][0]["id"], row.id)
        self.assertEqual(self.client.get(url, params={"q": "_"}).json()["total"], 1)  # joker değil
        self.assertEqual(self.client.delete(f"{url}/{row.id}").status_code, 200)
        self.assertEqual(self.client.delete(f"{url}/{row.id}").status_code, 404)
        self.assertEqual(self.client.get(url).json()["total"], 1)
        self.assertIsNotNone(self.db.get(models.SparePart, part.id))

    def test_alias_memory_search_and_delete(self):
        row = self.alias()
        self.login(self.admin)
        url = BASE + "/memory/supplier-aliases"
        item = self.client.get(url, params={"q": "dinamik"}).json()["items"][0]
        self.assertEqual((item["supplier_name"], item["part_name"], item["supplier_code"]), ("Dinamik Oto", "Rot Mili", "X1"))
        self.assertEqual(self.client.get(url, params={"q": "yok"}).json()["total"], 0)
        self.assertEqual(self.client.delete(f"{url}/{row.id}").status_code, 200)
        self.assertEqual(self.client.delete(f"{url}/{row.id}").status_code, 404)
        self.assertEqual(self.db.query(models.SparePart).count(), 1)

    def test_diagnostics_from_real_scan(self):
        self.part(oem_code="1341021080", brand="TEKNOROT")
        research = {
            "count": 0, "match_type": "NOT_FOUND", "reason_code": "ANCHOR_REJECTED", "reason": "çapa", "sources": [],
            "judge_mode": "HEURISTIC", "llm_unavailable": True, "domain_outcomes": {},
            "anchor_rejected": [{"source_name": "a.com", "price": 9999.0, "url": "https://a.com/p?token=GIZLI", "reason": "99x"}],
            "rejected_samples": [{"title": "Alt Rotil 0532 123 45 67", "price": 100.0, "label": "MISMATCH",
                                  "reason": "Farklı parça tipi", "source_name": "b.com"}],
        }
        with patch("services.market_price_agent.research_prices", return_value=research):
            summary = asyncio.run(PricingAgentEngine().run_full_scan_cycle(db=self.db, limit=5, dry_run=False))
        self.assertEqual(summary.llm_unavailable_count, 1)
        self.add(models.AgentFeedbackLog(agent_name="PRICING", decision="REJECTED", error_type="OUTLIER",
                                         created_at=datetime.now(timezone.utc)))
        self.login(self.admin)
        res = self.client.get(BASE + "/diagnostics?days=7")
        body = res.json()
        self.assertEqual(body["reason_codes"], {"ANCHOR_REJECTED": 1})
        self.assertEqual(body["judge_modes"], {"HEURISTIC": 1})
        self.assertEqual(body["error_types"], {"OUTLIER": 1})
        self.assertEqual(body["llm_unavailable_count"], 1)
        self.assertEqual(body["anchor_rejected"][0]["price"], 9999.0)
        self.assertEqual(body["rejected_samples"][0]["title"], "Alt Rotil")
        self.assertNotIn("GIZLI", res.text)
        schedule = body["schedule"]
        self.assertEqual((schedule["runs_per_day"], schedule["time"], schedule["timezone"]), (1, "12:00", "Europe/Istanbul"))
        self.assertEqual(self.client.get(BASE + "/diagnostics?days=91").status_code, 422)

    def test_scan_error_text_is_not_returned(self):
        self.part(oem_code="1341021080")
        with patch("services.pricing_engine.scraper.scrape_oem", new=AsyncMock(side_effect=RuntimeError("SELECT GIZLI"))):
            summary = asyncio.run(PricingAgentEngine().run_full_scan_cycle(db=self.db, limit=5, dry_run=False))
        self.assertEqual(summary.error_count, 1)
        self.assertNotIn("GIZLI", summary.model_dump_json())
        self.login(self.admin)
        res = self.client.get(BASE + "/diagnostics")
        self.assertEqual(res.json()["reason_codes"], {"ERROR": 1})
        self.assertNotIn("GIZLI", res.text)

    def test_oem_quality_warnings(self):
        ids = {
            "barcode": self.part("A", oem_code="8691234567890").id,
            "combined": self.part("B", oem_code="7701208265 / 8200768913").id,
            "spaced": self.part("C", oem_code="7701208266 8200768913").id,
            "empty": self.part("D", oem_code=" ").id,
            "dup1": self.part("E", oem_code="1341-021-080").id,
            "dup2": self.part("F", oem_code="1341021080").id,
            "ok": self.part("G", oem_code="8200 768 914").id,
        }
        self.part("Silinmiş", oem_code="1341021080", is_deleted=True)
        self.login(self.admin)
        report = self.client.get(BASE + "/diagnostics").json()["oem_warnings"]
        self.assertEqual(report["counts"], {"BARCODE_IN_OEM": 1, "COMBINED_CODES": 2, "EMPTY_OEM": 1, "DUPLICATE_OEM": 2})
        by_id = {i["part_id"]: i for i in report["items"]}
        self.assertNotIn(ids["ok"], by_id)
        self.assertEqual(by_id[ids["barcode"]]["issues"], ["BARCODE_IN_OEM"])
        self.assertEqual(by_id[ids["dup1"]]["duplicate_part_ids"], [ids["dup2"]])
        self.assertEqual(report["items"][-1]["part_id"], ids["empty"])

    def test_tables_and_queries_compile_for_postgresql(self):
        dialect = postgresql.dialect()
        for table in Base.metadata.sorted_tables:
            self.assertTrue(str(CreateTable(table).compile(dialect=dialect)))
        self.domain()
        self.barcode()
        self.alias()
        statements = []

        @event.listens_for(self.db, "do_orm_execute")
        def capture(state):
            statements.append(state.statement)

        self.login(self.admin)
        for path in ("/feedback-logs?agent_name=PRICING&days=7", "/domains", "/memory/barcodes?q=a",
                     "/memory/supplier-aliases?q=a", "/diagnostics", "/diagnostics/export"):
            self.assertEqual(self.client.get(BASE + path).status_code, 200)
        self.client.post(BASE + "/domains/bloklu.com/reset-score")
        self.assertGreaterEqual(len(statements), 10)
        for stmt in statements:
            stmt.compile(dialect=dialect)


if __name__ == "__main__":
    unittest.main()
