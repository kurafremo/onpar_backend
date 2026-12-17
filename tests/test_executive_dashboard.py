"""
Faz 6 - Patron Ekranı (Executive Dashboard) Backend Unit Testleri
GÖREV 1 kapsamındaki tüm uç noktaların doğrulaması:
- RBAC (sadece patron/admin erişimi, mechanic/parts_sales 403)
- GET /api/executive/summary?period=today|week|month|all (Decimal hassasiyetle)
- GET /api/executive/charts/revenue?days=7|30
- GET /api/executive/alerts (pending_virmans, awaiting_payment_work_orders, critical_stock_parts)
- Tek tuşla settle (POST /api/toros/intercompany-transactions/{tx_id}/settle) & settle-all & manual-virman
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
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
from api.executive_router import executive_router
from api.toros_router import toros_router
from database import Base, get_db


class TestExecutiveDashboard(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Base.metadata.create_all(bind=self.engine)

        self.db = self.SessionLocal()
        now = datetime.now(timezone.utc)
        yesterday = now - timedelta(days=1)

        # Kullanıcılar (Patron + Mechanic)
        self.admin_user = models.User(
            username="patron_boss",
            hashed_password="x",
            role="patron",
            is_active=True,
        )
        self.mech_user = models.User(
            username="usta_ali",
            hashed_password="x",
            role="mechanic",
            is_active=True,
        )
        self.db.add_all([self.admin_user, self.mech_user])
        self.db.flush()

        # Tedarikçi & Yedek Parçalar
        self.supplier = models.Supplier(
            name="Bosch Türkiye",
            balance=Decimal("12000.00"),
        )
        self.db.add(self.supplier)
        self.db.flush()

        self.part_ok = models.SparePart(
            name="Bosch Fren Balatası",
            brand="Bosch",
            oem_code="OEM-FB-01",
            stock_quantity=10,
            min_stock_alert=3,
            buy_price=Decimal("400.00"),
            sell_price=Decimal("700.00"),
            supplier_id=self.supplier.id,
        )
        self.part_critical = models.SparePart(
            name="Valeo Debriyaj Seti",
            brand="Valeo",
            oem_code="OEM-DS-02",
            stock_quantity=2,
            min_stock_alert=5,
            buy_price=Decimal("2000.00"),
            sell_price=Decimal("3200.00"),
        )
        self.part_zero = models.SparePart(
            name="Mann Yağ Filtresi",
            brand="Mann",
            oem_code="OEM-YF-03",
            stock_quantity=0,
            min_stock_alert=5,
            buy_price=Decimal("150.00"),
            sell_price=Decimal("300.00"),
        )
        self.db.add_all([self.part_ok, self.part_critical, self.part_zero])
        self.db.flush()

        # OnPar Müşteri & Satışlar (bugün + dün)
        self.onpar_customer = models.Customer(
            name="Kaya Oto",
            onpar_balance=Decimal("4500.50"),
            toros_balance=Decimal("0.00"),
        )
        self.db.add(self.onpar_customer)
        self.db.flush()

        self.sale_today_cash = models.SaleRecord(
            spare_part_id=self.part_ok.id,
            part_name=self.part_ok.name,
            quantity=2,
            unit_price=Decimal("700.25"),
            total_price=Decimal("1400.50"),
            payment_method="Nakit",
            sale_date=now,
            user_id=self.admin_user.id,
        )
        self.sale_today_credit = models.SaleRecord(
            spare_part_id=self.part_critical.id,
            part_name=self.part_critical.name,
            quantity=1,
            unit_price=Decimal("3200.00"),
            total_price=Decimal("3200.00"),
            payment_method="Açık Hesap",
            customer_id=self.onpar_customer.id,
            sale_date=now,
            user_id=self.admin_user.id,
        )
        self.sale_yesterday = models.SaleRecord(
            spare_part_id=self.part_ok.id,
            part_name=self.part_ok.name,
            quantity=1,
            unit_price=Decimal("700.00"),
            total_price=Decimal("700.00"),
            payment_method="Kredi Kartı",
            sale_date=yesterday,
            user_id=self.admin_user.id,
        )
        self.db.add_all([self.sale_today_cash, self.sale_today_credit, self.sale_yesterday])

        # Toros CRM Müşteri, Araç & İş Emirleri
        self.toros_customer = models.TorosCustomer(
            customer_type="INDIVIDUAL",
            full_name="Mehmet Yılmaz",
            phone="05321112233",
            balance=Decimal("1800.25"),
            linked_onpar_customer_id=self.onpar_customer.id,
        )
        self.db.add(self.toros_customer)
        self.db.flush()

        self.toros_vehicle = models.TorosVehicle(
            plate="34PATRON1",
            toros_customer_id=self.toros_customer.id,
            brand="Volkswagen",
            model="Passat",
            year=2022,
            last_km=74000,
        )
        self.db.add(self.toros_vehicle)
        self.db.flush()

        self.wo_closed_today = models.WorkOrder(
            order_number="TOROS-2026-0001",
            vehicle_id=self.toros_vehicle.id,
            vehicle_plate="34PATRON1",
            toros_customer_id=self.toros_customer.id,
            status="CLOSED",
            total_parts_amount=Decimal("1000.25"),
            total_labor_amount=Decimal("2500.50"),
            grand_total=Decimal("3500.75"),
            total_cost=Decimal("3500.75"),
            paid_amount=Decimal("3500.75"),
            payment_status="PAID",
            closed_at=now,
            created_at=now,
        )
        self.wo_awaiting = models.WorkOrder(
            order_number="TOROS-2026-0002",
            vehicle_id=self.toros_vehicle.id,
            vehicle_plate="34PATRON1",
            toros_customer_id=self.toros_customer.id,
            status="AWAITING_PAYMENT",
            priority="URGENT",
            total_parts_amount=Decimal("500.00"),
            total_labor_amount=Decimal("1500.00"),
            grand_total=Decimal("2000.00"),
            total_cost=Decimal("2000.00"),
            paid_amount=Decimal("500.00"),
            payment_status="PARTIAL",
            created_at=now,
        )
        self.db.add_all([self.wo_closed_today, self.wo_awaiting])
        self.db.flush()

        # Bugün Toros müşteri tahsilatı
        self.db.add(
            models.TorosCustomerTransaction(
                toros_customer_id=self.toros_customer.id,
                work_order_id=self.wo_closed_today.id,
                transaction_type="TAHSILAT",
                amount=Decimal("3500.75"),
                payment_method="Nakit",
                created_at=now,
            )
        )

        # Toros Kasa & Virmanlar (2 bekleyen, 1 bugün mahsuplaşılmış)
        self.toros_kasa = models.Toros_Kasa(
            name="TOROS_KASA",
            balance=Decimal("8500.00"),
            currency="TRY",
        )
        self.db.add(self.toros_kasa)
        self.db.flush()

        self.ic_pending_1 = models.Intercompany_Transaction(
            source_company="TOROS",
            target_company="ONPAR",
            transaction_type="CROSS_COMPANY_COLLECTION_VIRMAN",
            customer_id=self.onpar_customer.id,
            amount=Decimal("1500.50"),
            payment_method="Nakit",
            status="PENDING_SETTLEMENT",
            description="Kaya Oto virman 1",
            created_by_user_id=self.admin_user.id,
            created_at=now,
        )
        self.ic_pending_2 = models.Intercompany_Transaction(
            source_company="TOROS",
            target_company="ONPAR",
            transaction_type="CROSS_COMPANY_COLLECTION_VIRMAN",
            customer_id=self.onpar_customer.id,
            amount=Decimal("1000.00"),
            payment_method="Kredi Kartı",
            status="PENDING_SETTLEMENT",
            description="Kaya Oto virman 2",
            created_by_user_id=self.admin_user.id,
            created_at=now,
        )
        self.ic_settled_today = models.Intercompany_Transaction(
            source_company="TOROS",
            target_company="ONPAR",
            transaction_type="CROSS_COMPANY_COLLECTION_VIRMAN",
            customer_id=self.onpar_customer.id,
            amount=Decimal("900.00"),
            payment_method="Nakit",
            status="SETTLED",
            settled_at=now,
            settled_by_user_id=self.admin_user.id,
            created_at=now,
        )
        self.db.add_all([self.ic_pending_1, self.ic_pending_2, self.ic_settled_today])
        self.db.commit()

        # FastAPI TestClient
        self.app = FastAPI()
        self.app.include_router(executive_router)
        self.app.include_router(toros_router)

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

    def test_rbac_blocks_non_admin_user(self):
        self._active_user = self.mech_user
        self.assertEqual(self.client.get("/api/executive/summary").status_code, 403)
        self.assertEqual(self.client.get("/api/executive/charts/revenue?days=7").status_code, 403)
        self.assertEqual(self.client.get("/api/executive/alerts").status_code, 403)
        self.assertEqual(self.client.post("/api/executive/intercompany/settle-all").status_code, 403)

    def test_executive_summary_decimal_precision_and_periods(self):
        resp = self.client.get("/api/executive/summary", params={"period": "today"})
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()

        self.assertEqual(data["period"], "today")
        # OnPar bugün: 1400.50 + 3200.00 = 4600.50
        self.assertAlmostEqual(data["onpar"]["period_revenue"], 4600.50, places=2)
        self.assertAlmostEqual(data["onpar"]["customers_receivable"], 4500.50, places=2)
        # Stok değeri: 10*400 + 2*2000 = 8000 (maliyet), 10*700 + 2*3200 = 13400 (satış)
        self.assertAlmostEqual(data["onpar"]["inventory_cost_value"], 8000.0, places=2)
        self.assertAlmostEqual(data["onpar"]["inventory_retail_value"], 13400.0, places=2)
        self.assertEqual(data["onpar"]["low_stock_total_count"], 2)

        # Toros bugün: 3500.75 (parça 1000.25 + işçilik 2500.50)
        self.assertAlmostEqual(data["toros"]["period_revenue"], 3500.75, places=2)
        self.assertAlmostEqual(data["toros"]["period_parts_revenue"], 1000.25, places=2)
        self.assertAlmostEqual(data["toros"]["period_labor_revenue"], 2500.50, places=2)
        self.assertAlmostEqual(data["toros"]["period_collected_amount"], 3500.75, places=2)
        self.assertEqual(data["toros"]["active_work_orders_count"], 1)
        self.assertEqual(data["toros"]["urgent_active_count"], 1)
        self.assertEqual(data["toros"]["awaiting_payment_count"], 1)
        self.assertAlmostEqual(data["toros"]["toros_customers_receivable"], 1800.25, places=2)

        # Çift Kasa & Mahsuplaşma
        self.assertAlmostEqual(data["intercompany"]["toros_kasa_balance"], 8500.0, places=2)
        self.assertAlmostEqual(data["intercompany"]["pending_settlement_total"], 2500.50, places=2)
        self.assertEqual(data["intercompany"]["pending_settlement_count"], 2)
        self.assertAlmostEqual(data["intercompany"]["settled_today_total"], 900.0, places=2)
        self.assertAlmostEqual(data["intercompany"]["toros_net_cash_after_virman"], 5999.50, places=2)

        # Week dönemine geçildiğinde dünkü 700 TL satış da dahil olmalı -> 5300.50
        week_resp = self.client.get("/api/executive/summary", params={"period": "week"})
        self.assertEqual(week_resp.status_code, 200)
        self.assertAlmostEqual(week_resp.json()["onpar"]["period_revenue"], 5300.50, places=2)

    def test_revenue_chart_7_and_30_days(self):
        r7 = self.client.get("/api/executive/charts/revenue", params={"days": 7})
        self.assertEqual(r7.status_code, 200, r7.text)
        d7 = r7.json()
        self.assertEqual(d7["days"], 7)
        self.assertEqual(len(d7["points"]), 7)
        # Bugünkü nokta: OnPar 4600.50 + Toros 3500.75 = 8101.25
        self.assertAlmostEqual(d7["points"][-1]["onpar_total"], 4600.50, places=2)
        self.assertAlmostEqual(d7["points"][-1]["toros_total"], 3500.75, places=2)
        self.assertAlmostEqual(d7["points"][-1]["combined_total"], 8101.25, places=2)
        # Dünkü nokta: OnPar 700.00
        self.assertAlmostEqual(d7["points"][-2]["onpar_total"], 700.0, places=2)

        r30 = self.client.get("/api/executive/charts/revenue", params={"days": 30})
        self.assertEqual(r30.status_code, 200)
        self.assertEqual(len(r30.json()["points"]), 30)

        r_bad = self.client.get("/api/executive/charts/revenue", params={"days": 14})
        self.assertEqual(r_bad.status_code, 400)

    def test_executive_alerts_and_one_click_settlement(self):
        alerts_resp = self.client.get("/api/executive/alerts")
        self.assertEqual(alerts_resp.status_code, 200, alerts_resp.text)
        alerts = alerts_resp.json()

        # 1. Bekleyen virmanlar
        self.assertEqual(alerts["pending_virmans_count"], 2)
        self.assertAlmostEqual(alerts["pending_virmans_total"], 2500.50, places=2)
        # 2. Ödeme bekleyen iş emirleri
        self.assertEqual(alerts["awaiting_payment_count"], 1)
        self.assertEqual(alerts["awaiting_payment_work_orders"][0]["plate_number"], "34PATRON1")
        self.assertAlmostEqual(alerts["awaiting_payment_work_orders"][0]["remaining_amount"], 1500.0, places=2)
        # 3. Kritik stok parçaları (stock=0 ve stock=2)
        self.assertEqual(alerts["critical_stock_count"], 2)
        self.assertEqual(alerts["critical_stock_parts"][0]["stock_quantity"], 0)

        # Tek tuşla settle: POST /api/toros/intercompany-transactions/{tx_id}/settle
        settle_one = self.client.post(f"/api/toros/intercompany-transactions/{self.ic_pending_1.id}/settle")
        self.assertEqual(settle_one.status_code, 200, settle_one.text)
        self.assertEqual(settle_one.json()["status"], "SETTLED")

        # Kalanı toplu settle-all ile kapat
        bulk = self.client.post("/api/executive/intercompany/settle-all")
        self.assertEqual(bulk.status_code, 200, bulk.text)
        self.assertEqual(bulk.json()["settled_count"], 1)
        self.assertAlmostEqual(bulk.json()["settled_total"], 1000.0, places=2)
        self.assertAlmostEqual(bulk.json()["toros_kasa_new_balance"], 5999.50, places=2)

        # Manuel virman: ONPAR_TO_TOROS (+2000.50 TL) -> Kasa 8000.00
        mv = self.client.post(
            "/api/executive/intercompany/manual-virman",
            json={
                "direction": "ONPAR_TO_TOROS",
                "amount": 2000.50,
                "payment_method": "Nakit",
                "description": "Atölye nakit takviyesi",
            },
        )
        self.assertEqual(mv.status_code, 201, mv.text)
        self.assertAlmostEqual(mv.json()["toros_kasa_new_balance"], 8000.0, places=2)


if __name__ == "__main__":
    unittest.main()
