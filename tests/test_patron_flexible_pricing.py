"""
Patron tam yetki, arşiv/geri yükleme, esnek indirim, bakiye düzeltme ve kısmi/karma tahsilat testleri.

Çalıştırma: python -m unittest tests.test_patron_flexible_pricing -v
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
from api.archive_router import archive_router
from api.customers_router import customers_router
from api.deps import get_current_user, is_manager_or_owner
from api.parts_router import parts_router
from api.sales_router import sales_router
from api.toros_router import toros_router
from database import Base, get_db
from services.erp_finance import (
    allocate_proportionally,
    compute_discount,
    compute_line_total,
    settle_with_rounding,
    split_payment,
)

D = Decimal


class TestErpFinanceCore(unittest.TestCase):
    def test_three_discount_modes(self):
        self.assertEqual(compute_discount("1375.00", "PERCENT", 10), D("137.50"))
        self.assertEqual(compute_discount("1375.00", "AMOUNT", 75), D("75.00"))
        self.assertEqual(compute_discount("1375.00", "FINAL_TOTAL", 1300), D("75.00"))
        # Yukarı düzeltme = negatif iskonto (ek ücret)
        self.assertEqual(compute_discount("1375.00", "FINAL_TOTAL", 1400), D("-25.00"))
        with self.assertRaises(ValueError):
            compute_discount("100.00", "PERCENT", 101)
        with self.assertRaises(ValueError):
            compute_discount("100.00", "AMOUNT", 150)

    def test_line_total_and_float_safety(self):
        gross, disc, net = compute_line_total("0.10", 3, "PERCENT", 10)
        self.assertEqual((gross, disc, net), (D("0.30"), D("0.03"), D("0.27")))
        self.assertEqual(compute_line_total("19.99", 3)[2], D("59.97"))

    def test_proportional_allocation_keeps_cents(self):
        allocs = allocate_proportionally(["100.00", "200.00", "33.33"], "10.00")
        self.assertEqual(sum(allocs), D("10.00"))
        self.assertEqual(len(allocs), 3)

    def test_split_payment_partial_and_mixed(self):
        clean, rem = split_payment("3000.00", [("Nakit", 1500), ("Kredi Kartı", 500)])
        self.assertEqual(rem, D("1000.00"))
        self.assertEqual(clean, [("Nakit", D("1500.00")), ("Kredi Kartı", D("500.00"))])
        with self.assertRaises(ValueError):
            split_payment("100.00", [("Nakit", 150)])

    def test_settle_with_rounding(self):
        self.assertEqual(settle_with_rounding("4850", "4800", "50"), (D("4800.00"), D("4850.00")))

    def test_manager_roles(self):
        for role in ("admin", "patron", "owner", "yonetici", "Yönetici", "PATRON"):
            self.assertTrue(is_manager_or_owner(models.User(username="x", hashed_password="x", role=role)))
        for role in ("staff", "parts_sales", "usta", ""):
            self.assertFalse(is_manager_or_owner(models.User(username="x", hashed_password="x", role=role)))


class _ApiBase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Base.metadata.create_all(bind=self.engine)
        db = self.SessionLocal()
        self.patron = models.User(username="patron_x", hashed_password="x", role="patron", is_active=True)
        self.owner = models.User(username="owner_x", hashed_password="x", role="owner", is_active=True)
        self.staff = models.User(username="staff_x", hashed_password="x", role="parts_sales", is_active=True)
        self.part = models.SparePart(
            name="Fren Balatası Ön", brand="Bosch", barcode="8690000000011", oem_code="7701208265",
            stock_quantity=20, buy_price=D("400.00"), sell_price=D("687.50"), min_stock_alert=1,
        )
        self.part2 = models.SparePart(
            name="Yağ Filtresi", brand="Mann", barcode="8690000000028",
            stock_quantity=20, buy_price=D("100.00"), sell_price=D("200.00"), min_stock_alert=1,
        )
        self.cust = models.Customer(name="Ahmet Usta", phone="05321234567")
        db.add_all([self.patron, self.owner, self.staff, self.part, self.part2, self.cust])
        db.commit()
        for o in (self.patron, self.owner, self.staff, self.part, self.part2, self.cust):
            db.refresh(o)
        self.part_id, self.part2_id, self.cust_id = self.part.id, self.part2.id, self.cust.id
        db.close()

        app = FastAPI()
        for r in (parts_router, sales_router, toros_router, customers_router, archive_router):
            app.include_router(r)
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

    def tearDown(self):
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def _q(self, fn):
        s = self.SessionLocal()
        try:
            return fn(s)
        finally:
            s.close()

    def _kasa(self, name):
        k = self._q(lambda s: s.query(models.Toros_Kasa).filter(models.Toros_Kasa.name == name).first())
        return D(str(k.balance)) if k else D("0.00")

    def _stock(self, pid=None):
        return self._q(lambda s: s.get(models.SparePart, pid or self.part_id).stock_quantity)


class TestPatronWorkOrderCrud(_ApiBase):
    def _wo(self, plate="34 PTR 01", **extra):
        body = {"plate": plate, "vehicle_brand": "Renault", "vehicle_model": "Clio", "complaints": "Fren"}
        body.update(extra)
        r = self.client.post("/api/toros/work-orders", json=body)
        self.assertEqual(r.status_code, 201, r.text)
        wo_id = r.json()["id"]
        r = self.client.post(
            f"/api/toros/work-orders/{wo_id}/items",
            json={"item_type": "PART", "spare_part_id": self.part_id, "description": "Balata", "quantity": 2, "unit_price": 687.5},
        )
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.post(
            f"/api/toros/work-orders/{wo_id}/items",
            json={"item_type": "LABOR", "description": "İşçilik", "quantity": 1, "unit_price": 0},
        )
        self.assertEqual(r.status_code, 200, r.text)
        return wo_id

    def test_owner_role_can_delete_paid_work_order_with_reversal_and_restore(self):
        self.current = self.owner
        wo_id = self._wo()
        self.assertEqual(self._stock(), 18)
        pay = self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={"amount": 1000, "payment_method": "Nakit", "target_register": "TOROS_KASA", "close_order": True},
        )
        self.assertEqual(pay.status_code, 200, pay.text)
        self.assertEqual(self._kasa("TOROS_KASA"), D("1000.00"))

        r = self.client.delete(f"/api/toros/work-orders/{wo_id}")
        self.assertEqual(r.status_code, 400, r.text)  # ters kayıt onayı gerekir

        r = self.client.delete(f"/api/toros/work-orders/{wo_id}?reverse_payments=true")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self._kasa("TOROS_KASA"), D("0.00"))
        self.assertEqual(self._stock(), 20)
        self.assertEqual(self.client.get(f"/api/toros/work-orders/{wo_id}").status_code, 404)
        lst = self.client.get("/api/toros/work-orders").json()
        self.assertFalse(any(w["id"] == wo_id for w in lst))
        audit = self._q(lambda s: s.query(models.AuditLog).filter(models.AuditLog.action == "WORK_ORDER_DELETED").count())
        self.assertEqual(audit, 1)

        arc = self.client.get("/api/archive?entity=work_orders").json()["items"]
        self.assertEqual(len(arc), 1)
        rr = self.client.post(f"/api/archive/work_orders/{wo_id}/restore")
        self.assertEqual(rr.status_code, 200, rr.text)
        self.assertEqual(self._stock(), 18)
        det = self.client.get(f"/api/toros/work-orders/{wo_id}").json()
        self.assertEqual(det["payment_status"], "UNPAID")

    def test_staff_cannot_delete(self):
        wo_id = self._wo(plate="34 PTR 02")
        self.current = self.staff
        self.assertEqual(self.client.delete(f"/api/toros/work-orders/{wo_id}").status_code, 403)

    def test_on_account_delete_reverses_customer_balance(self):
        tc = self.client.post("/api/toros/customers", json={"full_name": "Veli Bey", "phone": "05330000000"}).json()
        wo_id = self._wo(plate="34 PTR 03", toros_customer_id=tc["id"])
        r = self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={"amount": 1375, "payment_method": "Açık Hesap", "close_order": True},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.client.get(f"/api/toros/customers/{tc['id']}").json()["balance"], 1375.0)
        r = self.client.delete(f"/api/toros/work-orders/{wo_id}?reverse_payments=true")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.client.get(f"/api/toros/customers/{tc['id']}").json()["balance"], 0.0)

    def test_final_total_mode_and_post_close_adjust_refunds_kasa(self):
        wo_id = self._wo(plate="34 PTR 04")
        r = self.client.put(f"/api/toros/work-orders/{wo_id}/pricing", json={"mode": "FINAL_TOTAL", "value": 1300})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["grand_total"], 1300.0)
        self.assertEqual(r.json()["discount_amount"], 75.0)
        pay = self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={"amount": 1300, "payment_method": "Nakit", "target_register": "TOROS_KASA", "close_order": True},
        )
        self.assertEqual(pay.status_code, 200, pay.text)
        # Teslim sonrası Patron %10 indirime çevirir: 1375 * 0.9 = 1237.50 -> 62.50 kasadan iade
        r = self.client.put(f"/api/toros/work-orders/{wo_id}/pricing", json={"mode": "PERCENT", "value": 10, "note": "Sadakat"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["grand_total"], 1237.5)
        self.assertEqual(self._kasa("TOROS_KASA"), D("1237.50"))
        # Personel kapanmış iş emrinde düzeltemez
        self.current = self.staff
        r = self.client.put(f"/api/toros/work-orders/{wo_id}/pricing", json={"mode": "AMOUNT", "value": 10})
        self.assertEqual(r.status_code, 403)

    def test_item_price_edit_and_loss_guard(self):
        wo_id = self._wo(plate="34 PTR 05")
        det = self.client.get(f"/api/toros/work-orders/{wo_id}").json()
        part_item = next(i for i in det["items"] if i["item_type"] == "PART")
        r = self.client.put(
            f"/api/toros/work-orders/{wo_id}/items/{part_item['id']}",
            json={"unit_price": 300},
        )
        self.assertEqual(r.status_code, 409, r.text)  # zararına satış uyarısı (maliyet 400)
        r = self.client.put(
            f"/api/toros/work-orders/{wo_id}/items/{part_item['id']}",
            json={"unit_price": 300, "allow_below_cost": True},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["grand_total"], 600.0)
        r = self.client.put(
            f"/api/toros/work-orders/{wo_id}/items/{part_item['id']}",
            json={"unit_price": 700, "discount_mode": "PERCENT", "discount_value": 10},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["grand_total"], 1260.0)
        # Katalog fiyatı değişmedi
        self.assertEqual(self._q(lambda s: D(str(s.get(models.SparePart, self.part_id).sell_price))), D("687.50"))

    def test_mixed_and_partial_payment_remainder_to_account(self):
        tc = self.client.post("/api/toros/customers", json={"full_name": "Kısmi Müşteri"}).json()
        wo_id = self._wo(plate="34 PTR 06", toros_customer_id=tc["id"])
        r = self.client.post(
            f"/api/toros/work-orders/{wo_id}/payment",
            json={
                "payments": [
                    {"payment_method": "Nakit", "amount": 500, "target_register": "TOROS_KASA"},
                    {"payment_method": "Kredi Kartı", "amount": 375, "target_register": "TOROS_KASA"},
                ],
                "remainder_to_account": True,
                "close_order": True,
            },
        )
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["paid_amount"], 875.0)
        self.assertEqual(body["on_account_amount"], 500.0)
        self.assertTrue(body["payment_method"].startswith("Karma"))
        self.assertEqual(self._kasa("TOROS_KASA"), D("875.00"))
        self.assertEqual(self.client.get(f"/api/toros/customers/{tc['id']}").json()["balance"], 500.0)

    def test_vehicle_edit_owner_transfer_delete_guard(self):
        wo_id = self._wo(plate="34 PTR 07")
        veh = self.client.get("/api/toros/vehicles/by-plate/34PTR07").json()
        tc = self.client.post("/api/toros/customers", json={"full_name": "Yeni Sahip"}).json()
        r = self.client.put(
            f"/api/toros/vehicles/{veh['id']}",
            json={"plate": "34 ptr 77", "toros_customer_id": tc["id"], "transfer_note": "Satıldı"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["plate"], "34PTR77")
        self.assertEqual(r.json()["toros_customer_name"], "Yeni Sahip")
        self.assertEqual(self.client.get(f"/api/toros/work-orders/{wo_id}").json()["vehicle_plate"], "34PTR77")
        d = self.client.delete(f"/api/toros/vehicles/{veh['id']}")
        self.assertEqual(d.status_code, 409, d.text)
        self.assertEqual(d.json()["detail"]["work_order_id"], wo_id)
        self.client.put(f"/api/toros/work-orders/{wo_id}/status", json={"status": "CANCELLED"})
        d = self.client.delete(f"/api/toros/vehicles/{veh['id']}")
        self.assertEqual(d.status_code, 200, d.text)
        self.assertEqual(self.client.get("/api/toros/vehicles/lookup/34PTR77").json()["found"], False)
        rr = self.client.post(f"/api/archive/vehicles/{veh['id']}/restore")
        self.assertEqual(rr.status_code, 200, rr.text)
        self.assertEqual(self.client.get("/api/toros/vehicles/lookup/34PTR77").json()["found"], True)

    def test_work_order_customer_change_moves_on_account(self):
        a = self.client.post("/api/toros/customers", json={"full_name": "Eski"}).json()
        b = self.client.post("/api/toros/customers", json={"full_name": "Yeni"}).json()
        wo_id = self._wo(plate="34 PTR 08", toros_customer_id=a["id"])
        self.client.post(f"/api/toros/work-orders/{wo_id}/payment", json={"amount": 1375, "payment_method": "Açık Hesap"})
        r = self.client.put(f"/api/toros/work-orders/{wo_id}", json={"toros_customer_id": b["id"], "next_service_km": 60000})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["next_service_km"], 60000)
        self.assertEqual(self.client.get(f"/api/toros/customers/{a['id']}").json()["balance"], 0.0)
        self.assertEqual(self.client.get(f"/api/toros/customers/{b['id']}").json()["balance"], 1375.0)

    def test_toros_customer_collection_rounding_and_adjust(self):
        tc = self.client.post("/api/toros/customers", json={"full_name": "Yuvarla"}).json()
        wo_id = self._wo(plate="34 PTR 09", toros_customer_id=tc["id"])
        self.client.post(f"/api/toros/work-orders/{wo_id}/payment", json={"amount": 1375, "payment_method": "Açık Hesap"})
        r = self.client.post(
            f"/api/toros/customers/{tc['id']}/transactions",
            json={"transaction_type": "TAHSILAT", "amount": 1350, "discount_amount": 25, "payment_method": "Nakit"},
        )
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(self.client.get(f"/api/toros/customers/{tc['id']}").json()["balance"], 0.0)
        self.assertEqual(self._kasa("TOROS_KASA"), D("1350.00"))
        wo = self.client.get(f"/api/toros/work-orders/{wo_id}").json()
        self.assertEqual(wo["remaining_amount"], 0.0)
        # Patron bakiye düzelt
        r = self.client.post(f"/api/toros/customers/{tc['id']}/balance-adjust", json={"new_balance": 250, "note": "Devir bakiyesi"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["balance"], 250.0)
        self.current = self.staff
        r = self.client.post(f"/api/toros/customers/{tc['id']}/balance-adjust", json={"delta": 10, "note": "Deneme"})
        self.assertEqual(r.status_code, 403)


class TestOnParFlexibleSales(_ApiBase):
    def test_cart_final_total_mixed_partial_payment(self):
        # 2 x 687.50 = 1375 -> anlaşılan 1300; 500 Nakit + 300 Kart, 500 cariye
        r = self.client.post(
            "/api/sales/bulk",
            json={
                "items": [{"spare_part_id": self.part_id, "quantity": 2}],
                "discount_mode": "FINAL_TOTAL",
                "discount_value": 1300,
                "payments": [{"payment_method": "Nakit", "amount": 500}, {"payment_method": "Kredi Kartı", "amount": 300}],
                "customer_id": self.cust_id,
            },
        )
        self.assertEqual(r.status_code, 200, r.text)
        sale = r.json()[0]
        self.assertEqual(sale["total_price"], 1300.0)
        self.assertEqual(sale["discount_amount"], 75.0)
        self.assertEqual(sale["credit_amount"], 500.0)
        self.assertEqual(sale["payment_method"], "Karma")
        self.assertEqual(self._kasa("ONPAR_KASA"), D("800.00"))
        cust = self._q(lambda s: s.get(models.Customer, self.cust_id))
        self.assertEqual(D(str(cust.onpar_balance)), D("500.00"))
        cash_rows = self._q(lambda s: s.query(models.CashTransaction).count())
        self.assertEqual(cash_rows, 2)
        # İptal: kasa 800 iade, cari 500 düşer, stok geri
        d = self.client.delete(f"/api/sales/{sale['id']}")
        self.assertEqual(d.status_code, 200, d.text)
        self.assertEqual(self._kasa("ONPAR_KASA"), D("0.00"))
        cust = self._q(lambda s: s.get(models.Customer, self.cust_id))
        self.assertEqual(D(str(cust.onpar_balance)), D("0.00"))
        self.assertEqual(self._stock(), 20)

    def test_partial_payment_requires_customer(self):
        r = self.client.post(
            "/api/sales/bulk",
            json={"items": [{"spare_part_id": self.part2_id, "quantity": 1}], "payments": [{"payment_method": "Nakit", "amount": 50}]},
        )
        self.assertEqual(r.status_code, 400)

    def test_line_override_percent_and_staff_limit(self):
        self.client.put("/api/settings/discount-policy", json={"staff_max_discount_percent": 5})
        self.current = self.staff
        r = self.client.post(
            "/api/sales/bulk",
            json={"items": [{"spare_part_id": self.part2_id, "quantity": 1, "line_discount_mode": "PERCENT", "line_discount_value": 10}]},
        )
        self.assertEqual(r.status_code, 403, r.text)
        r = self.client.post(
            "/api/sales/bulk",
            json={"items": [{"spare_part_id": self.part2_id, "quantity": 1, "line_discount_mode": "PERCENT", "line_discount_value": 5}]},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()[0]["total_price"], 190.0)
        # Personel zararına satamaz (maliyet 100)
        r = self.client.post(
            "/api/sales/bulk",
            json={"items": [{"spare_part_id": self.part2_id, "quantity": 1, "unit_price": 90}], "allow_below_cost": True},
        )
        self.assertEqual(r.status_code, 403, r.text)
        # Patron limitsiz, zararına satışı onaylayarak yapabilir
        self.current = self.patron
        r = self.client.post(
            "/api/sales",
            json={"spare_part_id": self.part2_id, "quantity": 1, "unit_price": 90},
        )
        self.assertEqual(r.status_code, 409, r.text)
        r = self.client.post(
            "/api/sales",
            json={"spare_part_id": self.part2_id, "quantity": 1, "unit_price": 90, "allow_below_cost": True},
        )
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["total_price"], 90.0)
        self.assertEqual(self._q(lambda s: D(str(s.get(models.SparePart, self.part2_id).sell_price))), D("200.00"))

    def test_legacy_bulk_payload_unchanged(self):
        r = self.client.post(
            "/api/sales/bulk",
            json={"items": [{"spare_part_id": self.part2_id, "quantity": 2, "payment_method": "Nakit"}]},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()[0]["total_price"], 400.0)
        self.assertEqual(self._kasa("ONPAR_KASA"), D("400.00"))

    def test_post_hoc_sale_adjust_patron(self):
        r = self.client.post(
            "/api/sales/bulk",
            json={"items": [{"spare_part_id": self.part2_id, "quantity": 2, "payment_method": "Nakit"}]},
        )
        sid = r.json()[0]["id"]
        a = self.client.post(f"/api/sales/{sid}/adjust", json={"new_total": 380, "note": "Yuvarlama"})
        self.assertEqual(a.status_code, 200, a.text)
        self.assertEqual(a.json()["total_price"], 380.0)
        self.assertEqual(self._kasa("ONPAR_KASA"), D("380.00"))
        logs = self._q(lambda s: s.query(models.AuditLog).filter(models.AuditLog.action == "SALE_TOTAL_ADJUSTED").count())
        self.assertEqual(logs, 1)
        self.current = self.staff
        self.assertEqual(self.client.post(f"/api/sales/{sid}/adjust", json={"new_total": 1, "note": "xxx"}).status_code, 403)

    def test_customer_rounding_collection_and_balance_adjust_and_archive(self):
        self.client.post(f"/api/customers/{self.cust_id}/transaction", json={"amount": 4850, "transaction_type": "BORCLANDIRMA"})
        r = self.client.post(
            f"/api/customers/{self.cust_id}/transaction",
            json={"amount": 4800, "discount_amount": 50, "transaction_type": "TAHSILAT"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["onpar_balance"], 0.0)
        self.assertEqual(self._kasa("ONPAR_KASA"), D("4800.00"))
        r = self.client.post(f"/api/customers/{self.cust_id}/balance-adjust", json={"delta": -20, "note": "Alacak düzeltme"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["onpar_balance"], -20.0)
        # Soft delete + arşivden geri yükle
        self.assertEqual(self.client.delete(f"/api/customers/{self.cust_id}").status_code, 200)
        self.assertFalse(any(c["id"] == self.cust_id for c in self.client.get("/api/customers").json()))
        self.assertEqual(self.client.post(f"/api/archive/customers/{self.cust_id}/restore").status_code, 200)
        self.assertTrue(any(c["id"] == self.cust_id for c in self.client.get("/api/customers").json()))
        # Parça arşivden barkoduyla geri döner
        self.assertEqual(self.client.delete(f"/api/spare-parts/{self.part2_id}").status_code, 200)
        self.assertEqual(self.client.post(f"/api/archive/parts/{self.part2_id}/restore").status_code, 200)
        self.assertEqual(self.client.get("/api/spare-parts/8690000000028").status_code, 200)


if __name__ == "__main__":
    unittest.main()
