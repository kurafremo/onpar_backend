"""
Toros iş emri düzenleme / silme / "Teslim Edildi" geri alma bütünlük testleri
+ OnPar barkod 404 ve yedek parça soft-delete testleri.

- Yanlışlıkla CLOSED -> IN_PROGRESS -> CLOSED döngüsünde kasa, stok, virman ve
  TOROS_VIRMAN satış kayıtları ÇİFT oluşmaz.
- Kapanış damgası (closed_at) yeniden açınca temizlenir, denetim kaydı yazılır.
- Yeniden açılmış iş emrinden kalem silinince stok iade edilir, TOROS_VIRMAN satışı arşivlenir.
- PUT /api/toros/work-orders/{id}: finansal olmayan alanlar düzenlenir, kasa değişmez.
- DELETE /api/toros/work-orders/{id}: tahsilatlı kayıt silinemez; tahsilatsız kayıt silinir ve stok iade edilir.
- GET /api/spare-parts/{barcode} kayıtsızda 404; DELETE soft-delete (barkod DEL_ öneki).
Çalıştırma: python -m unittest tests.test_work_order_edit_delete_reopen -v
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
from api.deps import get_current_user
from api.parts_router import parts_router
from api.sales_router import sales_router
from api.toros_router import toros_router
from database import Base, get_db


class TestWorkOrderEditDeleteReopen(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Base.metadata.create_all(bind=self.engine)
        db = self.SessionLocal()
        self.admin = models.User(username="patron_wo", hashed_password="x", role="admin", is_active=True)
        self.staff = models.User(username="personel_wo", hashed_password="x", role="staff", is_active=True)
        self.part = models.SparePart(
            name="Şanzıman Yağı İşçi Özel",
            brand="Castrol",
            barcode="8680000000999",
            stock_quantity=10,
            buy_price=Decimal("200.00"),
            sell_price=Decimal("500.00"),
            min_stock_alert=1,
        )
        db.add_all([self.admin, self.staff, self.part])
        db.commit()
        for o in (self.admin, self.staff, self.part):
            db.refresh(o)
        self.part_id = self.part.id
        db.close()

        app = FastAPI()
        app.include_router(parts_router)
        app.include_router(sales_router)
        app.include_router(toros_router)
        factory = self.SessionLocal

        def override_get_db():
            s = factory()
            try:
                yield s
            finally:
                s.close()

        self.current = self.admin
        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_current_user] = lambda: self.current
        self.client = TestClient(app)

    def tearDown(self):
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    # ------------------------------------------------------------------ helpers
    def _q(self, fn):
        s = self.SessionLocal()
        try:
            return fn(s)
        finally:
            s.close()

    def _stock(self):
        return self._q(lambda s: s.get(models.SparePart, self.part_id).stock_quantity)

    def _virman_sales(self, wo_id, include_deleted=False):
        def f(s):
            q = s.query(models.SaleRecord).filter(
                models.SaleRecord.work_order_id == wo_id,
                models.SaleRecord.sale_type == "TOROS_VIRMAN",
            )
            if not include_deleted:
                q = q.filter(models.SaleRecord.is_deleted == False)  # noqa: E712
            return q.count()

        return self._q(f)

    def _cash_count(self):
        return self._q(lambda s: s.query(models.CashTransaction).count())

    def _pending_virmans(self, wo_id):
        return self._q(
            lambda s: s.query(models.Intercompany_Transaction)
            .filter(
                models.Intercompany_Transaction.work_order_id == wo_id,
                models.Intercompany_Transaction.status == "PENDING_SETTLEMENT",
            )
            .all()
        )

    def _open_wo_with_part(self, qty=2, plate="34 trs 42"):
        r = self.client.post(
            "/api/toros/work-orders",
            json={"plate": plate, "vehicle_brand": "renault", "vehicle_model": "master ııı",
                  "guest_customer_name": "Ali Usta", "complaints": "Vites sert"},
        )
        self.assertEqual(r.status_code, 201, r.text)
        wo_id = r.json()["id"]
        r = self.client.post(
            f"/api/toros/work-orders/{wo_id}/items",
            json={"item_type": "PART", "spare_part_id": self.part_id, "description": "Şanzıman yağı",
                  "quantity": qty, "unit_price": 500.0},
        )
        self.assertEqual(r.status_code, 200, r.text)
        r2 = self.client.post(
            f"/api/toros/work-orders/{wo_id}/items",
            json={"item_type": "LABOR", "description": "İşçilik", "quantity": 1, "unit_price": 300.0},
        )
        self.assertEqual(r2.status_code, 200, r2.text)
        return wo_id, r.json()["id"]

    # -------------------------------------------------------------------- tests
    def test_reopen_after_close_does_not_duplicate_cash_stock_or_sales(self):
        wo_id, _ = self._open_wo_with_part(qty=2)
        self.assertEqual(self._stock(), 8)
        pay = self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={"amount": 1300.0, "payment_method": "Nakit", "target_register": "ONPAR_KASA", "close_order": True},
        )
        self.assertEqual(pay.status_code, 200, pay.text)
        cash_after_pay = self._cash_count()
        sales_after_pay = self._virman_sales(wo_id)
        pending_after_pay = sum(Decimal(str(t.amount)) for t in self._pending_virmans(wo_id))
        self.assertEqual(sales_after_pay, 1)

        # Yanlışlıkla teslim edildi -> geri al -> tekrar teslim et (iki tur)
        for _ in range(2):
            r = self.client.put(f"/api/toros/work-orders/{wo_id}/status", json={"status": "IN_PROGRESS"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIsNone(r.json().get("closed_at"))
            r = self.client.put(f"/api/toros/work-orders/{wo_id}/status", json={"status": "CLOSED"})
            self.assertEqual(r.status_code, 200, r.text)

        self.assertEqual(self._stock(), 8)
        self.assertEqual(self._cash_count(), cash_after_pay)
        self.assertEqual(self._virman_sales(wo_id), sales_after_pay)
        pending_now = sum(Decimal(str(t.amount)) for t in self._pending_virmans(wo_id))
        self.assertEqual(pending_now, pending_after_pay)
        reopen_logs = self._q(
            lambda s: s.query(models.AuditLog).filter(models.AuditLog.action == "WORK_ORDER_REOPENED").count()
        )
        self.assertEqual(reopen_logs, 2)

    def test_item_delete_after_reopen_restores_stock_and_voids_virman_sale(self):
        wo_id, part_item_id = self._open_wo_with_part(qty=2)
        self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={"amount": 1300.0, "payment_method": "Nakit", "target_register": "ONPAR_KASA", "close_order": True},
        )
        self.assertEqual(self._virman_sales(wo_id), 1)
        r = self.client.put(f"/api/toros/work-orders/{wo_id}/status", json={"status": "IN_PROGRESS"})
        self.assertEqual(r.status_code, 200, r.text)

        d = self.client.delete(f"/api/toros/work-orders/{wo_id}/items/{part_item_id}")
        self.assertEqual(d.status_code, 200, d.text)
        self.assertEqual(d.json()["voided_virman_sales"], 1)
        self.assertEqual(self._stock(), 10)
        self.assertEqual(self._virman_sales(wo_id), 0)
        # Parça kalmadığı için TOROS -> ONPAR bekleyen virman sıfırlanmalı
        pending = sum(
            Decimal(str(t.amount))
            for t in self._pending_virmans(wo_id)
            if t.source_company == "TOROS"
        )
        self.assertEqual(pending, Decimal("0"))

    def test_update_work_order_fields_without_touching_cash(self):
        wo_id, _ = self._open_wo_with_part()
        cash_before = self._cash_count()
        r = self.client.put(
            f"/api/toros/work-orders/{wo_id}",
            json={"complaint": "Vites geçişleri sert, yağ kaçağı", "mileage_in": 182000, "priority": "urgent"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["mileage_in"], 182000)
        self.assertEqual(body["priority"], "URGENT")
        self.assertEqual(self._cash_count(), cash_before)
        self.assertEqual(self._stock(), 8)
        # Eski /toros/... yolu da çalışır (PATCH)
        r2 = self.client.patch(f"/toros/work-orders/{wo_id}", json={"diagnosis": "Debriyaj seti"})
        self.assertEqual(r2.status_code, 200, r2.text)

    def test_closed_record_edit_requires_admin(self):
        wo_id, _ = self._open_wo_with_part()
        self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={"amount": 1300.0, "payment_method": "Nakit", "target_register": "ONPAR_KASA", "close_order": True},
        )
        self.current = self.staff
        r = self.client.put(f"/api/toros/work-orders/{wo_id}", json={"diagnosis": "x"})
        self.assertEqual(r.status_code, 403, r.text)
        self.current = self.admin
        r = self.client.put(f"/api/toros/work-orders/{wo_id}", json={"diagnosis": "Servis kaydı düzeltildi"})
        self.assertEqual(r.status_code, 200, r.text)

    def test_delete_blocked_when_paid_and_allowed_when_unpaid(self):
        paid_id, _ = self._open_wo_with_part(qty=1)
        self.client.post(
            f"/api/toros/work-orders/{paid_id}/payment",
            json={"amount": 100.0, "payment_method": "Nakit", "close_order": False},
        )
        r = self.client.delete(f"/api/toros/work-orders/{paid_id}")
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(self._stock(), 9)

        unpaid_id, _ = self._open_wo_with_part(qty=3, plate="06 dlt 77")
        self.assertEqual(self._stock(), 6)
        self.current = self.staff
        r = self.client.delete(f"/api/toros/work-orders/{unpaid_id}")
        self.assertEqual(r.status_code, 403, r.text)
        self.current = self.admin
        r = self.client.delete(f"/toros/work-orders/{unpaid_id}")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["restored_stock_units"], 3)
        self.assertEqual(self._stock(), 9)
        self.assertEqual(self.client.get(f"/api/toros/work-orders/{unpaid_id}").status_code, 404)
        r = self.client.delete(f"/api/toros/work-orders/{unpaid_id}")
        self.assertEqual(r.status_code, 404)

    def test_duplicate_open_work_order_for_same_plate_is_rejected(self):
        first, _ = self._open_wo_with_part(qty=1)
        dup = self.client.post(
            "/api/toros/work-orders",
            json={"plate": "34TRS42", "vehicle_brand": "Renault", "complaints": "Çift tıklama"},
        )
        self.assertEqual(dup.status_code, 409, dup.text)
        count = self._q(lambda s: s.query(models.WorkOrder).count())
        self.assertEqual(count, 1)
        # İlk iş emri kapandıktan sonra aynı plakaya yeni iş emri açılabilir
        self.client.put(f"/api/toros/work-orders/{first}/status", json={"status": "CANCELLED"})
        again = self.client.post("/api/toros/work-orders", json={"plate": "34 TRS 42"})
        self.assertEqual(again.status_code, 201, again.text)

    def test_barcode_lookup_404_and_part_soft_delete(self):
        r = self.client.get("/api/spare-parts/0000000000000")
        self.assertEqual(r.status_code, 404, r.text)
        r = self.client.get("/api/spare-parts/8680000000999")
        self.assertEqual(r.status_code, 200, r.text)
        self.current = self.staff
        self.assertEqual(self.client.delete(f"/api/spare-parts/{self.part_id}").status_code, 403)
        self.current = self.admin
        d = self.client.delete(f"/api/spare-parts/{self.part_id}")
        self.assertIn(d.status_code, (200, 204), d.text)
        self.assertEqual(self.client.get("/api/spare-parts/8680000000999").status_code, 404)
        row = self._q(lambda s: s.get(models.SparePart, self.part_id))
        self.assertIsNotNone(row, "Parça kalıcı silinmemeli (soft delete)")


if __name__ == "__main__":
    unittest.main()
