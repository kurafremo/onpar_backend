"""Faz 0 güvenlik sertleştirmesi: kayıt, üretim ayarları, hız sınırı, yükleme ve indirim yetkisi."""

import atexit
import io
import os
import subprocess
import sys
import unittest
import zipfile
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault("SQLALCHEMY_DATABASE_URL", "sqlite:///:memory:")
BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import models
from api.auth_router import FAILED_LOGIN_ATTEMPTS
from api.deps import create_access_token, get_client_ip, set_app_setting
from config.settings import parse_origins, settings
from database import engine as app_engine, get_db
from main import app, get_password_hash
from services import rate_limiter
from services.upload_security import (
    IMAGE_EXTENSIONS,
    LIST_EXTENSIONS,
    MAX_IMAGE_BYTES,
    MAX_LIST_BYTES,
    stored_filename,
    validate_upload,
)

# main.py içe aktarılırken açılan bellek içi motor süreç sonunda kapatılır (ResourceWarning önlenir).
atexit.register(app_engine.dispose)

LIMITERS = (
    rate_limiter.login_limiter,
    rate_limiter.password_limiter,
    rate_limiter.ai_limiter,
    rate_limiter.bulk_scan_limiter,
)


class Phase0Base(unittest.TestCase):
    with_users = True

    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        models.Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(bind=self.engine)

        def override_get_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(app)
        self._reset_limits()
        self.addCleanup(self._reset_limits)
        if self.with_users:
            with self.Session() as db:
                for name, role in (("patron1", "patron"), ("satis1", "parts_sales")):
                    db.add(models.User(username=name, hashed_password=get_password_hash("Sifre123"), role=role, is_active=True))
                db.commit()
        self.patron = {"Authorization": f"Bearer {create_access_token({'sub': 'patron1'})}"}
        self.staff = {"Authorization": f"Bearer {create_access_token({'sub': 'satis1'})}"}

    def _reset_limits(self):
        FAILED_LOGIN_ATTEMPTS.clear()
        for limiter in LIMITERS:
            limiter.reset()

    def tearDown(self):
        app.dependency_overrides.clear()
        self.engine.dispose()


class TestRegisterAndStaff(Phase0Base):
    NEW = {"username": "yeni_usta", "password": "Sifre123", "role": "mechanic"}

    def test_anonymous_and_staff_cannot_register_on_any_path(self):
        for path in ("/register", "/register/", "/api/register", "/api/register/"):
            self.assertEqual(self.client.post(path, json=self.NEW).status_code, 401, path)
            self.assertEqual(self.client.post(path, json=self.NEW, headers=self.staff).status_code, 403, path)
        with self.Session() as db:
            self.assertEqual(db.query(models.User).count(), 2)

    def test_master_key_alone_does_not_open_anonymous_registration(self):
        with patch.object(settings, "ADMIN_MASTER_KEY", "anahtar"):
            r = self.client.post("/api/register", json={**self.NEW, "role": "patron", "master_key": "anahtar"})
        self.assertEqual(r.status_code, 401)

    def test_manager_creates_lists_and_deactivates_staff(self):
        r = self.client.post("/api/register", json=self.NEW, headers=self.patron)
        self.assertEqual(r.status_code, 201, r.text)
        uid = r.json()["id"]
        self.assertEqual(r.json()["role"], "mechanic")
        usta = {"Authorization": f"Bearer {create_access_token({'sub': 'yeni_usta'})}"}
        self.assertEqual(self.client.get("/api/users/me", headers=usta).status_code, 200)

        r = self.client.put(f"/api/users/{uid}/status", json={"is_active": False}, headers=self.patron)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.client.get("/api/users/me", headers=usta).status_code, 401)
        listed = {u["username"]: u for u in self.client.get("/api/users", headers=self.patron).json()}
        self.assertFalse(listed["yeni_usta"]["is_active"])
        self.assertNotIn("hashed_password", listed["yeni_usta"])

    def test_staff_management_is_manager_only_and_self_lock_is_blocked(self):
        self.assertEqual(self.client.get("/api/users", headers=self.staff).status_code, 403)
        me = self.client.get("/api/users/me", headers=self.patron).json()["id"]
        body = {"is_active": False}
        self.assertEqual(self.client.put(f"/api/users/{me}/status", json=body, headers=self.staff).status_code, 403)
        self.assertEqual(self.client.put(f"/api/users/{me}/status", json=body, headers=self.patron).status_code, 400)


class TestFirstInstall(Phase0Base):
    with_users = False

    def test_first_patron_requires_master_key(self):
        body = {"username": "ilk_patron", "password": "Sifre123"}
        with patch.object(settings, "ADMIN_MASTER_KEY", "kurulum-anahtari"):
            self.assertEqual(self.client.post("/api/register", json=body).status_code, 403)
            r = self.client.post("/api/register", json={**body, "master_key": "kurulum-anahtari"})
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["role"], "patron")


STRONG_KEY = "k7Qe9vT2xLm4Rz8Wc1Yb6Nh3Jp5Sd0Fg"  # yalnız test değeri (32 karakter)
PG_URL = "postgresql://kullanici:sifre@127.0.0.1:1/yok"  # bağlanılmaz; yalnız adres biçimi


def run_python(code, **env):
    """Kodu temiz bir süreçte çalıştırır; boş değerler yereldeki .env'in araya girmesini önler."""
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code], cwd=BACKEND_DIR, env={**os.environ, **env},
        capture_output=True, text=True, encoding="utf-8", timeout=120,
    )


class TestProductionSettings(unittest.TestCase):
    def _run(self, env_value, **extra):
        # Üretim ayarı gerçek PostgreSQL adresi ister; motor, ağa çıkmamak için bellek içi SQLite'a çevrilir.
        code = (
            "import sqlalchemy\n"
            "real = sqlalchemy.create_engine\n"
            "sqlalchemy.create_engine = lambda url, **kw: real('sqlite:///:memory:')\n"
            "from fastapi.testclient import TestClient\n"
            "from main import app\n"
            "from config.settings import settings\n"
            "c = TestClient(app)\n"
            "print('RESULT', *[c.get(p).status_code for p in ('/docs', '/redoc', '/openapi.json')],"
            " ','.join(settings.CORS_ALLOWED_ORIGINS))\n"
        )
        out = run_python(code, **{
            "ENV": env_value, "SQLALCHEMY_DATABASE_URL": PG_URL, "SECRET_KEY": STRONG_KEY,
            "ALLOWED_ORIGINS": "", "CORS_ALLOWED_ORIGINS": "", **extra,
        })
        line = [ln for ln in out.stdout.splitlines() if ln.startswith("RESULT")]
        self.assertTrue(line, out.stderr[-2000:])
        return line[0].split()[1:]

    def test_docs_closed_and_cors_restricted_in_production(self):
        self.assertEqual(
            self._run("production"),
            ["404", "404", "404", "https://torosoto.com,https://www.torosoto.com"],
        )
        self.assertEqual(self._run("prod", ALLOWED_ORIGINS="*,https://a.com")[3], "https://a.com")

    def test_docs_open_in_development(self):
        self.assertEqual(self._run("development")[:3], ["200", "200", "200"])

    def test_parse_origins(self):
        self.assertEqual(parse_origins(" https://a.com/ , ,*", allow_wildcard=False), ["https://a.com"])


class TestProductionStartupGuards(unittest.TestCase):
    """ENV=production iken eksik/SQLite veritabanı veya zayıf SECRET_KEY ile süreç başlamamalı."""

    def _start(self, module="database", **env):
        return run_python(f"import {module}\nprint('BASLADI')", **{
            "ENV": "production", "SQLALCHEMY_DATABASE_URL": PG_URL, "SECRET_KEY": STRONG_KEY, **env,
        })

    def _assert_refused(self, out, expected):
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn("BASLADI", out.stdout)
        self.assertIn(expected, out.stderr + out.stdout)

    def test_missing_or_sqlite_database_url_is_refused(self):
        for url in ("", "   ", "sqlite:///./onpar_local_dev.db", "SQLite:///:memory:"):
            with self.subTest(url=url):
                self._assert_refused(self._start(SQLALCHEMY_DATABASE_URL=url), "SQLALCHEMY_DATABASE_URL")

    def test_api_entrypoint_is_refused_too(self):
        self._assert_refused(self._start("main", SQLALCHEMY_DATABASE_URL=""), "SQLALCHEMY_DATABASE_URL")
        self._assert_refused(self._start("main", SECRET_KEY="kisa"), "SECRET_KEY")

    def test_weak_secret_key_is_refused_without_leaking_it(self):
        weak = (
            "",
            "ONPAR_ENTERPRISE_SECRET_KEY_SUPER_SECURE_2026_CHANGE_ME",
            "BURAYI_DEGISTIR_" + "x" * 32,
            STRONG_KEY[:31],
            STRONG_KEY[:31] + " ",
        )
        for key in weak:
            with self.subTest(key=key):
                out = self._start("config.settings", SECRET_KEY=key)
                self._assert_refused(out, "SECRET_KEY")
                if key:
                    self.assertNotIn(key.strip(), out.stderr)

    def test_strong_production_settings_start(self):
        for env in ("production", "prod"):
            out = self._start(ENV=env)
            self.assertIn("BASLADI", out.stdout, out.stderr[-2000:])

    def test_development_keeps_sqlite_and_default_key(self):
        out = self._start(ENV="development", SQLALCHEMY_DATABASE_URL="", SECRET_KEY="")
        self.assertIn("BASLADI", out.stdout, out.stderr[-2000:])


class TestLegacyScrapingRemoved(unittest.TestCase):
    def test_no_browser_impersonation_left(self):
        for rel in ("config/settings.py", "services/scraper.py", "requirements.txt"):
            with open(os.path.join(BACKEND_DIR, rel), encoding="utf-8") as fh:
                text = fh.read().lower()
            for trace in ("mozilla/", "user_agent", "tbm=shop", "playwright", "google shopping", "verify=false"):
                self.assertFalse(trace in text, f"{rel}: {trace}")


class TestRateLimits(Phase0Base):
    def _login(self, ip, path="/api/login", user="yok"):
        return self.client.post(path, data={"username": user, "password": "x"}, headers={"CF-Connecting-IP": ip})

    def test_login_limited_per_ip_across_usernames_and_paths(self):
        paths = ("/login", "/login/", "/api/login", "/api/login/", "/login") * 2
        for i, path in enumerate(paths):
            self.assertEqual(self._login("203.0.113.5", path, f"kisi{i}").status_code, 400)
        r = self._login("203.0.113.5", user="baska")
        self.assertEqual(r.status_code, 429)
        self.assertIn("saniye sonra tekrar deneyin", r.json()["detail"])
        self.assertEqual(self._login("203.0.113.6").status_code, 400)

    def test_successful_logins_do_not_lock_shared_shop_ip(self):
        ip = {"CF-Connecting-IP": "203.0.113.7"}
        for i in range(9):
            self.assertEqual(self._login("203.0.113.7", user=f"yanlis{i}").status_code, 400)
        for _ in range(12):
            r = self.client.post("/api/login", data={"username": "satis1", "password": "Sifre123"}, headers=ip)
            self.assertEqual(r.status_code, 200, r.text)
        # Başarılı girişler önceki hatalı denemeleri silmez
        self.assertEqual(self._login("203.0.113.7", user="yanlis9").status_code, 400)
        self.assertEqual(self._login("203.0.113.7", user="yanlis10").status_code, 429)

    def test_window_expires(self):
        limiter = rate_limiter.SlidingWindowLimiter(1, 60, "deneme")
        with patch.object(rate_limiter.time, "monotonic", side_effect=[0.0, 30.0, 61.0]):
            limiter.hit("a")
            with self.assertRaises(HTTPException) as ctx:
                limiter.hit("a")
            self.assertEqual(ctx.exception.headers["Retry-After"], "30")
            limiter.hit("a")

    def test_proxy_headers_ignored_for_direct_public_peer(self):
        def req(peer, **headers):
            return SimpleNamespace(client=SimpleNamespace(host=peer), headers=headers)

        self.assertEqual(get_client_ip(req("8.8.8.8", **{"cf-connecting-ip": "1.1.1.1"})), "8.8.8.8")
        self.assertEqual(get_client_ip(req("172.18.0.1", **{"cf-connecting-ip": "1.1.1.1"})), "1.1.1.1")
        self.assertEqual(get_client_ip(req("127.0.0.1", **{"x-forwarded-for": "1.1.1.1, 10.0.0.1"})), "1.1.1.1")

    def test_ai_endpoints_share_twenty_per_minute_per_user(self):
        with patch("services.part_resolver.resolve_part", return_value={}):
            codes = [
                self.client.post("/api/ai/smart-barcode", json={"barcode": "123456"}, headers=self.staff).status_code
                for _ in range(21)
            ]
            self.assertEqual(codes, [200] * 20 + [429])
            self.assertEqual(
                self.client.post("/api/pricing/research", json={"oem_code": "X"}, headers=self.staff).status_code, 429
            )
            other = self.client.post("/api/ai/smart-barcode", json={"barcode": "123456"}, headers=self.patron)
            self.assertEqual(other.status_code, 200)

    def test_bulk_scan_limited_to_five_per_hour(self):
        with patch("api.pricing_router.agent_scheduler") as p_sched, patch("api.system_router.agent_scheduler"):
            p_sched.is_running_task = False
            codes = [self.client.post("/api/pricing/agent/run", headers=self.patron).status_code for _ in range(5)]
            self.assertEqual(codes, [200] * 5)
            for path in ("/api/pricing/agent/run", "/api/test-ajan"):
                self.assertEqual(self.client.post(path, headers=self.patron).status_code, 429, path)


class TestUploadSecurity(Phase0Base):
    URL = "/api/pricing/import-supplier-list"

    def _upload(self, name, content):
        return self.client.post(self.URL, files={"file": (name, content)}, headers=self.patron)

    def test_malicious_supplier_files_rejected(self):
        plain_zip = io.BytesIO()
        with zipfile.ZipFile(plain_zip, "w") as zf:
            zf.writestr("virus.exe", "MZ")
        cases = [
            ("liste.exe", b"MZ\x90\x00"),
            ("liste.html", b"<html></html>"),
            ("liste.xlsm", b"PK\x03\x04"),
            ("liste.csv", b"MZ\x90\x03abc"),
            ("liste.csv", b"\xef\xbb\xbf  <html><script>alert(1)</script>"),
            ("liste.csv", b"<svg onload=alert(1)>"),
            ("liste.xlsx", b"<html></html>"),
            ("liste.xlsx", plain_zip.getvalue()),
        ]
        for name, content in cases:
            self.assertEqual(self._upload(name, content).status_code, 400, (name, content[:12]))

    def test_size_limit_and_valid_csv(self):
        self.assertEqual(self._upload("buyuk.csv", b"a" * (MAX_LIST_BYTES + 1)).status_code, 413)
        r = self._upload("liste.csv", "OEM;Marka;Alış Fiyatı\nABC123;Bosch;100,50\n".encode())
        self.assertEqual(r.status_code, 200, r.text)

    def test_image_signatures(self):
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 8
        validate_upload("a.PNG", png, IMAGE_EXTENSIONS, MAX_IMAGE_BYTES)
        validate_upload("a.jpeg", b"\xff\xd8\xff\xe0", IMAGE_EXTENSIONS, MAX_IMAGE_BYTES)
        validate_upload("a.webp", b"RIFF0000WEBPVP8 ", IMAGE_EXTENSIONS, MAX_IMAGE_BYTES)
        bad = [("a.jpg", png, 400), ("a.png", b"<svg/>", 400), ("a.svg", b"<svg/>", 400),
               ("a.png", png + b"0" * MAX_IMAGE_BYTES, 413), ("a.png", b"", 400)]
        for name, content, code in bad:
            with self.assertRaises(HTTPException) as ctx:
                validate_upload(name, content, IMAGE_EXTENSIONS, MAX_IMAGE_BYTES)
            self.assertEqual(ctx.exception.status_code, code, name)

    def test_stored_filename_drops_client_name(self):
        self.assertRegex(stored_filename("../../etc/passwd.PNG"), r"^[0-9a-f]{32}\.png$")
        self.assertNotIn(".xls", LIST_EXTENSIONS)


class TestStaffDiscountBypasses(Phase0Base):
    def setUp(self):
        super().setUp()
        with self.Session() as db:
            set_app_setting(db, "staff_max_discount_percent", "10")
            cust = models.Customer(name="Cari", onpar_balance=Decimal("1000"))
            tc = models.TorosCustomer(full_name="Servis Cari", balance=Decimal("1000"))
            wo = models.WorkOrder(order_number="IE-1", status="CREATED")
            db.add_all([cust, tc, wo])
            db.flush()
            db.add(models.WorkOrderItem(
                work_order_id=wo.id, item_type="LABOR", description="İşçilik",
                quantity=1, unit_price=Decimal("1000"), total_price=Decimal("1000"),
            ))
            db.commit()
            self.cust_id, self.tc_id, self.wo_id = cust.id, tc.id, wo.id

    def test_collection_discount_respects_staff_limit(self):
        for url in (f"/api/customers/{self.cust_id}/transaction", f"/api/toros/customers/{self.tc_id}/transactions"):
            body = {"transaction_type": "TAHSILAT", "amount": 100, "discount_amount": 900}
            self.assertEqual(self.client.post(url, json=body, headers=self.staff).status_code, 403, url)
            ok = {"transaction_type": "TAHSILAT", "amount": 95, "discount_amount": 5}
            self.assertIn(self.client.post(url, json=ok, headers=self.staff).status_code, (200, 201), url)
        with self.Session() as db:
            self.assertEqual(db.get(models.TorosCustomer, self.tc_id).balance, Decimal("900.00"))

    def test_work_order_status_discount_respects_staff_limit(self):
        url = f"/api/toros/work-orders/{self.wo_id}/status"
        body = {"status": "CREATED", "discount_amount": 500}
        self.assertEqual(self.client.put(url, json=body, headers=self.staff).status_code, 403)
        r = self.client.put(url, json=body, headers=self.patron)
        self.assertEqual(r.status_code, 200, r.text)
        # Patronun verdiği iskontoyu aynen geri gönderen personel isteği engellenmez
        self.assertEqual(self.client.put(url, json=body, headers=self.staff).status_code, 200)

    def test_supplier_opening_balance_is_manager_only(self):
        body = {"name": "Toptancı", "balance": 5000}
        self.assertEqual(self.client.post("/api/suppliers", json=body, headers=self.staff).status_code, 403)
        self.assertIn(
            self.client.post("/api/suppliers", json={**body, "balance": 0}, headers=self.staff).status_code, (200, 201)
        )


if __name__ == "__main__":
    unittest.main()
