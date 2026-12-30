"""
Satış defteri - sunucu taraflı tarih filtresi, sayfalama ve özet
(GET /api/sales/history ve GET /api/sales/history/paged).

Çalıştırma: python -m unittest tests.test_sales_history_paging -v
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

# Test, .env içindeki gerçek veritabanı adresine asla bağlanmasın (main import'u tablo oluşturur)
os.environ["SQLALCHEMY_DATABASE_URL"] = "sqlite://"

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateTable

import models
from api.deps import get_current_user
from database import Base, get_db
from main import app

HISTORY = "/api/sales/history"
PAGED = "/api/sales/history/paged"


def utc(y, m, d, hh=12, mm=0, ss=0):
    return datetime(y, m, d, hh, mm, ss, tzinfo=timezone.utc)


class SalesHistoryTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = self.SessionLocal()
        self.addCleanup(self.db.close)
        self.admin = models.User(username="patron", hashed_password="x", role="admin", is_active=True)
        self.staff = models.User(username="tezgah", hashed_password="x", role="parts_sales", is_active=True)
        self.db.add_all([self.admin, self.staff])
        self.db.commit()
        app.dependency_overrides[get_db] = lambda: self.db
        self.addCleanup(app.dependency_overrides.clear)
        self.client = TestClient(app)

    def login(self, user):
        app.dependency_overrides[get_current_user] = lambda: user

    def sale(self, when=None, total="100.00", **extra):
        values = dict(
            part_name="Yağ Filtresi", quantity=1, unit_price=Decimal(total), total_price=Decimal(total),
            unit_buy_price=Decimal("60.00"), sale_date=when or utc(2026, 12, 10), payment_method="Nakit",
        )
        values.update(extra)
        row = models.SaleRecord(**values)
        self.db.add(row)
        self.db.commit()
        return row

    def paged(self, **params):
        resp = self.client.get(PAGED, params=params)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def ids(self, **params):
        return {s["id"] for s in self.paged(**params)["items"]}


class TestAccess(SalesHistoryTestCase):
    def test_401_without_login(self):
        for url in (HISTORY, PAGED, "/sales/history/paged"):
            self.assertEqual(self.client.get(url).status_code, 401, url)

    def test_all_aliases_answer(self):
        self.login(self.admin)
        self.sale()
        for url in (PAGED, PAGED + "/", "/sales/history/paged", "/sales/history/paged/"):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, url)
            self.assertEqual(resp.json()["total"], 1, url)

    def test_purchase_cost_is_hidden_from_staff_only(self):
        row = self.sale()
        self.login(self.staff)
        self.assertIsNone(self.paged()["items"][0]["unit_buy_price"])
        self.assertIsNone(self.client.get(HISTORY).json()[0]["unit_buy_price"])
        self.login(self.admin)
        self.assertEqual(self.paged()["items"][0]["unit_buy_price"], 60.0)
        self.assertEqual(self.client.get(HISTORY).json()[0]["unit_buy_price"], 60.0)
        self.db.commit()
        self.db.refresh(row)
        self.assertEqual(row.unit_buy_price, Decimal("60.00"))  # gizleme veritabanına yazılmaz


class TestLegacyHistory(SalesHistoryTestCase):
    def setUp(self):
        super().setUp()
        self.login(self.admin)

    def test_still_returns_list_and_reports_total(self):
        for i in range(125):
            self.sale(utc(2026, 12, 1) + timedelta(minutes=i))
        self.sale(is_deleted=True)
        resp = self.client.get(HISTORY)
        self.assertIsInstance(resp.json(), list)
        self.assertEqual(len(resp.json()), 100)
        self.assertEqual(resp.headers["X-Total-Count"], "125")
        rest = self.client.get(HISTORY, params={"offset": 100})
        self.assertEqual(len(rest.json()), 25)
        self.assertEqual(rest.headers["X-Total-Count"], "125")
        self.assertFalse({s["id"] for s in resp.json()} & {s["id"] for s in rest.json()})

    def test_date_filter_and_validation(self):
        inside = self.sale(utc(2026, 12, 10))
        self.sale(utc(2026, 12, 12))
        resp = self.client.get("/sales/history", params={"start_date": "2026-12-10", "end_date": "2026-12-10"})
        self.assertEqual([s["id"] for s in resp.json()], [inside.id])
        bad = self.client.get(HISTORY, params={"start_date": "2026-12-11", "end_date": "2026-12-10"})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.client.get(HISTORY, params={"limit": 501}).status_code, 422)


class TestPaging(SalesHistoryTestCase):
    def setUp(self):
        super().setUp()
        self.login(self.admin)

    def test_pages_cover_every_row_once_even_with_equal_timestamps(self):
        # Sepet satışlarında tüm kalemler aynı saniyeyi taşır; sıralama yine de kararlı olmalı.
        rows = [self.sale(utc(2026, 12, 10), total="10.10", discount_amount=Decimal("0.10")) for _ in range(125)]
        self.sale(total="999.00", discount_amount=Decimal("99.00"), is_deleted=True)
        seen = []
        for offset, count, more in ((0, 50, True), (50, 50, True), (100, 25, False)):
            page = self.paged(offset=offset)
            self.assertEqual(len(page["items"]), count)
            self.assertEqual((page["total"], page["limit"], page["offset"]), (125, 50, offset))
            self.assertIs(page["has_more"], more)
            # Özet sayfadan bağımsızdır ve kuruş kaymaz
            self.assertEqual(
                page["summary"], {"sale_count": 125, "total_amount": 1262.5, "total_discount": 12.5}
            )
            seen += [s["id"] for s in page["items"]]
        self.assertEqual(seen, sorted((r.id for r in rows), reverse=True))

    def test_has_more_is_false_when_page_ends_exactly_at_total(self):
        for _ in range(4):
            self.sale()
        self.assertIs(self.paged(limit=2, offset=0)["has_more"], True)
        self.assertIs(self.paged(limit=2, offset=2)["has_more"], False)

    def test_empty_result(self):
        self.assertEqual(self.paged(), {
            "items": [], "total": 0, "limit": 50, "offset": 0, "has_more": False,
            "summary": {"sale_count": 0, "total_amount": 0.0, "total_discount": 0.0},
        })

    def test_limits_are_enforced(self):
        for params in ({"limit": 0}, {"limit": 201}, {"offset": -1}):
            self.assertEqual(self.client.get(PAGED, params=params).status_code, 422, params)


class TestDateBoundaries(SalesHistoryTestCase):
    def setUp(self):
        super().setUp()
        self.login(self.admin)

    def test_istanbul_midnight(self):
        before = self.sale(utc(2026, 12, 9, 20, 59, 59))   # 9 Aralık 23:59:59 TSİ
        midnight = self.sale(utc(2026, 12, 9, 21, 0))      # 10 Aralık 00:00 TSİ
        half_past = self.sale(utc(2026, 12, 9, 21, 30))    # 10 Aralık 00:30 TSİ
        last = self.sale(utc(2026, 12, 10, 20, 59, 59))    # 10 Aralık 23:59:59 TSİ
        after = self.sale(utc(2026, 12, 10, 21, 0))        # 11 Aralık 00:00 TSİ
        day = self.paged(start_date="2026-12-10", end_date="2026-12-10")
        self.assertEqual({s["id"] for s in day["items"]}, {midnight.id, half_past.id, last.id})
        self.assertEqual(day["summary"]["sale_count"], 3)
        self.assertEqual(self.ids(end_date="2026-12-09"), {before.id})
        self.assertEqual(self.ids(start_date="2026-12-11"), {after.id})

    def test_reversed_range_is_400_in_turkish(self):
        resp = self.client.get(PAGED, params={"start_date": "2026-12-11", "end_date": "2026-12-10"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Başlangıç tarihi", resp.json()["detail"])

    def test_calendar_extremes_do_not_crash(self):
        for params in ({"start_date": "0001-01-01"}, {"end_date": "9999-12-31"}):
            self.assertEqual(self.client.get(PAGED, params=params).status_code, 400, params)


class TestFilters(SalesHistoryTestCase):
    def setUp(self):
        super().setUp()
        self.login(self.admin)

    def test_deleted_rows_are_excluded(self):
        kept = self.sale()
        self.sale(is_deleted=True)
        page = self.paged()
        self.assertEqual([s["id"] for s in page["items"]], [kept.id])
        self.assertEqual(page["summary"]["total_amount"], 100.0)

    def test_plate_and_date_combine(self):
        hit = self.sale(utc(2026, 12, 10), total="70.00", vehicle_plate="34ABC123")
        self.sale(utc(2026, 12, 12), vehicle_plate="34ABC123")
        self.sale(utc(2026, 12, 10), vehicle_plate="06XYZ77")
        page = self.paged(plate="34 abc", start_date="2026-12-10", end_date="2026-12-10")
        self.assertEqual([s["id"] for s in page["items"]], [hit.id])
        self.assertEqual(page["summary"], {"sale_count": 1, "total_amount": 70.0, "total_discount": 0.0})

    def test_search_matches_customer_part_code_and_sale_number(self):
        part = models.SparePart(name="Balata", barcode="8690001", oem_code="7701208265",
                                buy_price=Decimal("1"), sell_price=Decimal("2"))
        customer = models.Customer(name="Mehmet Kaya", company_name="Kaya Oto")
        self.db.add_all([part, customer])
        self.db.commit()
        buyer = self.sale(buyer_name="Ayşe Usta")
        coded = self.sale(spare_part_id=part.id, part_name="Ön Balata")
        account = self.sale(customer_id=customer.id)
        self.assertEqual(self.ids(search="ayşe"), {buyer.id})
        self.assertEqual(self.ids(search="Ön bal"), {coded.id})
        self.assertEqual(self.ids(search="1208265"), {coded.id})
        self.assertEqual(self.ids(search="8690001"), {coded.id})
        self.assertEqual(self.ids(search="mehmet"), {account.id})
        self.assertEqual(self.ids(search="kaya oto"), {account.id})
        self.assertEqual(self.ids(search=str(buyer.id)) & {buyer.id}, {buyer.id})
        self.assertEqual(self.ids(search=f"FIS-{coded.id:05d}"), {coded.id})
        self.assertEqual(self.ids(search=f"#{coded.id}"), {coded.id})

    def test_search_wildcards_are_not_interpreted(self):
        self.sale(part_name="Yağ Filtresi")
        self.assertEqual(self.ids(search="Y%i"), set())
        self.assertEqual(self.ids(search="Ya_ Filtresi"), set())

    def test_filter_of_only_unusable_characters_matches_nothing(self):
        self.sale()
        self.assertEqual(self.paged(search="%_")["total"], 0)
        self.assertEqual(self.paged(plate="--")["total"], 0)
        self.assertEqual(self.paged(search="  ", plate=" ")["total"], 1)  # boşluk = filtre yok

    def test_payment_method(self):
        cash = self.sale()
        card = self.sale(payment_method="Kredi Kartı")
        transfer = self.sale(payment_method="Havale")
        eft = self.sale(payment_method="Havale/EFT")
        virman = self.sale(payment_method="Nakit", sale_type="TOROS_VIRMAN")
        self.assertEqual(self.ids(payment_method="Nakit"), {cash.id})
        self.assertEqual(self.ids(payment_method="Kredi Kartı"), {card.id})
        self.assertEqual(self.ids(payment_method="Havale/EFT"), {transfer.id, eft.id})
        self.assertEqual(self.ids(payment_method="TOROS_VIRMAN"), {virman.id})


class TestPostgresCompatibility(SalesHistoryTestCase):
    def test_tables_and_queries_compile_for_postgresql(self):
        dialect = postgresql.dialect()
        for table in Base.metadata.sorted_tables:
            str(CreateTable(table).compile(dialect=dialect))
        self.assertIn(
            "sale_date TIMESTAMP WITH TIME ZONE",
            str(CreateTable(models.SaleRecord.__table__).compile(dialect=dialect)),
        )
        statements = []

        @event.listens_for(self.db, "do_orm_execute")
        def capture(state):
            statements.append(state.statement)

        self.login(self.admin)
        self.sale()
        self.paged(start_date="2026-12-01", end_date="2026-12-31", plate="34", search="FIS-1",
                   payment_method="Havale")
        self.assertGreaterEqual(len(statements), 2)
        for stmt in statements:
            stmt.compile(dialect=dialect)


if __name__ == "__main__":
    unittest.main()
