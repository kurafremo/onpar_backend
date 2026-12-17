"""
Faz 5.5 - Toros Tamirhane Bağımsız Servis CRM & Profesyonel Araç Kabul Backend Testleri
GÖREV 1 & GÖREV 2 doğrulaması (İzole in-memory SQLite üzerinde çalışır; canlı DB'ye dokunmaz).
Çalıştırma: python -m unittest tests/test_toros_crm.py -v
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
from database import Base, get_db
from api.deps import get_current_user
from api.toros_router import toros_router
from services.pdf_generator import build_toros_work_order_pdf_bytes


class TestTorosServiceCRM(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Base.metadata.create_all(bind=self.engine)

        self.db = self.SessionLocal()
        self.admin_user = models.User(
            username="patron_test",
            hashed_password="x",
            role="admin",
            is_active=True,
        )
        self.mech_user = models.User(
            username="ahmet_usta",
            hashed_password="x",
            role="mechanic",
            is_active=True,
        )
        self.test_part = models.SparePart(
            name="Bosch Yağ Filtresi",
            brand="Bosch",
            oem_code="OEM-YF-01",
            stock_quantity=10,
            buy_price=Decimal("150.00"),
            sell_price=Decimal("300.00"),
            min_stock_alert=2,
        )
        self.db.add_all([self.admin_user, self.mech_user, self.test_part])
        self.db.commit()
        self.db.refresh(self.admin_user)
        self.db.refresh(self.mech_user)
        self.db.refresh(self.test_part)

        app = FastAPI()
        app.include_router(toros_router)

        session_factory = self.SessionLocal
        current_admin = self.admin_user

        def override_get_db():
            s = session_factory()
            try:
                yield s
            finally:
                s.close()

        def override_current_user():
            return current_admin

        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_current_user] = override_current_user
        self.client = TestClient(app)

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_guest_walkin_work_order_and_lookup_not_found(self):
        # 1. Kayıtsız plaka lookup -> found=False dönmeli
        lk = self.client.get("/api/toros/vehicles/lookup/34 tor 555")
        self.assertEqual(lk.status_code, 200)
        self.assertFalse(lk.json()["found"])
        self.assertEqual(lk.json()["plate"], "34TOR555")

        # 2. Müşteri seçmeden (toros_customer_id=None, customer_id=None) ACİL iş emri aç
        resp = self.client.post(
            "/api/toros/work-orders",
            json={
                "plate": "34 tor 555",
                "vehicle_brand": "Renault",
                "vehicle_model": "Megane IV",
                "vehicle_year": 2021,
                "vehicle_vin": "VF1RFB00123456789",
                "vehicle_fuel_type": "Dizel",
                "mileage_in": 112500,
                "priority": "URGENT",
                "delivered_by_name": "Ali Sürücü",
                "delivered_by_phone": "0555 222 33 44",
                "estimated_delivery_at": "2026-11-22T17:00:00Z",
                "service_type": "PERIYODIK_BAKIM",
                "fuel_level": "HALF",
                "assigned_mechanic_id": self.mech_user.id,
                "complaints": "10 bin bakım ve ön fren sesi",
            },
        )
        self.assertEqual(resp.status_code, 201, resp.text)
        data = resp.json()
        self.assertEqual(data["plate_number"], "34TOR555")
        self.assertTrue(data["is_guest_customer"])
        self.assertIsNone(data["customer_id"])
        self.assertIsNone(data["toros_customer_id"])
        self.assertEqual(data["priority"], "URGENT")
        self.assertEqual(data["delivered_by_name"], "Ali Sürücü")
        self.assertEqual(data["mechanic_name"], "ahmet_usta")

        # 3. Parça (PART) ve İşçilik (LABOR) ekle
        wo_id = data["id"]
        p_resp = self.client.post(
            f"/api/toros/work-orders/{wo_id}/items",
            json={
                "item_type": "PART",
                "spare_part_id": self.test_part.id,
                "description": "Bosch Yağ Filtresi",
                "quantity": 1,
                "unit_price": 300.0,
            },
        )
        self.assertEqual(p_resp.status_code, 200, p_resp.text)

        l_resp = self.client.post(
            f"/api/toros/work-orders/{wo_id}/items",
            json={
                "item_type": "LABOR",
                "description": "Periyodik Bakım İşçiliği",
                "quantity": 1,
                "unit_price": 2200.0,
            },
        )
        self.assertEqual(l_resp.status_code, 200, l_resp.text)

        # 4. Misafir araç Açık Hesap kapatmaya izin vermemeli
        bad_pay = self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={"amount": 2500.0, "payment_method": "Açık Hesap", "close_order": True},
        )
        self.assertEqual(bad_pay.status_code, 400)

        # 5. Nakit tahsilat TOROS_KASA'ya işlemeli ve işi kapatmalı
        ok_pay = self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={"amount": 2500.0, "payment_method": "Nakit", "close_order": True},
        )
        self.assertEqual(ok_pay.status_code, 200, ok_pay.text)
        pay_data = ok_pay.json()
        self.assertEqual(pay_data["payment_status"], "PAID")
        self.assertEqual(pay_data["work_order_status"], "CLOSED")
        self.assertEqual(pay_data["toros_kasa_new_balance"], 2500.0)

        # 6. PDF üretimi hatasız çalışmalı
        db = self.SessionLocal()
        try:
            wo = db.query(models.WorkOrder).filter(models.WorkOrder.id == wo_id).first()
            pdf_buf = build_toros_work_order_pdf_bytes(wo)
            self.assertGreater(len(pdf_buf.getvalue()), 500)
        finally:
            db.close()

    def test_toros_customer_lookup_history_and_km_update(self):
        # 1. Hızlı TorosCustomer (COMPANY) oluştur + ?q= ile ara
        c_resp = self.client.post(
            "/api/toros/customers",
            json={
                "customer_type": "COMPANY",
                "full_name": "Yılmaz Lojistik A.Ş.",
                "phone": "0532 999 88 77",
                "tax_number": "1234567890",
                "email": "filo@yilmaz.com",
                "notes": "Filo müşterisi",
            },
        )
        self.assertEqual(c_resp.status_code, 201, c_resp.text)
        tc = c_resp.json()
        self.assertEqual(tc["customer_type"], "COMPANY")
        tc_id = tc["id"]

        search_c = self.client.get("/api/toros/customers", params={"q": "Yılmaz"})
        self.assertEqual(search_c.status_code, 200)
        self.assertEqual(len(search_c.json()), 1)

        # 2. İlk iş emri: 06 ABC 99 (85.000 km) -> toros_vehicles otomatik oluşmalı
        wo1_resp = self.client.post(
            "/api/toros/work-orders",
            json={
                "plate": "06 abc 99",
                "toros_customer_id": tc_id,
                "vehicle_brand": "Ford",
                "vehicle_model": "Transit",
                "vehicle_year": 2022,
                "vehicle_vin": "WF0XXXTTFX1234567",
                "vehicle_fuel_type": "Dizel",
                "mileage_in": 85000,
                "complaints": "Enjektör arızası",
            },
        )
        self.assertEqual(wo1_resp.status_code, 201, wo1_resp.text)
        wo1 = wo1_resp.json()
        self.assertIsNone(wo1["customer_id"])
        self.assertEqual(wo1["toros_customer_id"], tc_id)

        self.client.post(
            f"/api/toros/work-orders/{wo1['id']}/items",
            json={"item_type": "LABOR", "description": "Enjektör Revizyon", "quantity": 1, "unit_price": 4000.0},
        )
        # Açık Hesap kapat -> toros_customers.balance = 4000
        pay1 = self.client.post(
            f"/api/toros/work-orders/{wo1['id']}/payment",
            json={"amount": 4000.0, "payment_method": "Açık Hesap", "close_order": True},
        )
        self.assertEqual(pay1.status_code, 200, pay1.text)
        self.assertEqual(pay1.json()["toros_customer_new_balance"], 4000.0)

        # 3. İkinci ziyaret: aynı plaka 95.500 km -> last_km otomatik güncellenmeli
        wo2_resp = self.client.post(
            "/api/toros/work-orders",
            json={
                "plate": "06 ABC 99",
                "mileage_in": 95500,
                "priority": "URGENT",
                "complaints": "Yağ bakımı",
            },
        )
        self.assertEqual(wo2_resp.status_code, 201, wo2_resp.text)
        wo2 = wo2_resp.json()
        # Kayıtlı aracın sahibini otomatik eşleştirmiş olmalı!
        self.assertEqual(wo2["toros_customer_id"], tc_id)

        self.client.post(
            f"/api/toros/work-orders/{wo2['id']}/items",
            json={
                "item_type": "PART",
                "spare_part_id": self.test_part.id,
                "description": "Bosch Yağ Filtresi",
                "quantity": 1,
                "unit_price": 300.0,
            },
        )

        # 4. Akıllı Plaka Lookup: GET /api/toros/vehicles/lookup/06 abc 99
        lookup_resp = self.client.get("/api/toros/vehicles/lookup/06 abc 99")
        self.assertEqual(lookup_resp.status_code, 200, lookup_resp.text)
        lk = lookup_resp.json()
        self.assertTrue(lk["found"])
        self.assertEqual(lk["plate"], "06ABC99")
        self.assertEqual(lk["last_km"], 95500)
        self.assertEqual(lk["total_visits"], 2)
        self.assertEqual(lk["toros_customer"]["id"], tc_id)
        self.assertEqual(lk["last_work_order"]["id"], wo2["id"])

        # 5. Kronolojik Servis Geçmişi: GET /api/toros/vehicles/06ABC99/history
        hist_resp = self.client.get("/api/toros/vehicles/06ABC99/history")
        self.assertEqual(hist_resp.status_code, 200, hist_resp.text)
        hist = hist_resp.json()
        self.assertEqual(hist["total_visits"], 2)
        self.assertEqual(hist["total_spent"], 4300.0)
        self.assertEqual(len(hist["work_orders"]), 2)
        # Yeniden eskiye sıralı olmalı (wo2 önce, wo1 sonra)
        self.assertEqual(hist["work_orders"][0]["id"], wo2["id"])
        self.assertEqual(hist["work_orders"][0]["items"][0]["item_type"], "PART")
        self.assertEqual(hist["work_orders"][1]["id"], wo1["id"])
        self.assertEqual(hist["work_orders"][1]["items"][0]["item_type"], "LABOR")

        # 6. Araç arama (?q=Transit veya ?q=Yılmaz)
        veh_search = self.client.get("/api/toros/vehicles", params={"q": "Yılmaz"})
        self.assertEqual(veh_search.status_code, 200)
        self.assertEqual(len(veh_search.json()), 1)

        # 7. Toros müşteri cari tahsilatı (1500 TL Nakit -> kalan bakiye 2500)
        tx_resp = self.client.post(
            f"/api/toros/customers/{tc_id}/transactions",
            json={"transaction_type": "TAHSILAT", "amount": 1500.0, "payment_method": "Nakit"},
        )
        self.assertEqual(tx_resp.status_code, 201)
        detail = self.client.get(f"/api/toros/customers/{tc_id}").json()
        self.assertEqual(detail["balance"], 2500.0)


if __name__ == "__main__":
    unittest.main()
