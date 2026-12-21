"""
Faz 3 — Satış Fiyatı Güncelleme Merkezi testleri.

Kapsam: son alış / ortalama maliyet önerisi, yuvarlama, KDV esası, atomik uygulama, price_history, 0 TL ve
zararına satış engeli, kuyruktan çıkarma, SALE_PRICE_SUGGESTION hafızası, yetki ve PostgreSQL DDL.

Çalıştırma: python -m unittest tests.test_sale_price_queue -v
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

os.environ.setdefault("SQLALCHEMY_DATABASE_URL", "sqlite://")

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.dialects import postgresql  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlalchemy.schema import CreateIndex, CreateTable  # noqa: E402

import models  # noqa: E402
from api.deps import get_current_user  # noqa: E402
from api.pricing_router import pricing_router  # noqa: E402
from api.sale_price_queue_router import sale_price_queue_router  # noqa: E402
from database import Base, get_db  # noqa: E402
from services import agent_learning as al  # noqa: E402
from services.sale_price_queue import round_price  # noqa: E402

D = Decimal
T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


class QueueBase(unittest.TestCase):
    URL = "/api/sale-price-queue"

    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Base.metadata.create_all(bind=self.engine)
        self.db = self.SessionLocal()
        self.patron = models.User(username="patron_q", hashed_password="x", role="patron", is_active=True)
        self.staff = models.User(username="kasiyer_q", hashed_password="x", role="parts_sales", is_active=True)
        self.db.add_all([self.patron, self.staff])
        self.db.commit()
        self.user = self.patron
        self.n = 0
        app = FastAPI()
        app.include_router(sale_price_queue_router)
        app.include_router(pricing_router)

        def override_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_current_user] = lambda: self.user
        self.client = TestClient(app)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def make(self, old="100", new="120", avg="110", sell="150", with_vat=True, vat="20", category="Fren", part=None,
             new_avg=None):
        """Onaylanmış bir faturanın bıraktığı durum: parça maliyetleri + fatura satırı + PENDING kuyruk kaydı."""
        self.n += 1
        if part is None:
            part = models.SparePart(name=f"Balata {self.n}", brand="Bosch", oem_code=f"OEM{self.n}", category=category,
                                    stock_quantity=10, buy_price=D(old), sell_price=D(sell))
            self.db.add(part)
            self.db.flush()
        inv = models.PurchaseInvoice(status="APPROVED", source_type="XML", parser="UBL", invoice_no=f"FTR-{self.n}",
                                     supplier_name="Başbuğ", cost_includes_vat=with_vat, approved_at=T0 + timedelta(days=self.n))
        self.db.add(inv)
        self.db.flush()
        self.db.add(models.PurchaseInvoiceItem(
            invoice_id=inv.id, line_no=1, raw_name=part.name, quantity=1, unit_price=D(new), vat_rate=D(vat), action="LINK",
            spare_part_id=part.id, applied_cost=D(new), stock_added=1, new_avg_purchase_cost=D(new_avg or avg),
        ))
        row = models.SalePriceUpdateQueue(
            spare_part_id=part.id, source="INVOICE", reason="NEW_PRODUCT" if D(sell) == 0 else "COST_CHANGE",
            invoice_id=inv.id, old_buy_price=D(old), new_buy_price=D(new), avg_purchase_cost=D(avg),
            current_sell_price=part.sell_price, status="PENDING", created_at=T0 + timedelta(days=self.n),
        )
        part.buy_price, part.last_purchase_price, part.avg_purchase_cost = D(new), D(new), D(avg)
        self.db.add(row)
        self.db.commit()
        return row

    def listing(self, **params):
        r = self.client.get(self.URL, params=params)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def suggest(self, row, **body):
        r = self.client.post(f"{self.URL}/suggest", json={"ids": [row.id], **body})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["items"][0]

    def apply(self, *items, expect=200, **body):
        r = self.client.post(f"{self.URL}/apply", json={
            "items": [{"id": i, "new_sale_price": p} for i, p in items], **body})
        self.assertEqual(r.status_code, expect, r.text)
        return r.json()

    def fresh(self, model, **by):
        self.db.expire_all()
        return self.db.query(model).filter_by(**by).order_by(model.id).all()

    def sell(self, row):
        self.db.expire_all()
        return self.db.get(models.SparePart, row.spare_part_id).sell_price


class TestSuggestion(QueueBase):
    def test_last_vs_average_cost(self):
        row = self.make()  # marj %50
        last = self.listing()["items"][0]
        self.assertEqual((last["unit_cost"], last["suggested_sale_price"], last["base_cost_used"]), (120.0, 180.0, "LAST"))
        self.assertEqual((last["old_cost"], last["new_cost"], last["cost_change_percent"]), (100.0, 120.0, 20.0))
        self.assertEqual((last["current_margin_percent"], last["margin_after_cost_percent"]), (50.0, 25.0))
        self.assertEqual((last["invoice_no"], last["suggestion_mode"]), ("FTR-1", "KEEP_MARGIN"))
        avg = self.suggest(row, base_cost="AVG")
        self.assertEqual((avg["unit_cost"], avg["suggested_sale_price"], avg["base_cost_used"]), (110.0, 165.0, "AVG"))

    def test_fixed_percent_and_rounding(self):
        row = self.make(new="123.45")
        s = self.suggest(row, mode="FIXED", percent=40)
        self.assertEqual((s["suggested_sale_price"], s["suggestion_mode"]), (172.83, "FIXED"))
        self.assertEqual(self.suggest(row, mode="FIXED", percent=40, round_to=5)["suggested_sale_price"], 175.0)
        self.assertEqual(self.suggest(row, mode="FIXED", percent=40, round_to=10)["suggested_sale_price"], 170.0)
        # yuvarlama maliyetin altına indirmez
        self.assertEqual(self.suggest(row, mode="FIXED", percent=0, round_to=10)["suggested_sale_price"], 130.0)
        for bad in ({"mode": "FIXED"}, {"round_to": 7}, {"mode": "FIXED", "percent": -5}):
            with self.subTest(bad):
                self.assertEqual(self.client.post(f"{self.URL}/suggest", json={"ids": [row.id], **bad}).status_code, 422)

    def test_round_price(self):
        self.assertEqual(round_price(D("172.50"), 5, D("100")), D("175.00"))
        self.assertEqual(round_price(D("2"), 10, None), D("10.00"))
        self.assertEqual(round_price(D("172.834"), None, None), D("172.83"))

    def test_vat_exclusive_cost_is_compared_on_sale_basis(self):
        # Alış KDV hariç 100 -> 120 (KDV dahil 120 -> 144); satış 180 KDV dahil: gerçek marj %50, %80 değil
        row = self.make(old="100", new="120", avg="110", sell="180", with_vat=False)
        s = self.listing()
        item = s["items"][0]
        self.assertTrue(s["sale_price_includes_vat"])
        self.assertEqual((item["cost_includes_vat"], item["vat_rate"], item["recorded_cost"]), (False, 20.0, 120.0))
        self.assertEqual((item["old_cost"], item["unit_cost"], item["current_margin_percent"]), (120.0, 144.0, 50.0))
        self.assertEqual(item["suggested_sale_price"], 216.0)
        # KDV hariç 120'nin üstünde ama KDV dahil maliyetin (144) altında: zararına
        err = self.apply((row.id, 140), expect=422)
        self.assertEqual(err["detail"]["code"], "CONFIRM_BELOW_COST")

    def test_mixed_vat_basis_does_not_use_average(self):
        first = self.make(old="90", new="100", avg="100", sell="180", with_vat=True)
        part = self.db.get(models.SparePart, first.spare_part_id)
        row = self.make(old="100", new="100", avg="100.5", part=part, with_vat=False)
        s = self.suggest(row, base_cost="AVG")
        self.assertEqual((s["base_cost_used"], s["unit_cost"]), ("LAST", 120.0))
        self.assertTrue(any("KDV" in w for w in s["warnings"]))
        self.assertEqual(s["old_cost"], 90.0)  # satış fiyatının dayandığı ilk alış; KDV dahil

    def test_zero_price_product_uses_general_default(self):
        row = self.make(old="0", new="100", avg="100", sell="0")
        s = self.suggest(row)
        self.assertEqual((s["suggestion_mode"], s["suggested_sale_price"]), ("DEFAULT", 130.0))
        self.assertTrue(s["is_zero_price"])
        self.assertIsNone(s["current_margin_percent"])

    def test_manually_raised_price_is_not_raised_twice(self):
        row = self.make()
        self.db.get(models.SparePart, row.spare_part_id).sell_price = D("180")
        self.db.commit()
        self.assertEqual(self.suggest(row)["suggested_sale_price"], 180.0)


class TestListing(QueueBase):
    def test_filters_counts_and_newest_row(self):
        risk = self.make(old="100", new="160", sell="150")
        zero = self.make(old="0", new="100", sell="0")
        ok = self.make()
        part = self.db.get(models.SparePart, ok.spare_part_id)
        newest = self.make(old="120", new="130", avg="115", part=part)
        data = self.listing()
        self.assertEqual({i["id"] for i in data["items"]}, {risk.id, zero.id, newest.id})
        self.assertEqual(data["counts"], {"pending": 3, "zero_price": 1, "loss_risk": 1})
        item = next(i for i in data["items"] if i["id"] == newest.id)
        self.assertEqual((item["old_cost"], item["suggested_sale_price"]), (100.0, 195.0))  # ilk marj (%50) korunur
        self.assertEqual([i["id"] for i in self.listing(filter="ZERO_PRICE")["items"]], [zero.id])
        self.assertEqual([i["id"] for i in self.listing(filter="LOSS_RISK")["items"]], [risk.id])
        self.assertEqual([i["id"] for i in self.listing(invoice_id=risk.invoice_id)["items"]], [risk.id])
        self.assertEqual(self.client.get(f"{self.URL}/count").json(), {"pending": 3})
        self.assertEqual(self.client.get("/sale-price-queue/").status_code, 200)

    def test_deleted_part_is_hidden(self):
        row = self.make()
        self.db.get(models.SparePart, row.spare_part_id).is_deleted = True
        self.db.commit()
        self.assertEqual(self.listing()["items"], [])
        self.assertEqual(self.client.get(f"{self.URL}/count").json(), {"pending": 0})
        self.apply((row.id, 200), expect=422)

    def test_manual_add(self):
        part = models.SparePart(name="Elle", stock_quantity=1, buy_price=D("50"), sell_price=D("75"))
        self.db.add(part)
        self.db.commit()
        for already in (False, True):
            r = self.client.post(self.URL, json={"spare_part_id": part.id})
            self.assertEqual((r.status_code, r.json()["already_queued"]), (200, already), r.text)
        rows = self.fresh(models.SalePriceUpdateQueue)
        self.assertEqual([(x.source, x.status) for x in rows], [("MANUAL", "PENDING")])
        self.assertEqual(self.listing()["items"][0]["suggested_sale_price"], 75.0)
        self.assertEqual(self.client.post(self.URL, json={"spare_part_id": 999}).status_code, 404)


class TestApply(QueueBase):
    def test_apply_writes_history_and_status(self):
        row = self.make()
        out = self.apply((row.id, "185.50"))
        self.assertEqual((out["applied"], self.sell(row)), (1, D("185.50")))
        h = self.fresh(models.PriceHistory)[0]
        self.assertEqual((h.field, h.old_price, h.new_price, h.source, h.user_id, h.batch_id),
                         ("sell_price", D("150.00"), D("185.50"), "SALE_QUEUE", self.patron.id, out["batch_id"]))
        q = self.fresh(models.SalePriceUpdateQueue)[0]
        self.assertEqual((q.status, q.applied_sell_price, q.suggested_sell_price, q.reviewed_by),
                         ("APPLIED", D("185.50"), D("180.00"), self.patron.id))
        self.assertIsNotNone(q.reviewed_at)
        self.apply((row.id, 190), expect=422)  # ikinci kez uygulanamaz
        done = self.listing(status="APPLIED")["items"][0]
        self.assertEqual((done["applied_sell_price"], done["current_sell_price"], done["new_cost"]), (185.5, 150.0, 120.0))

    def test_bulk_is_atomic_and_zero_is_rejected(self):
        a, b = self.make(), self.make()
        for bad in (0, -5, "0.001"):
            with self.subTest(bad):
                err = self.apply((a.id, 200), (b.id, bad), expect=422)
                self.assertEqual([p["id"] for p in err["detail"]["problems"]], [b.id])
        self.assertEqual((self.sell(a), self.sell(b)), (D("150.00"), D("150.00")))
        self.assertEqual((self.fresh(models.PriceHistory), self.fresh(models.AgentFeedbackLog)), ([], []))
        self.assertEqual({q.status for q in self.fresh(models.SalePriceUpdateQueue)}, {"PENDING"})
        self.assertEqual(self.apply((a.id, 200), (b.id, 210))["applied"], 2)
        self.apply((a.id, "1e30"), expect=422)
        self.apply((a.id, "NaN"), expect=422)

    def test_below_cost_needs_explicit_flag(self):
        row = self.make()
        err = self.apply((row.id, 119), expect=422)
        self.assertEqual((err["detail"]["code"], self.sell(row)), ("CONFIRM_BELOW_COST", D("150.00")))
        self.apply((row.id, 0), expect=422, allow_below_cost=True)
        self.apply((row.id, 119), allow_below_cost=True)
        self.assertEqual(self.sell(row), D("119.00"))

    def test_average_cost_is_used_for_loss_check_when_selected(self):
        row = self.make()
        self.apply((row.id, 115), expect=422)
        self.apply((row.id, 115), base_cost="AVG")

    def test_older_rows_close_with_the_newest(self):
        old = self.make()
        part = self.db.get(models.SparePart, old.spare_part_id)
        new = self.make(old="120", new="130", part=part)
        err = self.apply((old.id, 200), expect=422)
        self.assertIn("yeni", err["detail"]["problems"][0]["reason"])
        self.apply((new.id, 200))
        self.assertEqual([q.status for q in self.fresh(models.SalePriceUpdateQueue)], ["APPLIED", "APPLIED"])
        self.assertEqual(len(self.fresh(models.AgentFeedbackLog)), 1)

    def test_single_endpoints(self):
        a, b = self.make(), self.make()
        r = self.client.post(f"{self.URL}/{a.id}/apply", json={"new_sale_price": 200})
        self.assertEqual((r.status_code, self.sell(a)), (200, D("200.00")), r.text)
        self.assertEqual(self.client.post(f"{self.URL}/{b.id}/dismiss").status_code, 200)
        self.assertEqual(self.sell(b), D("150.00"))

    def test_dismiss_keeps_price(self):
        a, b = self.make(), self.make()
        r = self.client.post(f"{self.URL}/dismiss", json={"ids": [a.id, b.id]})
        self.assertEqual((r.status_code, r.json()["dismissed"]), (200, 2), r.text)
        self.assertEqual((self.sell(a), self.fresh(models.PriceHistory)), (D("150.00"), []))
        self.assertEqual({q.status for q in self.fresh(models.SalePriceUpdateQueue)}, {"DISMISSED"})
        self.assertEqual(self.client.post(f"{self.URL}/dismiss", json={"ids": [a.id]}).status_code, 409)
        self.assertEqual(self.listing()["items"], [])


class TestLearning(QueueBase):
    def teach(self, count, price="168", category="Fren"):
        """Maliyet 120 (KDV dahil), satış 168 → marj %40."""
        rows = [self.make(category=category) for _ in range(count)]
        self.apply(*[(r.id, price) for r in rows])
        return rows

    def test_feedback_log_fields(self):
        a, b = self.make(), self.make()
        self.apply((a.id, 180), (b.id, 200))
        same, changed = self.fresh(models.AgentFeedbackLog)
        self.assertEqual((same.agent_name, same.category, same.decision, same.was_corrected),
                         ("SALE_PRICE_SUGGESTION", "Fren", "APPROVED", False))
        self.assertEqual((changed.decision, changed.was_corrected, changed.input_ref),
                         ("CORRECTED", True, str(b.spare_part_id)))
        self.assertEqual({k: changed.raw_ai_output[k] for k in ("old_buy_price", "new_buy_price", "suggested_sale_price")},
                         {"old_buy_price": "100.00", "new_buy_price": "120.00", "suggested_sale_price": "180.00"})
        self.assertEqual(changed.user_final_output["sale_price"], "200.00")

    def test_client_suggestion_is_the_one_compared(self):
        row = self.make()
        r = self.client.post(f"{self.URL}/apply", json={"items": [
            {"id": row.id, "new_sale_price": 168, "suggested_sale_price": 168, "suggestion_mode": "FIXED"}]})
        self.assertEqual(r.status_code, 200, r.text)
        log = self.fresh(models.AgentFeedbackLog)[0]
        self.assertEqual((log.was_corrected, log.raw_ai_output["suggestion_mode"]), (False, "FIXED"))

    def test_category_median_needs_ten_approved_records(self):
        self.teach(9)
        zero = self.make(old="0", new="100", avg="100", sell="0")
        s = self.suggest(zero, mode="CATEGORY")
        self.assertEqual((s["suggestion_mode"], s["category_margin_percent"], s["category_sample_count"]), ("DEFAULT", None, 9))
        own = self.make()
        self.assertEqual(self.suggest(own, mode="CATEGORY")["suggestion_mode"], "KEEP_MARGIN")
        self.teach(1)
        s = self.suggest(zero)
        self.assertEqual((s["suggestion_mode"], s["category_margin_percent"], s["suggested_sale_price"]), ("CATEGORY", 40.0, 140.0))
        self.assertEqual(self.suggest(own, mode="CATEGORY")["suggested_sale_price"], 168.0)
        # kendi marjı olan üründe varsayılan hâlâ mevcut marjdır; kategori yalnız bilgi
        s = self.suggest(own)
        self.assertEqual((s["suggestion_mode"], s["category_margin_percent"]), ("KEEP_MARGIN", 40.0))
        other = self.make(old="0", sell="0", category="Motor")
        self.assertEqual(self.suggest(other)["suggestion_mode"], "DEFAULT")

    def test_dismissed_is_not_a_positive_example(self):
        self.teach(9)
        rows = [self.make() for _ in range(5)]
        self.client.post(f"{self.URL}/dismiss", json={"ids": [r.id for r in rows]})
        rejected = [x for x in self.fresh(models.AgentFeedbackLog) if x.decision == "REJECTED"]
        self.assertEqual((len(rejected), any(x.was_corrected for x in rejected)), (5, False))
        self.assertEqual(al.category_margins(self.db, {"Fren"})["Fren"], (None, 9))

    def test_reverted_price_is_not_an_example(self):
        self.teach(10)
        self.assertEqual(al.category_margins(self.db, {"Fren"})["Fren"], (D("40.00"), 10))
        h = self.fresh(models.PriceHistory)[0]
        self.assertEqual(self.client.post(f"/api/pricing/price-history/{h.id}/revert").status_code, 200)
        self.assertEqual(al.category_margins(self.db, {"Fren"})["Fren"], (None, 9))

    def test_vat_basis_does_not_distort_learned_margin(self):
        row = self.make(old="100", new="100", avg="100", sell="150", with_vat=False)
        self.apply((row.id, 168))  # KDV dahil maliyet 120
        self.assertEqual(self.fresh(models.AgentFeedbackLog)[0].user_final_output["margin_percent"], "40.00")


class TestSecurityAndSchema(QueueBase):
    def test_non_admin_gets_403(self):
        row = self.make()
        self.user = self.staff
        calls = [("GET", ""), ("GET", "/count"), ("POST", ""), ("POST", "/suggest"), ("POST", "/apply"),
                 ("POST", "/dismiss"), ("POST", f"/{row.id}/apply"), ("POST", f"/{row.id}/dismiss")]
        for method, path in calls:
            for prefix in ("/api/sale-price-queue", "/sale-price-queue"):
                with self.subTest(f"{method} {prefix}{path}"):
                    self.assertEqual(self.client.request(method, prefix + path, json={}).status_code, 403)

    def test_main_app_publishes_routes(self):
        from main import app
        client = TestClient(app)  # lifespan başlatılmaz; token yoksa 401, yol yoksa 404
        for method, path in (("GET", "/api/sale-price-queue"), ("POST", "/sale-price-queue/apply"),
                             ("POST", "/api/sale-price-queue/1/dismiss/")):
            with self.subTest(path):
                self.assertEqual(client.request(method, path, json={}).status_code, 401)

    def test_postgresql_ddl_compiles(self):
        dialect = postgresql.dialect()
        table = models.SalePriceUpdateQueue.__table__
        sql = str(CreateTable(table).compile(dialect=dialect))
        for index in table.indexes:
            sql += str(CreateIndex(index).compile(dialect=dialect)) + "\n"
        for column in ("suggested_sell_price NUMERIC(10, 2)", "applied_sell_price NUMERIC(10, 2)", "reviewed_at TIMESTAMP WITH TIME ZONE"):
            self.assertIn(column, sql)
        self.assertIn("idx_sale_price_queue_status_created", sql)


if __name__ == "__main__":
    unittest.main()
