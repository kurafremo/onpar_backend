"""
OnPar <-> Toros Plaka Bazlı Çapraz İşlem Testleri
- POS satışına plaka yazma (tekli & toplu), plakaya göre satış defteri filtresi
- Plaka otomatik tamamlama (satış geçmişi + Toros aracı + açık iş emri rozeti)
- GET /api/toros/active-by-plate/{plate}, GET /api/toros/active-work-orders
- POST /api/toros/work-orders/{id}/transfer-parts (atomik iç transfer, çift stok düşümü yok)
İzole in-memory SQLite üzerinde çalışır. Çalıştırma: python -m unittest tests.test_plate_cross_shop -v
"""

import os
import sys
import unittest
from decimal import Decimal

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import models
from api.deps import display_vehicle_plate, get_current_user, normalize_vehicle_plate
from api.sales_router import sales_router
from api.toros_router import toros_router
from database import Base, get_db


class TestPlateCrossShop(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Base.metadata.create_all(bind=self.engine)
        self.db = self.SessionLocal()

        self.admin = models.User(username="patron_plaka", hashed_password="x", role="admin", is_active=True)
        self.filter_part = models.SparePart(
            name="Bosch Yağ Filtresi",
            brand="Bosch",
            barcode="8680000000017",
            stock_quantity=10,
            buy_price=Decimal("150.00"),
            sell_price=Decimal("300.00"),
            min_stock_alert=2,
        )
        self.pad_part = models.SparePart(
            name="Ön Fren Balatası",
            brand="TRW",
            stock_quantity=1,
            buy_price=Decimal("400.00"),
            sell_price=Decimal("750.50"),
            min_stock_alert=1,
        )
        self.db.add_all([self.admin, self.filter_part, self.pad_part])
        self.db.commit()
        for obj in (self.admin, self.filter_part, self.pad_part):
            self.db.refresh(obj)

        app = FastAPI()
        app.include_router(sales_router)
        app.include_router(toros_router)
        session_factory = self.SessionLocal
        admin = self.admin

        def override_get_db():
            s = session_factory()
            try:
                yield s
            finally:
                s.close()

        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_current_user] = lambda: admin
        self.client = TestClient(app)

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    # ------------------------------------------------------------------ helpers
    def _stock(self, part_id):
        s = self.SessionLocal()
        try:
            return s.get(models.SparePart, part_id).stock_quantity
        finally:
            s.close()

    def _open_work_order(self, plate="34 abc 123"):
        resp = self.client.post(
            "/api/toros/work-orders",
            json={
                "plate": plate,
                "vehicle_brand": "Fiat",
                "vehicle_model": "Egea",
                "guest_customer_name": "Mehmet Kaya",
                "complaints": "Periyodik bakım",
            },
        )
        self.assertEqual(resp.status_code, 201, resp.text)
        return resp.json()

    # -------------------------------------------------------------------- tests
    def test_plate_normalization_helpers(self):
        self.assertEqual(normalize_vehicle_plate(" 34 abc 123 "), "34ABC123")
        self.assertEqual(normalize_vehicle_plate("06-ıst-42"), "06IST42")
        self.assertIsNone(normalize_vehicle_plate("   "))
        self.assertEqual(display_vehicle_plate("34ABC123"), "34 ABC 123")
        self.assertEqual(display_vehicle_plate("06A1234"), "06 A 1234")

    def test_single_and_bulk_sale_store_plate_and_history_filter(self):
        r1 = self.client.post(
            "/api/sales",
            json={"spare_part_id": self.filter_part.id, "quantity": 1, "vehicle_plate": "34 abc 123"},
        )
        self.assertEqual(r1.status_code, 201, r1.text)
        self.assertEqual(r1.json()["vehicle_plate"], "34ABC123")

        r2 = self.client.post(
            "/api/sales/bulk",
            json={
                "vehicle_plate": "06 xyz 77",
                "buyer_name": "Ayşe Usta",
                "items": [{"spare_part_id": self.filter_part.id, "quantity": 2}],
            },
        )
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertEqual(r2.json()[0]["vehicle_plate"], "06XYZ77")
        self.assertEqual(r2.json()[0]["buyer_name"], "Ayşe Usta")

        # Eski istemci (plakasız) satış hâlâ çalışır — Sıfır Kırılma
        r3 = self.client.post("/api/sales/", json={"spare_part_id": self.filter_part.id, "quantity": 1})
        self.assertEqual(r3.status_code, 201, r3.text)
        self.assertIsNone(r3.json()["vehicle_plate"])

        all_hist = self.client.get("/api/sales/history").json()
        self.assertEqual(len(all_hist), 3)
        filtered = self.client.get("/api/sales/history", params={"plate": "34 ab"}).json()
        self.assertEqual([s["vehicle_plate"] for s in filtered], ["34ABC123"])
        # Legacy yol da aynı filtreyi destekler
        legacy = self.client.get("/sales/history", params={"plate": "06xyz"}).json()
        self.assertEqual(len(legacy), 1)

    def test_plate_suggestions_merge_sales_and_toros_with_active_badge(self):
        self.client.post(
            "/api/sales",
            json={"spare_part_id": self.filter_part.id, "quantity": 1, "vehicle_plate": "34ABC123"},
        )
        self._open_work_order("34 abc 123")
        self._open_work_order("34 abd 999")

        resp = self.client.get("/api/sales/plate-suggestions", params={"q": "34 ab"})
        self.assertEqual(resp.status_code, 200, resp.text)
        data = {s["plate"]: s for s in resp.json()}
        self.assertIn("34ABC123", data)
        self.assertIn("34ABD999", data)
        self.assertTrue(data["34ABC123"]["has_active_work_order"])
        self.assertEqual(data["34ABC123"]["sale_count"], 1)
        self.assertEqual(data["34ABC123"]["display_plate"], "34 ABC 123")
        self.assertEqual(data["34ABC123"]["vehicle_info"], "Fiat Egea")
        self.assertEqual(data["34ABD999"]["source"], "TOROS_VEHICLE")

    def test_active_by_plate_and_active_work_orders(self):
        none = self.client.get("/api/toros/active-by-plate/35 zz 1")
        self.assertEqual(none.status_code, 200)
        self.assertFalse(none.json()["has_active_work_order"])
        self.assertFalse(none.json()["vehicle_registered"])

        wo = self._open_work_order("34 abc 123")
        hit = self.client.get("/api/toros/active-by-plate/34abc123").json()
        self.assertTrue(hit["has_active_work_order"])
        self.assertTrue(hit["vehicle_registered"])
        self.assertEqual(hit["active_work_orders"][0]["id"], wo["id"])
        self.assertEqual(hit["display_plate"], "34 ABC 123")

        listed = self.client.get("/api/toros/active-work-orders", params={"q": "34 abc"}).json()
        self.assertEqual([o["id"] for o in listed], [wo["id"]])

        # İptal edilen iş emri artık aktif sayılmaz
        upd = self.client.put(f"/api/toros/work-orders/{wo['id']}/status", json={"status": "CANCELLED"})
        self.assertEqual(upd.status_code, 200, upd.text)
        after = self.client.get("/api/toros/active-by-plate/34ABC123").json()
        self.assertFalse(after["has_active_work_order"])
        self.assertEqual(self.client.get("/api/toros/active-work-orders").json(), [])

    def test_transfer_parts_is_atomic_and_snapshots_cost(self):
        wo = self._open_work_order()

        # Yetersiz stok (balata stok=1, talep=2) -> 400 ve HİÇBİR stok değişmez
        bad = self.client.post(
            f"/api/toros/work-orders/{wo['id']}/transfer-parts",
            json={
                "items": [
                    {"spare_part_id": self.filter_part.id, "quantity": 2},
                    {"spare_part_id": self.pad_part.id, "quantity": 2},
                ]
            },
        )
        self.assertEqual(bad.status_code, 400, bad.text)
        self.assertEqual(self._stock(self.filter_part.id), 10)
        self.assertEqual(self._stock(self.pad_part.id), 1)

        ok = self.client.post(
            f"/api/toros/work-orders/{wo['id']}/transfer-parts",
            json={
                "source": "ONPAR_POS",
                "items": [
                    {"spare_part_id": self.filter_part.id, "quantity": 1},
                    {"spare_part_id": self.filter_part.id, "quantity": 1},
                    {"spare_part_id": self.pad_part.id, "quantity": 1, "unit_price": 700.0},
                ],
            },
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        body = ok.json()
        self.assertEqual(body["transferred_count"], 2)  # aynı parça birleştirildi
        self.assertAlmostEqual(body["transferred_parts_total"], 1300.00, places=2)  # 2x300 + 700
        self.assertAlmostEqual(body["transferred_cost_total"], 700.00, places=2)  # 2x150 + 400
        self.assertAlmostEqual(body["grand_total"], 1300.00, places=2)
        self.assertEqual(body["vehicle_plate"], "34ABC123")
        self.assertEqual(self._stock(self.filter_part.id), 8)
        self.assertEqual(self._stock(self.pad_part.id), 0)

        s = self.SessionLocal()
        try:
            items = s.query(models.WorkOrderItem).filter_by(work_order_id=wo["id"]).all()
            self.assertTrue(all(i.stock_deducted for i in items))
            self.assertEqual({Decimal(str(i.unit_cost)) for i in items}, {Decimal("150.00"), Decimal("400.00")})
            # İç transfer perakende satış / kasa hareketi OLUŞTURMAZ
            self.assertEqual(s.query(models.SaleRecord).count(), 0)
        finally:
            s.close()

        # Parça bedeli OnPar kasasına tahsil edilince TOROS_VIRMAN kayıtları oluşur, stok ikinci kez düşmez
        pay = self.client.post(
            f"/api/toros/work-orders/{wo['id']}/payment",
            json={"amount": 1300.0, "payment_method": "Nakit", "target_register": "ONPAR_KASA"},
        )
        self.assertEqual(pay.status_code, 200, pay.text)
        self.assertEqual(self._stock(self.filter_part.id), 8)
        s = self.SessionLocal()
        try:
            virman = s.query(models.SaleRecord).filter_by(sale_type="TOROS_VIRMAN").all()
            self.assertEqual(len(virman), 2)
            self.assertTrue(all(v.vehicle_plate == "34ABC123" for v in virman))
        finally:
            s.close()

    def test_transfer_rejected_for_closed_or_missing_order(self):
        missing = self.client.post(
            "/api/toros/work-orders/9999/transfer-parts",
            json={"items": [{"spare_part_id": self.filter_part.id, "quantity": 1}]},
        )
        self.assertEqual(missing.status_code, 404)

        wo = self._open_work_order()
        self.client.put(f"/api/toros/work-orders/{wo['id']}/status", json={"status": "CANCELLED"})
        closed = self.client.post(
            f"/api/toros/work-orders/{wo['id']}/transfer-parts",
            json={"items": [{"spare_part_id": self.filter_part.id, "quantity": 1}]},
        )
        self.assertEqual(closed.status_code, 400)
        self.assertEqual(self._stock(self.filter_part.id), 10)


if __name__ == "__main__":
    unittest.main()
