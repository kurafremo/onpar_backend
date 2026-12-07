r"""
Modüler Router Mimarisi, Şifre Değiştirme, Çift Kasa & Kritik Stok Regresyon Testleri
Çalıştırma:
    .\.venv\Scripts\python.exe -m unittest discover -s tests -v
"""

import os
import sys
import unittest
from datetime import datetime, timezone
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault("SQLALCHEMY_DATABASE_URL", "sqlite://")
BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import models
from api.deps import create_access_token, get_password_hash
from database import get_db
from main import app


class TestModularRoutersAndPhase7Regressions(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        models.Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(
            autocommit=False, autoflush=False, bind=self.engine
        )

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(app)

        db = self.SessionLocal()
        now = datetime.now(timezone.utc)
        self.admin = models.User(
            username="router_admin",
            hashed_password=get_password_hash("OldSecret123"),
            role="admin",
            is_active=True,
            created_at=now,
        )
        self.sales = models.User(
            username="router_sales",
            hashed_password=get_password_hash("SalesPass123"),
            role="parts_sales",
            is_active=True,
            created_at=now,
        )
        db.add_all([self.admin, self.sales])
        db.flush()

        # 55 adet yüksek stoklu parça + 2 adet en eski ID'li kritik stok parçası
        db.add(
            models.SparePart(
                name="Eski Tarihli Tükenmiş Debriyaj Seti",
                brand="Valeo",
                oem_code="VAL-ZERO-01",
                barcode="8690000000001",
                stock_quantity=0,
                min_stock_alert=3,
                buy_price=Decimal("1200.00"),
                sell_price=Decimal("1750.00"),
            )
        )
        db.add(
            models.SparePart(
                name="Eski Tarihli Kritik Yağ Filtresi",
                brand="Mann",
                oem_code="MANN-CRIT-02",
                barcode="8690000000002",
                stock_quantity=2,
                min_stock_alert=5,
                buy_price=Decimal("150.00"),
                sell_price=Decimal("260.00"),
            )
        )
        for idx in range(55):
            db.add(
                models.SparePart(
                    name=f"Normal Stok Parçası #{idx}",
                    brand="Bosch",
                    oem_code=f"BSH-{idx:04d}",
                    barcode=f"869999000{idx:04d}",
                    stock_quantity=25,
                    min_stock_alert=3,
                    buy_price=Decimal("100.00"),
                    sell_price=Decimal("180.00"),
                )
            )
        db.commit()
        db.close()

        self.admin_headers = {
            "Authorization": f"Bearer {create_access_token({'sub': 'router_admin', 'role': 'admin'})}"
        }
        self.sales_headers = {
            "Authorization": f"Bearer {create_access_token({'sub': 'router_sales', 'role': 'parts_sales'})}"
        }

    def tearDown(self):
        app.dependency_overrides.clear()
        models.Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_all_core_modular_routes_registered_without_breaking_paths(self):
        schema_paths = app.openapi().get("paths", {})
        registered = {
            (path, method.upper())
            for path, methods_dict in schema_paths.items()
            for method in methods_dict.keys()
            if method.upper() not in ("HEAD", "OPTIONS")
        }
        expected_critical_routes = [
            ("/login", "POST"),
            ("/api/login", "POST"),
            ("/register", "POST"),
            ("/api/register", "POST"),
            ("/refresh-token", "POST"),
            ("/api/users/me", "GET"),
            ("/api/auth/change-password", "POST"),
            ("/api/spare-parts", "GET"),
            ("/api/spare-parts", "POST"),
            ("/api/spare-parts/brands", "GET"),
            ("/api/spare-parts/categories", "GET"),
            ("/api/spare-parts/brand", "PUT"),
            ("/api/spare-parts/{barcode}", "GET"),
            ("/api/spare-parts/{part_id}", "PUT"),
            ("/api/spare-parts/{part_id}", "DELETE"),
            ("/api/sales", "POST"),
            ("/api/sales/bulk", "POST"),
            ("/api/sales/history", "GET"),
            ("/api/sales/{sale_id}/receipt-pdf", "GET"),
            ("/api/customers", "GET"),
            ("/api/customers", "POST"),
            ("/api/customers/{customer_id}/transaction", "POST"),
            ("/api/customers/{customer_id}/history", "GET"),
            ("/api/customers/{customer_id}/statement-pdf", "GET"),
            ("/api/suppliers", "GET"),
            ("/api/suppliers", "POST"),
            ("/api/suppliers/{supplier_id}/stock-in", "POST"),
            ("/api/suppliers/{supplier_id}/transaction", "POST"),
            ("/api/cash/registers", "GET"),
            ("/api/cash/transactions", "GET"),
            ("/api/app/version", "GET"),
            ("/api/health", "GET"),
            ("/api/audit-logs", "GET"),
            ("/api/ai/smart-barcode", "POST"),
            ("/api/ai/generate-report", "POST"),
        ]
        for path_method in expected_critical_routes:
            self.assertIn(path_method, registered, f"Eksik rota: {path_method}")

    def test_change_password_validates_current_password_and_updates_login(self):
        # Hatalı mevcut şifre reddedilmeli
        bad_res = self.client.post(
            "/api/auth/change-password",
            json={"current_password": "WrongPassword", "new_password": "NewPassword456"},
            headers=self.sales_headers,
        )
        self.assertEqual(bad_res.status_code, 400)

        # Doğru mevcut şifre ile güncelleme başarılı olmalı
        ok_res = self.client.post(
            "/api/auth/change-password",
            json={"current_password": "SalesPass123", "new_password": "NewPassword456"},
            headers=self.sales_headers,
        )
        self.assertEqual(ok_res.status_code, 200)
        self.assertEqual(ok_res.json()["status"], "success")

        # Eski şifre artık çalışmamalı, yeni şifre ile giriş yapılabilmeli
        old_login = self.client.post(
            "/login",
            data={"username": "router_sales", "password": "SalesPass123"},
        )
        self.assertEqual(old_login.status_code, 400)

        new_login = self.client.post(
            "/login",
            data={"username": "router_sales", "password": "NewPassword456"},
        )
        self.assertEqual(new_login.status_code, 200)
        self.assertIn("access_token", new_login.json())

    def test_critical_only_filter_bypasses_first_50_pagination_truncation(self):
        # Normal ilk 50 sorgusunda eski ID'li kritik parçalar dışarıda kalır
        first_50 = self.client.get(
            "/api/spare-parts",
            params={"limit": 50},
            headers=self.sales_headers,
        ).json()
        self.assertEqual(len(first_50), 50)

        # critical_only=true ile veritabanındaki tüm kritik ve tükenen parçalar eksiksiz döner
        crit = self.client.get(
            "/api/spare-parts",
            params={"critical_only": True, "limit": 500},
            headers=self.sales_headers,
        )
        self.assertEqual(crit.status_code, 200)
        crit_items = crit.json()
        self.assertEqual(len(crit_items), 2)
        self.assertEqual(crit_items[0]["oem_code"], "VAL-ZERO-01")
        self.assertEqual(crit_items[1]["oem_code"], "MANN-CRIT-02")

    def test_cash_router_requires_admin_and_returns_dual_registers(self):
        forbidden = self.client.get("/api/cash/registers", headers=self.sales_headers)
        self.assertEqual(forbidden.status_code, 403)

        ok = self.client.get("/api/cash/registers", headers=self.admin_headers)
        self.assertEqual(ok.status_code, 200)
        body = ok.json()
        self.assertIn("onpar_kasa_balance", body)
        self.assertIn("toros_kasa_balance", body)
        self.assertIn("total_cash_balance", body)


if __name__ == "__main__":
    unittest.main()
