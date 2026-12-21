"""
Faz 7 - Ajan ölçüm ucu (GET /api/admin/agents/metrics) ve haftalık Telegram raporu.

Çalıştırma: python -m unittest tests.test_agent_metrics -v
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

# Test, .env içindeki gerçek veritabanı adresine asla bağlanmasın (main import'u tablo oluşturur)
os.environ["SQLALCHEMY_DATABASE_URL"] = "sqlite://"

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import models
from api.deps import get_current_user
from database import Base, get_db
from main import app
from services import agent_learning as al
from services.scheduler import AgentSchedulerManager, format_weekly_agent_report

URL = "/api/admin/agents/metrics"


class AgentMetricsTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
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
        # Hiçbir test gerçek Telegram mesajı göndermesin.
        self.sent = []
        patcher = patch("services.scheduler.send_telegram_message", side_effect=self.sent.append)
        patcher.start()
        self.addCleanup(patcher.stop)

    def login(self, user):
        app.dependency_overrides[get_current_user] = lambda: user

    def log(self, agent, decision, count=1, days_ago=0, **extra):
        when = datetime.now(timezone.utc) - timedelta(days=days_ago)
        self.db.add_all([
            models.AgentFeedbackLog(agent_name=agent, decision=decision, created_at=when, **extra)
            for _ in range(count)
        ])
        self.db.commit()

    def domain(self, name, approved=0, rejected=0, valid=5, empty=0, blocked=0, cooldown=None):
        self.db.add(models.DomainReliability(
            domain=name, total_attempts=valid + empty + blocked, valid_price_count=valid, zero_or_empty_count=empty,
            bot_block_count=blocked, approved_count=approved, rejected_count=rejected,
            reliability_score=al.compute_score(approved, rejected, empty, blocked), cooldown_until=cooldown,
        ))
        self.db.commit()

    def metrics(self, days=7):
        return al.agent_metrics(self.db, days)["agents"]


class TestEndpoint(AgentMetricsTestCase):
    def test_401_without_login(self):
        self.assertEqual(self.client.get(URL, params={"days": 7}).status_code, 401)

    def test_403_for_staff(self):
        self.login(self.staff)
        self.assertEqual(self.client.get(URL, params={"days": 7}).status_code, 403)

    def test_200_for_admin_on_every_path(self):
        self.login(self.admin)
        for path in (URL, URL + "/", "/admin/agents/metrics", "/admin/agents/metrics/"):
            res = self.client.get(path, params={"days": 7})
            self.assertEqual(res.status_code, 200, path)
        self.assertEqual(set(res.json()["agents"]), {"PRICING", "BARCODE_OEM", "INVOICE_PARSER", "SALE_PRICE_SUGGESTION"})

    def test_days_defaults_to_7_and_is_bounded(self):
        self.login(self.admin)
        self.assertEqual(self.client.get(URL).json()["days"], 7)
        for days, expected in ((0, 422), (-1, 422), (91, 422), ("abc", 422), (1, 200), (90, 200)):
            self.assertEqual(self.client.get(URL, params={"days": days}).status_code, expected, days)

    def test_raw_ai_data_is_not_exposed(self):
        self.login(self.admin)
        self.log("PRICING", "APPROVED", raw_ai_output={"source_url": "https://x.com/GIZLI"}, input_ref="GIZLI",
                 created_by_user_id=self.admin.id)
        self.log("INVOICE_PARSER", "CORRECTED", raw_ai_output={"raw_name": "GIZLI"},
                 user_final_output={"corrected_fields": ["vat_rate"], "raw_name": "GIZLI"})
        body = self.client.get(URL).text
        self.assertNotIn("GIZLI", body)
        self.assertNotIn("patron", body)


class TestMetrics(AgentMetricsTestCase):
    def test_empty_database_gives_zero_null_and_empty_lists(self):
        a = self.metrics()
        self.assertEqual(a["PRICING"], {
            "total_feedback": 0, "total_site_attempts": 0, "approved": 0, "rejected": 0, "no_price": 0,
            "valid_suggestion_rate": None, "approval_rate": None, "rejection_rate": None,
            "most_reliable_domains": [], "most_problematic_domains": [],
        })
        self.assertEqual(a["BARCODE_OEM"], {
            "total": 0, "top1_hits": 0, "top1_hit_rate": None, "corrected": 0, "correction_rate": None, "rejected": 0,
        })
        self.assertEqual(a["INVOICE_PARSER"], {
            "total_lines": 0, "approved": 0, "corrected": 0, "rejected": 0,
            "auto_matched": 0, "auto_match_rate": None, "most_corrected_fields": [],
        })
        self.assertEqual(a["SALE_PRICE_SUGGESTION"], {
            "total_applied": 0, "corrected": 0, "correction_rate": None, "dismissed": 0, "categories": [],
        })

    def test_pricing_rates(self):
        self.log("PRICING", "APPROVED", 6)
        self.log("PRICING", "REJECTED", 2)
        self.log("PRICING", "NOT_FOUND", 2, error_type="ZERO_PRICE")
        p = self.metrics()["PRICING"]
        self.assertEqual((p["total_feedback"], p["no_price"]), (10, 2))
        self.assertEqual(p["valid_suggestion_rate"], 80.0)
        # Onay/red oranı yalnız fiyatı olan öneriler üzerinden
        self.assertEqual((p["approval_rate"], p["rejection_rate"]), (75.0, 25.0))

    def test_records_older_than_window_are_excluded(self):
        self.log("PRICING", "APPROVED", days_ago=6)
        self.log("PRICING", "REJECTED", days_ago=8)
        self.assertEqual(self.metrics(7)["PRICING"]["total_feedback"], 1)
        self.assertEqual(self.metrics(30)["PRICING"]["total_feedback"], 2)

    def test_top_and_bottom_three_domains(self):
        until = datetime.now(timezone.utc) + timedelta(hours=5)
        past = datetime.now(timezone.utc) - timedelta(hours=5)
        for name, approved in (("a.com", 40), ("b.com", 20), ("c.com", 10), ("d.com", 1)):
            self.domain(name, approved=approved)
        self.domain("w.com", valid=0, empty=5)
        self.domain("x.com", rejected=5, cooldown=past)
        self.domain("y.com", rejected=20)
        self.domain("z.com", rejected=40, blocked=5, cooldown=until)
        p = self.metrics()["PRICING"]
        self.assertEqual([d["domain"] for d in p["most_reliable_domains"]], ["a.com", "b.com", "c.com"])
        self.assertEqual([d["domain"] for d in p["most_problematic_domains"]], ["z.com", "y.com", "x.com"])
        worst = p["most_problematic_domains"][0]
        self.assertEqual(worst["reliability_score"], float(al.compute_score(0, 40, 0, 5)))
        self.assertTrue(worst["in_cooldown"])
        self.assertEqual(worst["cooldown_until"], until.isoformat())
        self.assertFalse(p["most_problematic_domains"][2]["in_cooldown"])  # süresi dolmuş
        self.assertEqual(p["total_site_attempts"], 4 * 5 + 5 + 5 + 5 + 10)

    def test_domain_never_appears_in_both_lists(self):
        self.domain("iyi.com", approved=3)
        self.domain("kotu.com", rejected=3)
        self.domain("hatali.com", valid=0)  # yalnız ağ hatası: puanı 50 ama güvenilirliği kanıtlanmadı
        p = self.metrics()["PRICING"]
        self.assertEqual([d["domain"] for d in p["most_reliable_domains"]], ["iyi.com"])
        self.assertEqual([d["domain"] for d in p["most_problematic_domains"]], ["kotu.com"])

    def test_barcode_top1_hit_rate(self):
        self.log("BARCODE_OEM", "APPROVED", 5, selected_rank=1)
        self.log("BARCODE_OEM", "CORRECTED", 1, selected_rank=1, was_corrected=True)
        self.log("BARCODE_OEM", "CORRECTED", 1, selected_rank=3, was_corrected=True)
        self.log("BARCODE_OEM", "APPROVED", 1, selected_rank=2)
        self.log("BARCODE_OEM", "REJECTED", 2)
        self.assertEqual(self.metrics()["BARCODE_OEM"], {
            "total": 10, "top1_hits": 6, "top1_hit_rate": 60.0,
            "corrected": 2, "correction_rate": 25.0,  # kullanılan 8 adayın 2'si
            "rejected": 2,
        })

    def test_invoice_match_rate_and_most_corrected_fields(self):
        read = {"pack_multiplier": 1, "vat_rate": "20", "discount_rates": [], "quantity": "1", "unit_price": "10"}
        ai = {**read, "part_id": 5}
        line = al.InvoiceLineDecision
        al.record_invoice_decisions(self.db, None, [
            line("1", ai, {**ai, "action": "MATCH"}),
            line("1", ai, {**ai, "action": "MATCH", "pack_multiplier": 12}),
            line("1", ai, {**ai, "action": "MATCH", "pack_multiplier": 6, "discount_rates": ["10"]}),
            line("1", ai, {**ai, "action": "MATCH", "part_id": 9}),                          # yanlış eşleşme
            line("1", {**read, "part_id": None}, {**read, "part_id": 7, "action": "NEW"}),   # yeni ürün
            line("1", None, {**ai, "action": "MATCH"}),                                      # atlanan satır
            line("1", ai, {**ai, "action": "SKIP"}, rejected=True),
        ], None)
        self.db.commit()
        inv = self.metrics()["INVOICE_PARSER"]
        self.assertEqual((inv["total_lines"], inv["approved"], inv["corrected"], inv["rejected"]), (6, 2, 4, 1))
        self.assertEqual((inv["auto_matched"], inv["auto_match_rate"]), (3, 50.0))
        self.assertEqual(
            [(f["field"], f["count"]) for f in inv["most_corrected_fields"]],
            [("pack_multiplier", 2), ("discount_rates", 1), ("missed_line", 1), ("part_id", 1)],
        )
        self.assertEqual(inv["most_corrected_fields"][0]["label"], "Koli çarpanı")

    def test_sale_price_correction_rate_and_category_medians(self):
        def out(margin):
            return {"action": "APPLY", "margin_percent": margin}

        for i in range(10):
            self.log("SALE_PRICE_SUGGESTION", "CORRECTED" if i < 3 else "APPROVED", category="Fren",
                     was_corrected=i < 3, user_final_output=out(str(30 + i)))
        self.log("SALE_PRICE_SUGGESTION", "APPROVED", 2, category="Filtre", user_final_output=out("40"))
        self.log("SALE_PRICE_SUGGESTION", "REJECTED", 4, category="Filtre", user_final_output={"action": "DISMISS"})
        s = self.metrics()["SALE_PRICE_SUGGESTION"]
        self.assertEqual((s["total_applied"], s["corrected"], s["correction_rate"], s["dismissed"]), (12, 3, 25.0, 4))
        self.assertEqual(s["categories"], [
            {"category": "Fren", "applied": 10, "sample_count": 10, "median_active": True, "median_margin_percent": 34.5},
            {"category": "Filtre", "applied": 2, "sample_count": 2, "median_active": False, "median_margin_percent": None},
        ])

    def test_active_median_is_listed_even_if_quiet_this_week(self):
        self.log("SALE_PRICE_SUGGESTION", "APPROVED", 10, days_ago=20, category="Fren",
                 user_final_output={"margin_percent": "30"})
        self.log("SALE_PRICE_SUGGESTION", "APPROVED", 1, days_ago=20, category="Yağ",
                 user_final_output={"margin_percent": "30"})
        categories = self.metrics()["SALE_PRICE_SUGGESTION"]["categories"]
        self.assertEqual([(c["category"], c["applied"], c["median_active"]) for c in categories], [("Fren", 0, True)])


class TestWeeklyReport(AgentMetricsTestCase):
    def run_job(self):
        with patch("services.scheduler.SessionLocal", side_effect=self.SessionLocal):
            AgentSchedulerManager().send_weekly_agent_report()

    def test_no_data_sends_one_plain_message(self):
        self.run_job()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Bu hafta henüz yeterli onaylı veri birikmedi", self.sent[0])
        self.assertNotIn("None", self.sent[0])

    def test_few_records_are_not_presented_as_rates(self):
        self.log("PRICING", "APPROVED", 2)
        self.run_job()
        self.assertIn("Bu hafta henüz yeterli onaylı veri birikmedi", self.sent[0])
        self.assertIn("2 kayıt", self.sent[0])
        self.assertNotIn("%", self.sent[0])

    def test_full_report(self):
        self.log("PRICING", "APPROVED", 6)
        self.log("PRICING", "REJECTED", 2)
        self.log("BARCODE_OEM", "APPROVED", 4, selected_rank=1)
        self.log("INVOICE_PARSER", "CORRECTED", 2, was_corrected=True, raw_ai_output={"part_id": 1},
                 user_final_output={"corrected_fields": ["vat_rate"]})
        self.domain("iyi.com", approved=9)
        self.domain("kotu.com", rejected=9, cooldown=datetime.now(timezone.utc) + timedelta(hours=3))
        self.run_job()
        text = self.sent[0]
        for part in ("%75", "%100", "iyi.com", "kotu.com", "beklemede", "KDV oranı"):
            self.assertIn(part, text)
        self.assertNotIn("None", text)
        self.assertNotIn("Satış fiyatı", text)  # bu hafta kaydı olmayan bölüm yazılmaz
        self.assertLess(len(text), 4096)  # Telegram sınırı

    def test_html_special_characters_are_escaped(self):
        self.log("SALE_PRICE_SUGGESTION", "APPROVED", 10, category="Fren <Ön> & Arka",
                 user_final_output={"margin_percent": "30"})
        text = format_weekly_agent_report(al.agent_metrics(self.db, 7))
        self.assertIn("Fren &lt;Ön&gt; &amp; Arka", text)

    def test_failure_neither_raises_nor_leaks_details(self):
        with patch("services.scheduler.agent_metrics", side_effect=RuntimeError("postgresql://u:SIFRE@h")), \
                self.assertLogs("onpar_scheduler", level="ERROR") as logs:
            self.run_job()
        self.assertEqual(self.sent, [])
        self.assertNotIn("SIFRE", "".join(logs.output))

    def test_telegram_failure_does_not_log_bot_token(self):
        from services import notification_service as ns

        env = {"TELEGRAM_BOT_TOKEN": "GIZLITOKEN", "TELEGRAM_CHAT_ID": "1"}
        with patch.dict(os.environ, env), \
                patch.object(ns.requests, "post", side_effect=OSError("https://api.telegram.org/botGIZLITOKEN/x")), \
                self.assertLogs("onpar_notifications", level="ERROR") as logs:
            ns.send_telegram_message("x")
        self.assertNotIn("GIZLITOKEN", "".join(logs.output))

    def test_scheduled_monday_0830_istanbul_beside_daily_scan(self):
        manager = AgentSchedulerManager()
        with patch("services.scheduler.settings") as settings, patch.object(manager.scheduler, "start"):
            settings.SCHEDULER_ENABLED = True
            settings.SCHEDULER_CRON_HOURS, settings.SCHEDULER_CRON_MINUTE = "12", "0"
            manager.start()
        jobs = {j.id: j for j in manager.scheduler.get_jobs()}
        self.assertEqual(set(jobs), {"autonomous_pricing_agent_job", "weekly_agent_report_job"})
        job = jobs["weekly_agent_report_job"]
        sunday = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
        run = job.trigger.get_next_fire_time(None, sunday)
        self.assertEqual(run.astimezone(timezone.utc), datetime(2026, 12, 21, 5, 30, tzinfo=timezone.utc))
        self.assertEqual(job.trigger.get_next_fire_time(run, run + timedelta(seconds=1)) - run, timedelta(days=7))
        self.assertGreaterEqual(job.misfire_grace_time, 600)


class TestPostgresCompatibility(AgentMetricsTestCase):
    def test_every_query_compiles_for_postgresql(self):
        from sqlalchemy import event

        statements = []

        @event.listens_for(self.db, "do_orm_execute")
        def capture(state):
            statements.append(state.statement)

        self.log("SALE_PRICE_SUGGESTION", "APPROVED", category="Fren", user_final_output={"margin_percent": "30"})
        al.agent_metrics(self.db, 7)
        self.assertGreaterEqual(len(statements), 5)
        for stmt in statements:
            stmt.compile(dialect=postgresql.dialect())


if __name__ == "__main__":
    unittest.main()
