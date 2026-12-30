"""
Satış defteri: 2 adet satış zinciri; Patron ve personel için düzenleme / silme yetkisi,
stok-kasa-cari geri alma, zorunlu neden, denetim kaydı ve maliyet gizliliği.

Çalıştırma: python -m unittest tests.test_sale_edit_delete_rbac -v
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from unittest import mock

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

# Test, .env içindeki gerçek veritabanı adresine asla bağlanmasın (main import'u tablo oluşturur)
os.environ["SQLALCHEMY_DATABASE_URL"] = "sqlite://"

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import models
from api import sales_router
from api.deps import get_current_user
from database import Base, get_db
from main import app

REASON = "Yanlış adet girildi"


class SaleEditCase(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(bind=engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        with self.Session() as s:
            for role in ("admin", "patron", "parts_sales", "çalışan", "mechanic"):
                s.add(models.User(username=role, hashed_password="x", role=role, is_active=True))
            part = models.SparePart(name="Yağ Filtresi", barcode="8690001112223", buy_price=D("60"),
                                    sell_price=D("100"), stock_quantity=10, min_stock_alert=0)
            customers = [models.Customer(name="Ali Usta"), models.Customer(name="Veli Usta")]
            s.add_all([part, *customers])
            s.commit()
            self.part_id = part.id
            self.ali, self.veli = (c.id for c in customers)

        def override_db():
            with self.Session() as s:
                yield s

        app.dependency_overrides[get_db] = override_db
        self.addCleanup(app.dependency_overrides.clear)
        self.client = TestClient(app)
        self.login("parts_sales")

    def login(self, role):
        with self.Session() as s:
            user = s.query(models.User).filter_by(role=role).one()
            s.expunge(user)
        app.dependency_overrides[get_current_user] = lambda: user

    def sell(self, quantity=2, method="Nakit", **extra):
        item = {"spare_part_id": self.part_id, "quantity": quantity, "payment_method": method, **extra}
        resp = self.client.post("/api/sales/bulk", json={"items": [item]})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()[0]["id"]

    def edit(self, sale_id, **changes):
        body = {"spare_part_id": self.part_id, "quantity": 2, "unit_price": 100, "payment_method": "Nakit",
                "reason": REASON, **changes}
        return self.client.put(f"/api/sales/{sale_id}", json=body)

    def delete(self, sale_id, reason=REASON):
        return self.client.delete(f"/api/sales/{sale_id}", params={"reason": reason} if reason else None)

    def state(self):
        """(stok, kasa, Ali carisi, Veli carisi)"""
        with self.Session() as s:
            kasa = s.query(models.Toros_Kasa).filter_by(name="ONPAR_KASA").first()
            return (
                s.get(models.SparePart, self.part_id).stock_quantity,
                kasa.balance if kasa else D("0"),
                s.get(models.Customer, self.ali).onpar_balance,
                s.get(models.Customer, self.veli).onpar_balance,
            )

    def row(self, sale_id):
        with self.Session() as s:
            return s.get(models.SaleRecord, sale_id)

    def move_to(self, sale_id, when):
        with self.Session() as s:
            s.get(models.SaleRecord, sale_id).sale_date = when
            s.commit()

    def audits(self, action):
        with self.Session() as s:
            return s.query(models.AuditLog).filter_by(action=action, entity_name="sales").all()

    def cash_rows(self):
        with self.Session() as s:
            return [(c.direction, c.amount, c.payment_method)
                    for c in s.query(models.CashTransaction).order_by(models.CashTransaction.id)]

    def customer_rows(self):
        with self.Session() as s:
            return [(c.customer_id, c.transaction_type, c.amount)
                    for c in s.query(models.CustomerTransaction).order_by(models.CustomerTransaction.id)]


class TestTwoUnitSale(SaleEditCase):
    def test_quantity_two_reaches_stock_record_and_ledger(self):
        sale_id = self.sell(quantity=2)
        self.assertEqual(self.state()[:2], (8, D("200.00")))
        row = self.row(sale_id)
        self.assertEqual((row.quantity, row.total_price), (2, D("200.00")))
        page = self.client.get("/api/sales/history/paged").json()
        self.assertEqual((page["items"][0]["quantity"], page["items"][0]["total_price"]), (2, 200.0))
        self.assertEqual(page["summary"]["total_amount"], 200.0)


class TestPermissions(SaleEditCase):
    def test_managers_and_staff_can_edit_and_delete_todays_sale(self):
        for role in ("admin", "patron", "parts_sales", "çalışan"):
            with self.subTest(role):
                self.login(role)
                before = self.state()
                sale_id = self.sell(quantity=2)
                self.assertEqual(self.edit(sale_id, quantity=1).status_code, 200)
                self.assertEqual(self.delete(sale_id).status_code, 200)
                self.assertEqual(self.state(), before)
                row = self.row(sale_id)
                self.assertTrue(row.is_deleted)  # soft-delete: satır duruyor
                self.assertIsNotNone(row.deleted_at)

    def test_staff_is_limited_to_today_managers_are_not(self):
        sale_id = self.sell()
        self.move_to(sale_id, datetime.now(timezone.utc) - timedelta(days=1))
        before = self.state()
        self.assertEqual(self.edit(sale_id, quantity=1).status_code, 403)
        self.assertEqual(self.delete(sale_id).status_code, 403)
        self.assertEqual(self.state(), before)
        self.assertFalse(self.row(sale_id).is_deleted)
        for role in ("patron", "admin"):
            self.login(role)
            self.assertEqual(self.edit(sale_id, quantity=1).status_code, 200)
            self.assertEqual(self.edit(sale_id, quantity=2).status_code, 200)
        self.assertEqual(self.delete(sale_id).status_code, 200)

    def test_today_is_the_istanbul_day(self):
        # 10 Aralık 22:30 UTC = 11 Aralık 01:30 TSİ; TSİ günü 10 Aralık 21:00 UTC'de başlar.
        now = datetime(2026, 12, 10, 22, 30, tzinfo=timezone.utc)
        sale_id = self.sell()
        with mock.patch.object(sales_router, "_utc_now", return_value=now):
            self.move_to(sale_id, datetime(2026, 12, 10, 20, 59, tzinfo=timezone.utc))
            self.assertEqual(self.edit(sale_id, quantity=1).status_code, 403)
            self.move_to(sale_id, datetime(2026, 12, 10, 21, 0, tzinfo=timezone.utc))
            self.assertEqual(self.edit(sale_id, quantity=1).status_code, 200)

    def test_mechanic_is_refused(self):
        sale_id = self.sell()
        self.login("mechanic")
        self.assertEqual(self.edit(sale_id).status_code, 403)
        self.assertEqual(self.delete(sale_id).status_code, 403)

    def test_reason_is_mandatory_for_staff(self):
        sale_id = self.sell()
        before = self.state()
        for reason in (None, "  ", "x"):
            self.assertEqual(self.edit(sale_id, quantity=1, reason=reason).status_code, 400)
            self.assertEqual(self.delete(sale_id, reason=reason).status_code, 400)
        self.assertEqual(self.state(), before)

    def test_old_manager_client_without_reason_still_works(self):
        sale_id = self.sell()
        self.login("patron")
        self.assertEqual(self.edit(sale_id, quantity=1, reason=None).status_code, 200)
        self.assertEqual(self.delete(sale_id, reason=None).status_code, 200)
        self.assertIn("Belirtilmedi", self.audits("DELETE")[0].details)

    def test_toros_virman_is_untouchable_for_everyone(self):
        sale_id = self.sell()
        with self.Session() as s:
            s.get(models.SaleRecord, sale_id).sale_type = "TOROS_VIRMAN"
            s.commit()
        before = self.state()
        for role in ("parts_sales", "patron"):
            self.login(role)
            self.assertEqual(self.edit(sale_id, quantity=1).status_code, 400)
            self.assertEqual(self.delete(sale_id).status_code, 400)
        self.assertEqual(self.state(), before)

    def test_sale_cannot_be_disguised_as_virman_or_mixed(self):
        sale_id = self.sell()
        for method in ("TOROS_VIRMAN", "Karma"):
            self.assertEqual(self.edit(sale_id, payment_method=method).status_code, 400)


class TestReversal(SaleEditCase):
    def test_quantity_and_price_recalculate_total_stock_and_cash(self):
        sale_id = self.sell(quantity=2)
        resp = self.edit(sale_id, quantity=3, unit_price=110)
        self.assertEqual(resp.json()["total_price"], 330.0)
        self.assertEqual(self.state()[:2], (7, D("330.00")))
        self.assertEqual(self.cash_rows()[1:], [("IN", D("130.00"), "Nakit")])

    def test_payment_method_change_is_visible_in_cash_book(self):
        sale_id = self.sell(quantity=2)
        self.edit(sale_id, payment_method="Kredi Kartı")
        self.assertEqual(self.state()[1], D("200.00"))
        self.assertEqual(self.cash_rows()[1:], [("OUT", D("200.00"), "Nakit"), ("IN", D("200.00"), "Kredi Kartı")])

    def test_cash_to_credit_then_customer_change_then_delete(self):
        sale_id = self.sell(quantity=2)
        self.assertEqual(self.edit(sale_id, payment_method="Açık Hesap", customer_id=self.ali).status_code, 200)
        self.assertEqual(self.state(), (8, D("0"), D("200"), D("0")))
        self.assertEqual(
            self.edit(sale_id, quantity=1, payment_method="Açık Hesap", customer_id=self.veli).status_code, 200)
        self.assertEqual(self.state(), (9, D("0"), D("0"), D("100")))
        self.assertEqual(self.delete(sale_id).status_code, 200)
        self.assertEqual(self.state(), (10, D("0"), D("0"), D("0")))
        self.assertEqual(self.customer_rows(), [
            (self.ali, "BORCLANDIRMA", D("200")),
            (self.ali, "IADE", D("200")),
            (self.veli, "BORCLANDIRMA", D("100")),
            (self.veli, "IADE", D("100")),
        ])

    def test_note_only_edit_moves_no_money(self):
        sale_id = self.sell(quantity=2)
        resp = self.edit(sale_id, note="Fişsiz", buyer_name="Hasan")
        self.assertEqual((resp.json()["note"], resp.json()["buyer_name"]), ("Fişsiz", "Hasan"))
        self.assertEqual(len(self.cash_rows()), 1)

    def test_insufficient_stock_changes_nothing(self):
        sale_id = self.sell(quantity=2)
        before = self.state()
        self.assertEqual(self.edit(sale_id, quantity=11).status_code, 400)
        self.assertEqual(self.edit(sale_id, payment_method="Açık Hesap", customer_id=999).status_code, 404)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.audits("UPDATE"), [])

    def test_second_delete_does_not_refund_twice(self):
        sale_id = self.sell(quantity=2)
        self.assertEqual(self.delete(sale_id).status_code, 200)
        self.assertEqual(self.delete(sale_id).status_code, 404)
        self.assertEqual(self.state()[:2], (10, D("0.00")))

    def test_failed_audit_rolls_everything_back(self):
        sale_id = self.sell(quantity=2)
        before = self.state()
        client = TestClient(app, raise_server_exceptions=False)
        with mock.patch.object(sales_router.models, "AuditLog", side_effect=RuntimeError("db")):
            self.assertEqual(client.delete(f"/api/sales/{sale_id}", params={"reason": REASON}).status_code, 500)
        self.assertEqual(self.state(), before)
        self.assertFalse(self.row(sale_id).is_deleted)


class TestAuditAndCostPrivacy(SaleEditCase):
    def test_audit_has_user_role_values_and_reason(self):
        sale_id = self.sell(quantity=2)
        self.edit(sale_id, quantity=1)
        self.delete(sale_id, reason="Müşteri iade etti")
        update, removal = self.audits("UPDATE")[0], self.audits("DELETE")[0]
        for log in (update, removal):
            self.assertEqual(log.entity_id, sale_id)
            self.assertIsNotNone(log.user_id)
            self.assertIsNotNone(log.created_at)
            self.assertIn("parts_sales", log.details)
            self.assertNotIn("60", log.details)  # alış maliyeti yazılmaz
        for text in ("Adet: 2 → 1", "Tutar: 200.00 → 100.00", REASON):
            self.assertIn(text, update.details)
        for text in ("100.00", "Müşteri iade etti"):
            self.assertIn(text, removal.details)

    def test_purchase_cost_never_reaches_staff(self):
        sale_id = self.sell(quantity=2)
        self.assertIsNone(self.edit(sale_id, quantity=1).json()["unit_buy_price"])
        below = self.edit(sale_id, quantity=1, unit_price=50)
        self.assertEqual(below.status_code, 403)
        self.assertNotIn("60", below.json()["detail"])
        self.login("patron")
        self.assertEqual(self.edit(sale_id, quantity=1).json()["unit_buy_price"], 60.0)
        self.assertEqual(self.edit(sale_id, quantity=1, unit_price=50).status_code, 409)
        self.assertEqual(self.edit(sale_id, quantity=1, unit_price=50, allow_below_cost=True).status_code, 200)

    def test_staff_discount_limit_applies_to_edits(self):
        with self.Session() as s:
            s.add(models.AppSetting(key="staff_max_discount_percent", value="5"))
            s.commit()
        sale_id = self.sell(quantity=2)
        self.assertEqual(self.edit(sale_id, unit_price=90).status_code, 403)
        self.assertEqual(self.edit(sale_id, unit_price=95).status_code, 200)


if __name__ == "__main__":
    unittest.main()
