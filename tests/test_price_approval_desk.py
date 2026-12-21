"""
Faz 1 — Fiyat ajanı 0 TL kök neden düzeltmesi ve toplu Fiyat Onay Masası testleri.

Kapsam: 0/boş fiyat PENDING'e girmez (NOT_FOUND/ERROR), tarama özeti ayrı sayaçlar, Telegram özeti,
arama önceliği (EAN -> OEM -> Marka+MPN -> Marka+Ad+Araç), bulk-approve (0 TL reddi, outlier açık onayı,
atomiklik, perakende referansı alıştan ayrı), bulk-reject/delete, 0 TL temizlik önizlemesi,
price_history + revert ve RBAC.

Çalıştırma: python -m unittest tests.test_price_approval_desk -v
"""

import asyncio
import os
import sys
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, patch

os.environ.setdefault("WEB_EVIDENCE_OFFLINE", "1")
os.environ.setdefault("WEB_EVIDENCE_NO_DELAY", "1")

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import models  # noqa: E402
from api.deps import get_current_user  # noqa: E402
from api.pricing_router import pricing_router  # noqa: E402
from database import Base, get_db  # noqa: E402
from schemas.pricing import ExtractedMarketData  # noqa: E402
from services import market_price_agent as mpa  # noqa: E402
from services.pricing_engine import PricingAgentEngine, build_market_data_from_consensus  # noqa: E402

D = Decimal


class _DbBase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Base.metadata.create_all(bind=self.engine)
        db = self.SessionLocal()
        self.patron = models.User(username="patron_x", hashed_password="x", role="patron", is_active=True)
        self.staff = models.User(username="staff_x", hashed_password="x", role="parts_sales", is_active=True)
        self.p1 = models.SparePart(name="Fren Balatası Ön", brand="Bosch", oem_code="7701208265",
                                   stock_quantity=5, buy_price=D("400.00"), sell_price=D("600.00"))
        self.p2 = models.SparePart(name="Yağ Filtresi", brand="Mann", oem_code="W71275",
                                   stock_quantity=5, buy_price=D("100.00"), sell_price=D("150.00"))
        self.p3 = models.SparePart(name="Silecek", brand="Valeo", oem_code="VS123",
                                   stock_quantity=5, buy_price=D("200.00"), sell_price=D("300.00"))
        db.add_all([self.patron, self.staff, self.p1, self.p2, self.p3])
        db.commit()
        for o in (self.patron, self.staff, self.p1, self.p2, self.p3):
            db.refresh(o)
        self.ids = (self.p1.id, self.p2.id, self.p3.id)
        db.close()

    def tearDown(self):
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def _approval(self, db, part_id, market, status="PENDING", current="400.00", change=10.0, outlier=False):
        a = models.PendingPriceApproval(
            spare_part_id=part_id, oem_code="X", part_name="P", current_price=D(current),
            market_price=D(str(market)), price_type="buy", change_percentage=D(str(change)),
            status=status, is_outlier=outlier, confidence_score=80,
        )
        db.add(a)
        db.commit()
        db.refresh(a)
        return a.id


class TestEngineNeverQueuesZero(_DbBase):
    def test_zero_price_goes_to_not_found(self):
        db = self.SessionLocal()
        part = db.get(models.SparePart, self.ids[0])
        eng = PricingAgentEngine()
        md = ExtractedMarketData(oem_code="7701208265", price=0.0, source_site="x")
        eng._handle_pending_approval(db, part, md, current_price=400.0, new_price=0.0, change_pct=-100.0)
        rows = db.query(models.PendingPriceApproval).all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].status, "NOT_FOUND")
        db.close()

    def test_consensus_with_zero_median_yields_no_market_data(self):
        self.assertIsNone(build_market_data_from_consensus({"median": 0, "sources": []}, "X", "P", "B"))

    def test_evidence_fields_and_outlier_flag(self):
        db = self.SessionLocal()
        part = db.get(models.SparePart, self.ids[0])
        md = build_market_data_from_consensus({
            "median": 700.0, "min": 650.0, "max": 750.0, "source_count": 2, "match_type": "EXACT",
            "confidence_score": 81,
            "sources": [{"source_name": "a.example", "url": "https://a.example/1", "price": 700.0,
                         "title": "Bosch 7701208265 balata"}],
        }, "7701208265", part.name, part.brand)
        PricingAgentEngine()._handle_pending_approval(db, part, md, current_price=400.0, new_price=700.0, change_pct=75.0)
        a = db.query(models.PendingPriceApproval).one()
        self.assertEqual(a.status, "PENDING")
        self.assertEqual(a.confidence_score, 81)
        self.assertEqual(a.source_name, "a.example")
        self.assertEqual(a.raw_matched_title, "Bosch 7701208265 balata")
        self.assertTrue(a.vat_included)
        self.assertIsNotNone(a.fetched_at)
        self.assertTrue(a.is_outlier)  # +%75 > ±%50
        db.close()

    def test_scan_counts_not_found_and_errors_separately(self):
        db = self.SessionLocal()
        eng = PricingAgentEngine()
        parts = db.query(models.SparePart).order_by(models.SparePart.id).all()

        async def fake_scrape(**kw):
            if kw.get("oem_code") == "VS123":
                raise RuntimeError("ağ hatası")
            return []

        with patch.object(eng, "get_parts_for_inspection", return_value=parts), \
                patch("services.pricing_engine.scraper.scrape_oem", new=AsyncMock(side_effect=fake_scrape)), \
                patch("services.pricing_engine.send_telegram_message"):
            summary = asyncio.run(eng.run_full_scan_cycle(db=db, limit=3, dry_run=False))
        self.assertEqual(summary.approvals_created, 0)
        self.assertEqual(summary.not_found, 2)
        self.assertEqual(summary.error_count, 1)
        statuses = sorted(a.status for a in db.query(models.PendingPriceApproval).all())
        self.assertEqual(statuses, ["ERROR", "NOT_FOUND", "NOT_FOUND"])
        self.assertEqual(db.query(models.PendingPriceApproval).filter_by(status="PENDING").count(), 0)
        db.close()

    def test_telegram_summary_has_separate_counters(self):
        from services.scheduler import agent_scheduler
        from schemas.pricing import AgentRunSummary

        fake = AgentRunSummary(status="SUCCESS", message="m", total_scanned=30, auto_updated=0,
                               approvals_created=0, opportunities_found=0, not_found=28, error_count=2)
        sent = []
        with patch("services.scheduler.pricing_engine.run_full_scan_cycle", new=AsyncMock(return_value=fake)), \
                patch("services.scheduler.send_telegram_message", side_effect=lambda m: sent.append(m)), \
                patch("services.scheduler.SessionLocal", side_effect=self.SessionLocal):
            asyncio.run(agent_scheduler.execute_agent_job(dry_run=True, limit=30))
        report = sent[-1]
        self.assertIn("Onaya Sunulan (geçerli fiyatlı):</b> 0", report)
        self.assertIn("Bulunamadı:</b> 28", report)
        self.assertIn("Hata:</b> 2", report)
        self.assertNotIn("Sistem güncel", report)


class TestSearchPriority(unittest.TestCase):
    def test_ladder_order_ean_oem_mpn_name(self):
        steps = mpa.build_query_ladder("77-01208265", "GDB1234", "TRW", "fren balatası",
                                       ean="8691234567890", part_name="Fren Balatası Ön", vehicle="Clio 4")
        self.assertEqual([s["step"] for s in steps], [0, 1, 2, 3, 5])
        self.assertEqual(steps[0]["query"], "8691234567890")
        self.assertEqual(steps[-1]["query"], "TRW Fren Balatası Ön Clio 4")

    def test_ean_match_counts_as_exact_with_confidence(self):
        def g(api_key, prompt, tag):
            return ([{"url": "https://a.example/1", "price": 500, "title": "Bosch 4047025 silecek",
                      "brand": "Bosch", "gtin": "8691234567890"}], [{"url": "u"}], "m")

        res = mpa.research_prices(None, "Bosch", "Silecek", api_key="", use_cache=False,
                                  fetch=lambda u: (404, ""), grounding_fn=g, search_fn=lambda q: [],
                                  optional_search_fn=lambda q: [], barcode="8691234567890",
                                  resolver_fn=lambda e: {})
        self.assertEqual(res["match_type"], "EXACT")
        self.assertEqual(res["found_step"], 0)
        self.assertGreaterEqual(res["confidence_score"], 70)

    def test_name_only_without_llm_never_invents_price(self):
        def g(api_key, prompt, tag):
            return ([{"url": "https://a.example/1", "price": 500, "title": "Valeo silecek"}], [{"url": "u"}], "m")

        res = mpa.research_prices(None, "Valeo", "Silecek", api_key="", use_cache=False,
                                  fetch=lambda u: (404, ""), grounding_fn=g, search_fn=lambda q: [],
                                  optional_search_fn=lambda q: [])
        self.assertEqual(res["status"], "NOT_FOUND")
        self.assertEqual(res["confidence_score"], 0)
        self.assertIsNone(res["median"])


class TestApprovalDeskApi(_DbBase):
    def setUp(self):
        super().setUp()
        app = FastAPI()
        app.include_router(pricing_router)
        factory = self.SessionLocal

        def override_get_db():
            s = factory()
            try:
                yield s
            finally:
                s.close()

        self.current = self.patron
        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_current_user] = lambda: self.current
        self.client = TestClient(app)

    def _part(self, pid):
        s = self.SessionLocal()
        try:
            p = s.get(models.SparePart, pid)
            return D(p.buy_price), D(p.sell_price), (D(p.market_reference_price) if p.market_reference_price is not None else None)
        finally:
            s.close()

    def test_default_list_hides_zero_and_not_found(self):
        db = self.SessionLocal()
        good = self._approval(db, self.ids[0], "450.00")
        self._approval(db, self.ids[1], "0.00", status="NOT_FOUND")
        self._approval(db, self.ids[2], "0.00", status="ERROR")
        db.close()
        ids = [r["id"] for r in self.client.get("/api/pricing/pending-approvals").json()]
        self.assertEqual(ids, [good])
        open_rows = self.client.get("/api/pricing/pending-approvals", params={"status_filter": "OPEN"}).json()
        self.assertEqual(len(open_rows), 3)
        self.assertEqual({r["status"] for r in open_rows}, {"PENDING", "NOT_FOUND", "ERROR"})
        # Legacy (slashsiz) URL hâlâ çalışır
        self.assertEqual(self.client.get("/pricing/pending-approvals").status_code, 200)

    def test_bulk_approve_rejects_zero_atomically(self):
        db = self.SessionLocal()
        ok_id = self._approval(db, self.ids[0], "450.00")
        zero_id = self._approval(db, self.ids[1], "0.00")
        db.close()
        r = self.client.post("/api/pricing/pending-approvals/bulk-approve", json={"ids": [ok_id, zero_id]})
        self.assertEqual(r.status_code, 422)
        problems = r.json()["detail"]["problems"]
        self.assertEqual([p["id"] for p in problems], [zero_id])
        # Hiçbiri işlenmedi (atomik)
        self.assertIsNone(self._part(self.ids[0])[2])
        s = self.SessionLocal()
        self.assertEqual(s.get(models.PendingPriceApproval, ok_id).status, "PENDING")
        self.assertEqual(s.query(models.PriceHistory).count(), 0)
        s.close()

    def test_bulk_approve_outlier_needs_explicit_flag(self):
        db = self.SessionLocal()
        oid = self._approval(db, self.ids[0], "900.00", change=125.0, outlier=True)
        db.close()
        r = self.client.post("/api/pricing/pending-approvals/bulk-approve", json={"ids": [oid]})
        self.assertEqual(r.status_code, 422)
        r = self.client.post("/api/pricing/pending-approvals/bulk-approve", json={"ids": [oid], "confirm_outliers": True})
        self.assertEqual(r.status_code, 200, r.text)

    def test_legacy_row_outlier_computed_from_change(self):
        db = self.SessionLocal()
        oid = self._approval(db, self.ids[0], "900.00", change=125.0, outlier=False)
        db.get(models.PendingPriceApproval, oid).is_outlier = None
        db.commit()
        db.close()
        r = self.client.post("/api/pricing/pending-approvals/bulk-approve", json={"ids": [oid]})
        self.assertEqual(r.status_code, 422)

    def test_bulk_approve_keeps_retail_reference_separate_and_reverts(self):
        db = self.SessionLocal()
        a1 = self._approval(db, self.ids[0], "450.00")
        a2 = self._approval(db, self.ids[1], "110.00", current="100.00")
        db.close()
        r = self.client.post("/api/pricing/pending-approvals/bulk-approve", json={"ids": [a1, a2]})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["approved"], 2)
        buy, sell, ref = self._part(self.ids[0])
        self.assertEqual((buy, sell, ref), (D("400.00"), D("600.00"), D("450.00")))  # alış değişmedi

        hist = self.client.get("/api/pricing/price-history", params={"batch_id": body["batch_id"]}).json()
        self.assertEqual(len(hist), 2)
        self.assertTrue(all(h["field"] == "market_reference_price" for h in hist))

        r = self.client.post(f"/api/pricing/price-history/batch/{body['batch_id']}/revert")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(self._part(self.ids[0])[2])
        # İkinci geri alma: geri alınacak kayıt yok
        self.assertEqual(self.client.post(f"/api/pricing/price-history/batch/{body['batch_id']}/revert").status_code, 404)

    def test_bulk_approve_with_buy_update_and_single_revert_conflict(self):
        db = self.SessionLocal()
        a1 = self._approval(db, self.ids[0], "450.00")
        db.close()
        r = self.client.post("/api/pricing/pending-approvals/bulk-approve",
                             json={"ids": [a1], "update_buy_price": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self._part(self.ids[0])[0], D("450.00"))
        buy_row = next(h for h in self.client.get("/api/pricing/price-history",
                                                    params={"spare_part_id": self.ids[0]}).json()
                       if h["field"] == "buy_price")
        # Fiyat sonradan elle değişirse geri alma çatışma verir
        s = self.SessionLocal()
        s.get(models.SparePart, self.ids[0]).buy_price = D("470.00")
        s.commit()
        s.close()
        self.assertEqual(self.client.post(f"/api/pricing/price-history/{buy_row['id']}/revert").status_code, 409)
        r = self.client.post(f"/api/pricing/price-history/{buy_row['id']}/revert", params={"force": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._part(self.ids[0])[0], D("400.00"))

    def test_single_approve_with_buy_flag_updates_buy_and_writes_history(self):
        db = self.SessionLocal()
        a1 = self._approval(db, self.ids[0], "450.00")
        db.close()
        r = self.client.post(f"/api/pricing/pending-approvals/{a1}/action",
                             json={"action": "APPROVE", "update_buy_price": True})
        self.assertEqual(r.status_code, 200, r.text)
        buy, _sell, ref = self._part(self.ids[0])
        self.assertEqual((buy, ref), (D("450.00"), D("450.00")))
        s = self.SessionLocal()
        self.assertEqual(s.query(models.PriceHistory).count(), 2)
        s.close()

    def test_bulk_reject_and_delete(self):
        db = self.SessionLocal()
        a1 = self._approval(db, self.ids[0], "450.00")
        a2 = self._approval(db, self.ids[1], "0.00", status="NOT_FOUND")
        a3 = self._approval(db, self.ids[2], "0.00", status="ERROR")
        done = self._approval(db, self.ids[2], "250.00", status="APPROVED")
        db.close()
        r = self.client.post("/api/pricing/pending-approvals/bulk-reject", json={"ids": [a1, a2, done]})
        self.assertEqual(r.json()["rejected"], 2)
        self.assertEqual(r.json()["skipped"], 1)
        r = self.client.post("/api/pricing/pending-approvals/bulk-delete", json={"ids": [a3, done]})
        self.assertEqual(r.json()["deleted"], 1)
        s = self.SessionLocal()
        self.assertIsNone(s.get(models.PendingPriceApproval, a3))
        self.assertEqual(s.get(models.PendingPriceApproval, done).status, "APPROVED")  # geçmiş korunur
        s.close()

    def test_zero_price_cleanup_preview_then_confirm(self):
        db = self.SessionLocal()
        for pid in self.ids:
            self._approval(db, pid, "0.00", status="NOT_FOUND")
        keep = self._approval(db, self.ids[0], "450.00")
        db.close()
        prev = self.client.get("/api/pricing/pending-approvals/zero-price-cleanup").json()
        self.assertEqual(prev["count"], 3)
        r = self.client.post("/api/pricing/pending-approvals/zero-price-cleanup", json={"confirm": False})
        self.assertEqual(r.json()["status"], "preview")
        s = self.SessionLocal()
        self.assertEqual(s.query(models.PendingPriceApproval).filter_by(status="NOT_FOUND").count(), 3)
        s.close()
        r = self.client.post("/api/pricing/pending-approvals/zero-price-cleanup", json={"confirm": True, "mode": "reject"})
        self.assertEqual(r.json()["count"], 3)
        s = self.SessionLocal()
        self.assertEqual(s.query(models.PendingPriceApproval).filter_by(status="REJECTED").count(), 3)
        self.assertEqual(s.get(models.PendingPriceApproval, keep).status, "PENDING")
        s.close()

    def test_staff_forbidden(self):
        self.current = self.staff
        for path, body in (
            ("/api/pricing/pending-approvals/bulk-approve", {"ids": [1]}),
            ("/api/pricing/pending-approvals/bulk-reject", {"ids": [1]}),
            ("/api/pricing/pending-approvals/bulk-delete", {"ids": [1]}),
            ("/api/pricing/pending-approvals/zero-price-cleanup", {"confirm": True}),
            ("/api/pricing/price-history/1/revert", None),
        ):
            self.assertEqual(self.client.post(path, json=body).status_code, 403, path)


if __name__ == "__main__":
    unittest.main()
