r"""
On-Par & Toros Kurumsal ERP — Kapsamlı Güvenlik Denetimi & Çift Kasa Test Paketi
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

os.environ.setdefault("SQLALCHEMY_DATABASE_URL", "sqlite:///:memory:")
BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import models
from api.deps import create_access_token
from database import get_db
from main import app, get_password_hash


class TestSecurityAuditAndDoubleKasa(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        models.Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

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
            username="audit_admin",
            hashed_password=get_password_hash("AdminPass123"),
            role="admin",
            is_active=True,
            created_at=now,
        )
        self.mechanic = models.User(
            username="audit_mechanic",
            hashed_password=get_password_hash("MechPass123"),
            role="mechanic",
            is_active=True,
            created_at=now,
        )
        self.sales = models.User(
            username="audit_sales",
            hashed_password=get_password_hash("SalesPass123"),
            role="parts_sales",
            is_active=True,
            created_at=now,
        )
        db.add_all([self.admin, self.mechanic, self.sales])
        db.flush()

        self.part = models.SparePart(
            name="Brembo Ön Fren Diski",
            brand="Brembo",
            oem_code="BRM-09A",
            barcode="8690009990001",
            stock_quantity=10,
            min_stock_alert=3,
            buy_price=Decimal("800.00"),
            sell_price=Decimal("1250.00"),
            is_deleted=False,
        )
        db.add(self.part)
        db.commit()
        db.refresh(self.part)
        self.part_id = self.part.id
        db.close()

        self.admin_headers = {
            "Authorization": f"Bearer {create_access_token({'sub': 'audit_admin', 'role': 'admin'})}"
        }
        self.mechanic_headers = {
            "Authorization": f"Bearer {create_access_token({'sub': 'audit_mechanic', 'role': 'mechanic'})}"
        }
        self.sales_headers = {
            "Authorization": f"Bearer {create_access_token({'sub': 'audit_sales', 'role': 'parts_sales'})}"
        }

    def tearDown(self):
        app.dependency_overrides.clear()
        models.Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_public_app_version_endpoint_requires_no_auth(self):
        res = self.client.get("/api/app/version")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertIn("latest_version", body)
        self.assertIn("min_supported_version", body)
        self.assertIn("release_notes", body)
        self.assertIn("download_url", body)

    def test_unauthenticated_requests_rejected_with_401(self):
        protected_gets = [
            "/api/spare-parts",
            "/api/toros/work-orders",
            "/api/executive/summary",
            "/api/executive/cash-transactions",
            "/api/audit-logs",
        ]
        for path in protected_gets:
            res = self.client.get(path)
            self.assertEqual(res.status_code, 401, f"{path} auth olmadan 401 dönmeli")

    def test_rbac_blocks_non_admin_from_privileged_endpoints_with_403(self):
        privileged_endpoints = [
            ("GET", "/api/executive/summary", None),
            ("GET", "/api/executive/cash-transactions", None),
            ("POST", "/api/executive/intercompany/settle-all", None),
            (
                "POST",
                "/api/executive/intercompany/manual-virman",
                {"direction": "TOROS_TO_ONPAR", "amount": 100.0, "payment_method": "Nakit"},
            ),
            ("GET", "/api/audit-logs", None),
            ("GET", "/api/toros/intercompany-transactions", None),
            ("DELETE", f"/api/spare-parts/{self.part_id}", None),
        ]
        for headers in (self.mechanic_headers, self.sales_headers):
            for method, path, payload in privileged_endpoints:
                res = self.client.request(method, path, json=payload, headers=headers)
                self.assertEqual(
                    res.status_code,
                    403,
                    f"{method} {path} admin olmayan rol için 403 dönmeli (aldı: {res.status_code})",
                )

    def test_register_blocks_admin_privilege_escalation_without_master_key(self):
        res = self.client.post(
            "/register",
            headers=self.admin_headers,
            json={
                "username": "attacker_admin",
                "password": "Password123",
                "role": "admin",
                "master_key": "WRONG_KEY",
            },
        )
        self.assertEqual(res.status_code, 403)

    def test_negative_and_overflow_financial_inputs_rejected(self):
        # Negatif stok / fiyat
        res_part = self.client.post(
            "/api/spare-parts",
            json={
                "name": "Hatalı Parça",
                "stock_quantity": -5,
                "buy_price": -100,
                "sell_price": -200,
            },
            headers=self.admin_headers,
        )
        self.assertEqual(res_part.status_code, 422)

        # Negatif ve aşırı büyük manuel virman
        res_neg = self.client.post(
            "/api/executive/intercompany/manual-virman",
            json={"direction": "TOROS_TO_ONPAR", "amount": -500.0, "payment_method": "Nakit"},
            headers=self.admin_headers,
        )
        self.assertEqual(res_neg.status_code, 422)

        res_huge = self.client.post(
            "/api/executive/intercompany/manual-virman",
            json={"direction": "TOROS_TO_ONPAR", "amount": 999_999_999.0, "payment_method": "Nakit"},
            headers=self.admin_headers,
        )
        self.assertEqual(res_huge.status_code, 422)

    def test_sql_injection_payloads_do_not_bypass_or_corrupt_database(self):
        sqli_payloads = [
            "' OR '1'='1",
            "'; DROP TABLE spare_parts; --",
            "1 UNION SELECT username, password_hash FROM users --",
            "%%%%____",
        ]
        for payload in sqli_payloads:
            r1 = self.client.get(
                "/api/spare-parts",
                params={"q": payload},
                headers=self.admin_headers,
            )
            self.assertEqual(r1.status_code, 200)
            r2 = self.client.get(
                "/api/toros/work-orders",
                params={"search": payload},
                headers=self.admin_headers,
            )
            self.assertEqual(r2.status_code, 200)

        # Tablonun bozulmadığını doğrula
        check = self.client.get("/api/spare-parts", headers=self.admin_headers)
        self.assertEqual(check.status_code, 200)
        self.assertGreaterEqual(len(check.json()), 1)

    def test_double_kasa_cash_transactions_logged_on_wo_payment_settle_and_manual_virman(self):
        # 1. İş emri aç ve OnPar parça + Toros işçilik ekle
        wo = self.client.post(
            "/api/toros/work-orders",
            json={"plate": "34SEC007", "vehicle_brand": "Audi", "vehicle_model": "A3"},
            headers=self.admin_headers,
        ).json()
        wo_id = wo["id"]

        self.assertEqual(
            self.client.post(
                f"/api/toros/work-orders/{wo_id}/items",
                json={
                    "item_type": "PART",
                    "spare_part_id": self.part_id,
                    "description": "Brembo Ön Fren Diski",
                    "quantity": 2,
                    "unit_price": 1250.0,
                },
                headers=self.admin_headers,
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                f"/api/toros/work-orders/{wo_id}/items",
                json={
                    "item_type": "LABOR",
                    "description": "Disk Değişim İşçiliği",
                    "quantity": 1,
                    "unit_price": 1000.0,
                },
                headers=self.admin_headers,
            ).status_code,
            200,
        )

        # 2. Toplam 3500 TL TOROS_KASA tahsilatı (2500 TL OnPar parça virmanı otomatik oluşmalı)
        pay_res = self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={"amount": 3500.0, "payment_method": "Nakit", "close_order": True},
            headers=self.admin_headers,
        )
        self.assertEqual(pay_res.status_code, 200)

        # 3. Toplu mahsuplaşma (settle-all): TOROS_KASA 3500 -> 1000, ONPAR_KASA 0 -> 2500
        settle_res = self.client.post(
            "/api/executive/intercompany/settle-all",
            headers=self.admin_headers,
        )
        self.assertEqual(settle_res.status_code, 200)
        sb = settle_res.json()
        self.assertEqual(sb["settled_count"], 1)
        self.assertAlmostEqual(sb["settled_total"], 2500.0, places=2)
        self.assertAlmostEqual(sb["toros_kasa_new_balance"], 1000.0, places=2)
        self.assertAlmostEqual(sb["onpar_kasa_new_balance"], 2500.0, places=2)

        # 4. Her iki kasanın CashTransaction hareket defterinde kayıt olduğunu doğrula
        toros_txs = self.client.get(
            "/api/executive/cash-transactions",
            params={"register_name": "TOROS_KASA"},
            headers=self.admin_headers,
        ).json()
        onpar_txs = self.client.get(
            "/api/executive/cash-transactions",
            params={"register_name": "ONPAR_KASA"},
            headers=self.admin_headers,
        ).json()

        self.assertTrue(any(t["direction"] == "IN" and t["amount"] == 3500.0 for t in toros_txs))
        self.assertTrue(any(t["direction"] == "OUT" and t["amount"] == 2500.0 for t in toros_txs))
        self.assertTrue(any(t["direction"] == "IN" and t["amount"] == 2500.0 for t in onpar_txs))

        # 5. Executive Dashboard tutarlılığı
        summary = self.client.get("/api/executive/summary", headers=self.admin_headers).json()
        self.assertAlmostEqual(summary["consolidated"]["toros_kasa_balance"], 1000.0, places=2)
        self.assertAlmostEqual(summary["consolidated"]["onpar_kasa_balance"], 2500.0, places=2)
        self.assertAlmostEqual(summary["consolidated"]["total_cash_balance"], 3500.0, places=2)
        self.assertAlmostEqual(summary["consolidated"]["pending_virman_total"], 0.0, places=2)


if __name__ == "__main__":
    unittest.main()
