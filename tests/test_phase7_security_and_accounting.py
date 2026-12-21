r"""
Faz 7: Kurumsal Kalite, Güvenlik, Muhasebe & Çift Kasa Virman Doğrulama Testleri
Çalıştırma: .\.venv\Scripts\python.exe -m unittest discover -s tests -v
"""

import os
import sys
import unittest
from decimal import Decimal
from unittest.mock import patch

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
from api.executive_router import executive_router
from api.pricing_router import pricing_router
from api.toros_router import toros_router
from config.settings import settings
from database import Base, get_db
from services.pdf_generator import build_onpar_sales_receipt_pdf_bytes
from services.pdf_service import build_customer_form, render_customer_pdf


class TestPhase7SecurityAndAccounting(unittest.TestCase):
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
            username="patron_f7",
            hashed_password="x",
            role="patron",
            is_active=True,
        )
        self.staff_user = models.User(
            username="satis_personel",
            hashed_password="x",
            role="parts_sales",
            is_active=True,
        )
        self.mech_user = models.User(
            username="usta_mehmet",
            hashed_password="x",
            role="mechanic",
            is_active=True,
        )
        self.part = models.SparePart(
            name="Bosch & Valeo <Orijinal> Balata",
            brand="Bosch",
            oem_code="F7-OEM-01",
            stock_quantity=10,
            min_stock_alert=2,
            buy_price=Decimal("400.00"),
            sell_price=Decimal("750.00"),
            proposed_buy_price=Decimal("420.00"),
            needs_manual_review=True,
        )
        self.toros_customer = models.TorosCustomer(
            customer_type="COMPANY",
            full_name="A & B Lojistik <Filo>",
            phone="05320001122",
            balance=Decimal("0.00"),
        )
        self.db.add_all([self.admin_user, self.staff_user, self.mech_user, self.part, self.toros_customer])
        self.db.commit()
        for obj in [self.admin_user, self.staff_user, self.mech_user, self.part, self.toros_customer]:
            self.db.refresh(obj)

        self.app = FastAPI()
        self.app.include_router(toros_router)
        self.app.include_router(executive_router)
        self.app.include_router(pricing_router)

        session_factory = self.SessionLocal
        self._active_user = self.admin_user

        def override_get_db():
            s = session_factory()
            try:
                yield s
            finally:
                s.close()

        def override_current_user():
            return self._active_user

        self.app.dependency_overrides[get_db] = override_get_db
        self.app.dependency_overrides[get_current_user] = override_current_user
        self.client = TestClient(self.app)

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_rbac_blocks_staff_from_price_approval_and_virman_settlement(self):
        self._active_user = self.staff_user

        r1 = self.client.get("/api/spare-parts/pending-approvals")
        self.assertEqual(r1.status_code, 403)
        r2 = self.client.post(f"/api/spare-parts/approve-price/{self.part.id}")
        self.assertEqual(r2.status_code, 403)
        r3 = self.client.post(f"/api/spare-parts/reject-price/{self.part.id}")
        self.assertEqual(r3.status_code, 403)
        r4 = self.client.get("/api/toros/intercompany-transactions")
        self.assertEqual(r4.status_code, 403)
        r5 = self.client.post("/api/toros/intercompany-transactions/1/settle")
        self.assertEqual(r5.status_code, 403)

    def test_internal_parts_usage_auto_virman_and_double_kasa_conservation(self):
        # 1. İş emri aç + OnPar parçası (2 x 750 = 1500 TL) + İşçilik (1000 TL) = 2500 TL
        wo_resp = self.client.post(
            "/api/toros/work-orders",
            json={
                "plate": "34 F7 001",
                "toros_customer_id": self.toros_customer.id,
                "vehicle_brand": "Fiat",
                "vehicle_model": "Egea",
            },
        )
        self.assertEqual(wo_resp.status_code, 201, wo_resp.text)
        wo_id = wo_resp.json()["id"]

        # Ondalıklı parça miktarı reddedilmeli (ACC-09)
        frac_resp = self.client.post(
            f"/api/toros/work-orders/{wo_id}/items",
            json={
                "item_type": "PART",
                "spare_part_id": self.part.id,
                "description": self.part.name,
                "quantity": 0.4,
                "unit_price": 750.0,
            },
        )
        self.assertEqual(frac_resp.status_code, 400)

        p_resp = self.client.post(
            f"/api/toros/work-orders/{wo_id}/items",
            json={
                "item_type": "PART",
                "spare_part_id": self.part.id,
                "description": self.part.name,
                "quantity": 2,
                "unit_price": 750.0,
            },
        )
        self.assertEqual(p_resp.status_code, 200, p_resp.text)
        l_resp = self.client.post(
            f"/api/toros/work-orders/{wo_id}/items",
            json={
                "item_type": "LABOR",
                "description": "Fren Bakım İşçiliği",
                "quantity": 1,
                "unit_price": 1000.0,
            },
        )
        self.assertEqual(l_resp.status_code, 200, l_resp.text)

        # 2. Nakit tahsilat: 2500 TL TOROS_KASA'ya girer + 1500 TL otomatik INTERNAL_PARTS_USAGE_VIRMAN oluşur!
        pay_resp = self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={"amount": 2500.0, "payment_method": "Nakit", "close_order": True},
        )
        self.assertEqual(pay_resp.status_code, 200, pay_resp.text)
        self.assertAlmostEqual(pay_resp.json()["toros_kasa_new_balance"], 2500.0, places=2)

        # Executive summary kontrolü (mahsup öncesi)
        sum_before = self.client.get("/api/executive/summary", params={"period": "today"}).json()
        self.assertAlmostEqual(sum_before["intercompany"]["toros_kasa_balance"], 2500.0, places=2)
        self.assertAlmostEqual(sum_before["intercompany"]["onpar_kasa_balance"], 0.0, places=2)
        self.assertAlmostEqual(sum_before["intercompany"]["total_cash_balance"], 2500.0, places=2)
        self.assertAlmostEqual(sum_before["intercompany"]["pending_settlement_total"], 1500.0, places=2)
        self.assertAlmostEqual(sum_before["intercompany"]["toros_net_cash_after_virman"], 1000.0, places=2)
        net_pos_before = sum_before["consolidated"]["net_working_position"]

        # 3. Mahsuplaştırma sonrası: TOROS_KASA=1000, ONPAR_KASA=1500, toplam nakit ve net pozisyon %100 KORUNUR!
        settle_resp = self.client.post("/api/executive/intercompany/settle-all")
        self.assertEqual(settle_resp.status_code, 200, settle_resp.text)
        self.assertEqual(settle_resp.json()["settled_count"], 1)
        self.assertAlmostEqual(settle_resp.json()["toros_kasa_new_balance"], 1000.0, places=2)
        self.assertAlmostEqual(settle_resp.json()["onpar_kasa_new_balance"], 1500.0, places=2)

        sum_after = self.client.get("/api/executive/summary", params={"period": "today"}).json()
        self.assertAlmostEqual(sum_after["intercompany"]["total_cash_balance"], 2500.0, places=2)
        self.assertAlmostEqual(sum_after["consolidated"]["net_working_position"], net_pos_before, places=2)

    def test_work_order_cancellation_restores_onpar_stock_and_blocks_reopen(self):
        wo_resp = self.client.post(
            "/api/toros/work-orders",
            json={"plate": "34 CNCL 99", "vehicle_brand": "Ford", "vehicle_model": "Focus"},
        )
        wo_id = wo_resp.json()["id"]

        self.client.post(
            f"/api/toros/work-orders/{wo_id}/items",
            json={
                "item_type": "PART",
                "spare_part_id": self.part.id,
                "description": self.part.name,
                "quantity": 3,
                "unit_price": 750.0,
            },
        )
        # Stok 10 -> 7 olmalı
        s = self.SessionLocal()
        self.assertEqual(s.query(models.SparePart).filter(models.SparePart.id == self.part.id).first().stock_quantity, 7)
        s.close()

        # İptal et -> stok 7 -> 10 iade edilmeli!
        cancel_resp = self.client.put(
            f"/api/toros/work-orders/{wo_id}/status",
            json={"status": "CANCELLED"},
        )
        self.assertEqual(cancel_resp.status_code, 200, cancel_resp.text)
        s = self.SessionLocal()
        self.assertEqual(s.query(models.SparePart).filter(models.SparePart.id == self.part.id).first().stock_quantity, 10)
        s.close()

        # İptal edilmiş iş emri tekrar açılamaz ve ödeme alamaz
        reopen = self.client.put(f"/api/toros/work-orders/{wo_id}/status", json={"status": "IN_PROGRESS"})
        self.assertEqual(reopen.status_code, 400)
        pay_cancelled = self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={"amount": 100.0, "payment_method": "Nakit"},
        )
        self.assertEqual(pay_cancelled.status_code, 400)

    def test_on_account_work_order_payoff_decrements_customer_balance_and_blocks_duplicate(self):
        wo_resp = self.client.post(
            "/api/toros/work-orders",
            json={
                "plate": "06 CARI 44",
                "toros_customer_id": self.toros_customer.id,
                "vehicle_brand": "Renault",
                "vehicle_model": "Clio",
            },
        )
        wo_id = wo_resp.json()["id"]
        self.client.post(
            f"/api/toros/work-orders/{wo_id}/items",
            json={"item_type": "LABOR", "description": "Debriyaj Değişimi", "quantity": 1, "unit_price": 2000.0},
        )

        # 1. Açık Hesap -> bakiye 2000 TL
        p1 = self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={"amount": 2000.0, "payment_method": "Açık Hesap", "close_order": False},
        )
        self.assertEqual(p1.status_code, 200, p1.text)
        self.assertAlmostEqual(p1.json()["toros_customer_new_balance"], 2000.0, places=2)

        # 2. Tekrar Açık Hesap gönderilirse mükerrer borçlandırma engellenmeli (400)
        p_dup = self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={"amount": 2000.0, "payment_method": "Açık Hesap", "close_order": False},
        )
        self.assertEqual(p_dup.status_code, 400)

        # 3. Nakit tahsilat geldiğinde cariden 2000 TL düşülmeli (bakiye 0 TL!)
        p_cash = self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={"amount": 2000.0, "payment_method": "Nakit", "close_order": True},
        )
        self.assertEqual(p_cash.status_code, 200, p_cash.text)
        self.assertAlmostEqual(p_cash.json()["toros_customer_new_balance"], 0.0, places=2)

    def test_pdf_generator_escapes_xml_special_characters_safely(self):
        wo = models.WorkOrder(
            id=1,
            order_number="TOROS-2026-9999",
            vehicle_plate="34XML123",
            status="IN_PROGRESS",
            complaints="Müşteri: A & B <fren> sesi > normal",
            diagnosis="Balata <2mm> & disk değişimi",
            total_parts_amount=Decimal("750.00"),
            total_labor_amount=Decimal("0.00"),
            discount_amount=Decimal("0.00"),
            total_cost=Decimal("750.00"),
            grand_total=Decimal("750.00"),
        )
        wo.toros_customer = self.toros_customer
        wo.items = [
            models.WorkOrderItem(
                id=1,
                work_order_id=1,
                item_type="PART",
                description="Bosch & Valeo <Orijinal> Balata",
                quantity=Decimal("1.00"),
                unit_price=Decimal("750.00"),
                total_price=Decimal("750.00"),
            )
        ]
        pdf_wo = render_customer_pdf(build_customer_form(wo))
        self.assertTrue(pdf_wo.startswith(b"%PDF"))

        cust = models.Customer(name="Kaya & Demir <Oto>", company_name="K&D Ltd.")
        sale = models.SaleRecord(
            id=10,
            part_name="Bosch & Valeo <Balata>",
            quantity=1,
            unit_price=Decimal("750.00"),
            total_price=Decimal("750.00"),
            payment_method="Nakit",
        )
        pdf_sale = build_onpar_sales_receipt_pdf_bytes([sale], customer=cust)
        self.assertTrue(pdf_sale.getvalue().startswith(b"%PDF"))


if __name__ == "__main__":
    unittest.main()
