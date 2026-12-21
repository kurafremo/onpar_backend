"""
Faz 1.5 — Ajan geri bildirim katmanı testleri.

Kapsam: agent_feedback_logs / domain_reliability şeması (idempotent), domain sıralaması ve cooldown,
onaylanmamış / 0 TL çıktının olumlu skor üretmemesi, onay/red/silme kayıtları, reason_code raporu ve
tekli onayın varsayılan olarak alış/satış fiyatını ezmemesi.

Çalıştırma: python -m unittest tests.test_agent_learning -v   (pytest ile de çalışır)
"""

import asyncio
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SQLALCHEMY_DATABASE_URL", "sqlite://")
os.environ.setdefault("WEB_EVIDENCE_OFFLINE", "1")
os.environ.setdefault("WEB_EVIDENCE_NO_DELAY", "1")

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, inspect  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import models  # noqa: E402
from api.deps import get_current_user  # noqa: E402
from api.pricing_router import pricing_router  # noqa: E402
from database import Base, get_db  # noqa: E402
from services import agent_learning as al  # noqa: E402
from services import market_price_agent as mpa  # noqa: E402
from services.pricing_engine import PricingAgentEngine  # noqa: E402

D = Decimal
NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)

PRODUCT_HTML = """<html><script type="application/ld+json">
{"@type": "Product", "name": "Bosch 7701208265 Fren Balatası", "brand": "Bosch", "mpn": "7701208265",
 "offers": {"@type": "Offer", "price": "%s", "priceCurrency": "TRY"}}</script></html>"""


def _new_engine():
    return create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)


class _DbBase(unittest.TestCase):
    def setUp(self):
        mpa.reset_runtime_state()
        self.engine = _new_engine()
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Base.metadata.create_all(bind=self.engine)
        self.db = self.SessionLocal()
        self.patron = models.User(username="patron_l", hashed_password="x", role="patron", is_active=True)
        self.part = models.SparePart(name="Fren Balatası", brand="Bosch", oem_code="7701208265", category="Fren",
                                     stock_quantity=5, buy_price=D("400.00"), sell_price=D("600.00"))
        self.db.add_all([self.patron, self.part])
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def domain(self, name):
        self.db.expire_all()
        return self.db.query(models.DomainReliability).filter_by(domain=name).first()

    def logs(self):
        self.db.expire_all()
        return self.db.query(models.AgentFeedbackLog).order_by(models.AgentFeedbackLog.id).all()


class TestSchema(unittest.TestCase):
    def test_ensure_creates_learning_tables_idempotently(self):
        from main import ensure_database_schema_columns

        engine = _new_engine()
        ensure_database_schema_columns(engine)
        ensure_database_schema_columns(engine)
        insp = inspect(engine)
        self.assertTrue({"agent_feedback_logs", "domain_reliability"} <= set(insp.get_table_names()))
        idx = {tuple(i["column_names"]) for i in insp.get_indexes("agent_feedback_logs")}
        self.assertTrue({("agent_name", "created_at"), ("agent_name", "supplier_id"),
                         ("agent_name", "source_domain")} <= idx)
        engine.dispose()


class TestScanOutcomes(_DbBase):
    def test_unapproved_valid_prices_never_raise_score(self):
        for _ in range(20):
            al.record_scan_outcomes(self.db, {"a.example": "VALID"}, now=NOW)
        self.db.commit()
        row = self.domain("a.example")
        self.assertEqual((row.total_attempts, row.valid_price_count), (20, 20))
        self.assertEqual(D(row.reliability_score), D("50.00"))
        self.assertIsNone(row.cooldown_until)

    def test_empty_result_lowers_score_without_cooldown(self):
        al.record_scan_outcomes(self.db, {"a.example": "EMPTY"}, now=NOW)
        self.db.commit()
        row = self.domain("a.example")
        self.assertEqual(row.zero_or_empty_count, 1)
        self.assertLess(D(row.reliability_score), D("50"))
        self.assertIsNone(row.cooldown_until)

    def test_bot_block_lowers_score_and_starts_cooldown(self):
        al.record_scan_outcomes(self.db, {"a.example": "BLOCKED"}, now=NOW)
        self.db.commit()
        row = self.domain("a.example")
        self.assertEqual(row.bot_block_count, 1)
        self.assertLess(D(row.reliability_score), D("50"))
        health = al.load_domain_health(self.db)
        self.assertEqual(health["a.example"]["cooldown_until"], NOW + timedelta(hours=24))

    def test_expired_cooldown_cleared_only_by_a_real_page_fetch(self):
        al.record_scan_outcomes(self.db, {"a.example": "BLOCKED"}, now=NOW)
        later = NOW + timedelta(hours=25)
        al.record_scan_outcomes(self.db, {"a.example": "LISTED"}, now=later)
        self.assertIsNotNone(self.domain("a.example").cooldown_until)
        al.record_scan_outcomes(self.db, {"a.example": "VALID"}, now=later)
        self.assertIsNone(self.domain("a.example").cooldown_until)


class TestDomainOrdering(unittest.TestCase):
    def setUp(self):
        mpa.reset_runtime_state()

    def test_order_by_score_then_expired_last_and_active_cooldown_skipped(self):
        health = {
            "low.example": {"score": 20.0, "cooldown_until": None},
            "high.example": {"score": 90.0, "cooldown_until": None},
            "cooling.example": {"score": 99.0, "cooldown_until": NOW + timedelta(hours=1)},
            "expired.example": {"score": 95.0, "cooldown_until": NOW - timedelta(hours=1)},
        }
        urls = [f"https://{d}/p" for d in
                ("cooling.example", "expired.example", "low.example", "new.example", "high.example")]
        self.assertEqual(al.order_by_reliability(urls, health, now=NOW), [
            "https://high.example/p", "https://new.example/p", "https://low.example/p", "https://expired.example/p",
        ])

    def _research(self, fetch, health, urls):
        return mpa.research_prices(
            "7701208265", "Bosch", "Fren Balatası", api_key="", use_cache=False, fetch=fetch,
            grounding_fn=lambda *a: ([], [], None), search_fn=lambda q: [{"url": u} for u in urls],
            optional_search_fn=lambda q: [], domain_health=health,
        )

    def test_research_fetches_reliable_domain_first_and_skips_cooldown(self):
        calls = []

        def fetch(url):
            calls.append(url)
            return 200, PRODUCT_HTML % "500"

        future = datetime.now(timezone.utc) + timedelta(hours=2)
        res = self._research(fetch, {
            "bad.example": {"score": 10.0, "cooldown_until": None},
            "good.example": {"score": 80.0, "cooldown_until": None},
            "cooling.example": {"score": 99.0, "cooldown_until": future},
        }, ["https://cooling.example/1", "https://bad.example/1", "https://good.example/1"])
        self.assertEqual(calls[:2], ["https://good.example/1", "https://bad.example/1"])
        self.assertNotIn("https://cooling.example/1", calls)
        self.assertEqual(res["domain_outcomes"], {"good.example": "VALID", "bad.example": "VALID"})

    def test_all_blocked_gives_bot_block_reason(self):
        res = self._research(lambda u: (403, ""), {}, ["https://b.example/1"])
        self.assertEqual(res["domain_outcomes"], {"b.example": "BLOCKED"})
        self.assertEqual(res["reason_code"], "BOT_BLOCK")

    def test_page_without_price_is_empty(self):
        res = self._research(lambda u: (200, "<html></html>"), {}, ["https://e.example/1"])
        self.assertEqual(res["domain_outcomes"], {"e.example": "EMPTY"})
        self.assertEqual(res["reason_code"], "NO_LISTINGS")

    def test_cached_result_does_not_count_attempts_again(self):
        kw = dict(api_key="", fetch=lambda u: (200, PRODUCT_HTML % "500"),
                  grounding_fn=lambda *a: ([], [], None), search_fn=lambda q: [{"url": "https://a.example/1"}],
                  optional_search_fn=lambda q: [])
        first = mpa.research_prices("7701208265", "Bosch", "Fren Balatası", **kw)
        second = mpa.research_prices("7701208265", "Bosch", "Fren Balatası", **kw)
        self.assertEqual(first["domain_outcomes"], {"a.example": "VALID"})
        self.assertTrue(second["cached"])
        self.assertEqual(second["domain_outcomes"], {})

    def test_default_fetch_reports_block_reason(self):
        with patch("services.market_price_agent.compliant_fetch",
                   return_value={"status": 403, "text": "", "refused": "BLOCKED"}):
            res = self._research(None, {}, ["https://b.example/1"])
        self.assertEqual(res["domain_outcomes"], {"b.example": "BLOCKED"})

    def test_robots_refusal_is_not_an_attempt(self):
        with patch("services.market_price_agent.compliant_fetch",
                   return_value={"status": 0, "text": "", "refused": "ROBOTS"}):
            res = self._research(None, {}, ["https://b.example/1"])
        self.assertEqual(res["domain_outcomes"], {})


class TestScanCycle(_DbBase):
    def _run(self, research, dry_run=False):
        item = {"source_site": "MultiTierAgent", "raw_content": "", "error": research.get("reason"),
                "consensus": None, "research": research}
        with patch("services.pricing_engine.scraper.scrape_oem", new=AsyncMock(return_value=[item])) as scrape, \
                patch("services.pricing_engine.send_telegram_message"):
            summary = asyncio.run(PricingAgentEngine().run_full_scan_cycle(db=self.db, limit=1, dry_run=dry_run))
        return summary, scrape

    RESEARCH = {"match_type": "NOT_FOUND", "reason_code": "BOT_BLOCK", "reason": "engel",
                "domain_outcomes": {"b.example": "BLOCKED"}}

    def test_scan_persists_domain_counters_and_reason_code(self):
        summary, _ = self._run(dict(self.RESEARCH))
        self.assertEqual(self.domain("b.example").bot_block_count, 1)
        self.assertEqual(summary.scan_report[0]["reason_code"], "BOT_BLOCK")
        self.assertEqual(summary.reason_counts, {"BOT_BLOCK": 1})
        appr = self.db.query(models.PendingPriceApproval).one()
        self.assertEqual(json.loads(appr.raw_extracted_data)["reason_code"], "BOT_BLOCK")

    def test_scan_passes_stored_health_to_the_agent(self):
        al.record_scan_outcomes(self.db, {"b.example": "BLOCKED"}, now=NOW)
        self.db.commit()
        _, scrape = self._run({"match_type": "NOT_FOUND", "reason_code": "NO_LISTINGS"})
        self.assertIn("b.example", scrape.await_args.kwargs["domain_health"])

    def test_dry_run_writes_no_counters(self):
        self._run(dict(self.RESEARCH), dry_run=True)
        self.assertIsNone(self.domain("b.example"))


class TestDecisions(_DbBase):
    def setUp(self):
        super().setUp()
        app = FastAPI()
        app.include_router(pricing_router)

        def override_get_db():
            s = self.SessionLocal()
            try:
                yield s
            finally:
                s.close()

        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_current_user] = lambda: self.patron
        self.client = TestClient(app)
        self.patron_id = self.patron.id
        self.part_id = self.part.id

    def approval(self, market="500.00", status="PENDING", domain="a.example", **kw):
        a = models.PendingPriceApproval(
            spare_part_id=self.part_id, oem_code="7701208265", part_name="Fren Balatası",
            current_price=D("400.00"), market_price=D(market), price_type="buy", change_percentage=D("25"),
            status=status, source_url=f"https://www.{domain}/p?token=gizli" if domain else None,
            source_name=domain, **kw)
        self.db.add(a)
        self.db.commit()
        return a.id

    def prices(self):
        self.db.expire_all()
        p = self.db.get(models.SparePart, self.part_id)
        return D(p.buy_price), D(p.sell_price), p.market_reference_price

    def act(self, aid, **body):
        r = self.client.post(f"/api/pricing/pending-approvals/{aid}/action", json=body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def bulk(self, action, ids, **body):
        r = self.client.post(f"/api/pricing/pending-approvals/bulk-{action}", json={"ids": ids, **body})
        self.assertEqual(r.status_code, 200, r.text)

    # --- Tekli onay tutarlılığı ---
    def test_single_approve_default_writes_only_reference(self):
        body = self.act(self.approval(), action="APPROVE")
        self.assertEqual(self.prices(), (D("400.00"), D("600.00"), D("500.00")))
        self.assertIn("referans", body["message"].lower())

    def test_old_client_margin_flag_alone_changes_no_price(self):
        self.act(self.approval(), action="APPROVE", apply_to_sell_price=True)
        self.assertEqual(self.prices()[:2], (D("400.00"), D("600.00")))

    def test_single_approve_explicit_buy_and_margin(self):
        self.act(self.approval(), action="APPROVE", update_buy_price=True, apply_to_sell_price=True)
        self.assertEqual(self.prices(), (D("500.00"), D("750.00"), D("500.00")))

    def test_single_approve_explicit_sell_only(self):
        self.act(self.approval(), action="APPROVE", update_sell_price=True)
        self.assertEqual(self.prices()[:2], (D("400.00"), D("500.00")))

    def _propose(self):
        self.part.proposed_buy_price = D("500.00")
        self.part.needs_manual_review = True
        self.db.commit()

    def test_approve_price_endpoint_default_keeps_buy_and_sell(self):
        self.approval()
        self._propose()
        r = self.client.post(f"/api/spare-parts/approve-price/{self.part_id}")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.prices(), (D("400.00"), D("600.00"), D("500.00")))
        self.assertEqual(self.logs()[0].decision, "APPROVED")
        self.assertEqual(self.domain("a.example").approved_count, 1)

    def test_approve_price_endpoint_explicit_flags(self):
        self._propose()
        r = self.client.post(f"/api/spare-parts/approve-price/{self.part_id}",
                             params={"update_buy_price": True, "apply_to_sell_price": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.prices(), (D("500.00"), D("750.00"), D("500.00")))

    # --- Geri bildirim + domain skoru ---
    def test_single_approve_logs_feedback_and_raises_score(self):
        self.act(self.approval(), action="APPROVE")
        (log,) = self.logs()
        self.assertEqual((log.agent_name, log.decision, log.source_domain, log.input_ref, log.category),
                         ("PRICING", "APPROVED", "a.example", str(self.part_id), "Fren"))
        self.assertEqual(log.created_by_user_id, self.patron_id)
        self.assertEqual(log.raw_ai_output["market_price"], "500.00")
        self.assertEqual(log.user_final_output["market_reference_price"], "500.00")
        self.assertNotIn("gizli", json.dumps(log.raw_ai_output))
        self.assertGreater(D(self.domain("a.example").reliability_score), D("50"))

    def test_single_and_endpoint_reject_lower_score(self):
        self.act(self.approval(), action="REJECT")
        self.assertEqual(self.logs()[0].decision, "REJECTED")
        self.approval(domain="b.example")
        self.client.post(f"/api/spare-parts/reject-price/{self.part_id}")
        for d in ("a.example", "b.example"):
            self.assertEqual(self.domain(d).rejected_count, 1)
            self.assertLess(D(self.domain(d).reliability_score), D("50"))

    def test_bulk_approve_logs_every_row(self):
        self.bulk("approve", [self.approval(), self.approval(), self.approval(domain="b.example")])
        self.assertEqual([x.decision for x in self.logs()], ["APPROVED"] * 3)
        self.assertEqual(self.domain("a.example").approved_count, 2)
        self.assertEqual(self.domain("b.example").approved_count, 1)

    def test_failed_bulk_approve_leaves_no_memory(self):
        ids = [self.approval(), self.approval("0.00")]
        r = self.client.post("/api/pricing/pending-approvals/bulk-approve", json={"ids": ids})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.logs(), [])
        self.assertIsNone(self.domain("a.example"))

    def test_bulk_reject_and_delete_are_never_positive(self):
        self.bulk("reject", [self.approval(), self.approval("0.00", status="NOT_FOUND")])
        self.bulk("delete", [self.approval(is_outlier=True)])
        self.assertEqual([(x.decision, x.error_type) for x in self.logs()],
                         [("REJECTED", None), ("NOT_FOUND", "ZERO_PRICE"), ("REJECTED", "OUTLIER")])
        self.assertEqual([x.user_final_output["action"] for x in self.logs()], ["REJECT", "REJECT", "DELETE"])
        row = self.domain("a.example")
        self.assertEqual((row.approved_count, row.rejected_count), (0, 3))
        self.assertLess(D(row.reliability_score), D("50"))

    def test_zero_price_can_never_be_recorded_as_approved(self):
        a = self.db.get(models.PendingPriceApproval, self.approval("0.00"))
        with self.assertRaises(ValueError):
            al.record_price_decisions(self.db, [al.PriceDecision(a, self.part, "APPROVE")], self.patron_id)

    def test_supplier_list_row_does_not_touch_web_domain(self):
        self.bulk("approve", [self.approval(source_site="Toptancı Listesi: X")])
        self.assertIsNone(self.logs()[0].source_domain)
        self.assertIsNone(self.domain("a.example"))


if __name__ == "__main__":
    unittest.main()
