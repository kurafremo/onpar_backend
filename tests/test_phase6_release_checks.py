"""
Faz 6 - Kurulum öncesi kontroller: sürüm uyumluluk ucu, diske yazılmayan OnPar PDF'leri,
kritik uçlarda yetki ve yedekleme betiği.

Çalıştırma: python -m unittest tests.test_phase6_release_checks -v
"""

import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

# Test, .env içindeki gerçek veritabanı adresine asla bağlanmasın (main import'u tablo oluşturur)
os.environ.setdefault("SQLALCHEMY_DATABASE_URL", "sqlite://")

import models
from api.deps import get_current_user
from config.settings import settings
from database import Base, get_db
from main import app


def _files_under(folder: str) -> set:
    return {os.path.join(root, f) for root, _d, files in os.walk(folder) for f in files}


class Phase6TestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(bind=self.engine)
        self.db = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)()
        self.addCleanup(self.db.close)
        self.admin = models.User(username="patron", hashed_password="x", role="admin", is_active=True)
        self.staff = [
            models.User(username="usta", hashed_password="x", role="mechanic", is_active=True),
            models.User(username="satisci", hashed_password="x", role="parts_sales", is_active=True),
        ]
        self.db.add_all([self.admin, *self.staff])
        self.db.commit()
        app.dependency_overrides[get_db] = lambda: self.db
        self.addCleanup(app.dependency_overrides.clear)
        self.client = TestClient(app)

    def login(self, user):
        app.dependency_overrides[get_current_user] = lambda: user


class TestSystemVersion(Phase6TestCase):
    def test_public_on_every_path_with_contract_fields(self):
        for path in ("/system/version", "/system/version/", "/api/system/version", "/api/system/version/"):
            res = self.client.get(path)
            self.assertEqual(res.status_code, 200, path)
        body = res.json()
        self.assertEqual(body["server_version"], settings.VERSION)
        self.assertEqual(body["min_client_version"], settings.APP_MIN_SUPPORTED_VERSION)
        self.assertEqual(body["api_version"], 1)

    def test_leaks_no_environment_detail(self):
        body = self.client.get("/api/system/version").json()
        self.assertEqual(set(body), {
            "server_version", "api_version", "min_client_version",
            "latest_client_version", "release_notes", "download_url",
        })


class TestOnParPdf(Phase6TestCase):
    def setUp(self):
        super().setUp()
        customer = models.Customer(name="Çağlar Oto", onpar_balance=Decimal("500.00"))
        self.db.add(customer)
        self.db.commit()
        sales = [
            models.SaleRecord(
                part_name=name, quantity=1, unit_price=Decimal("250"), total_price=Decimal("250"),
                payment_method="Açık Hesap", customer_id=customer.id,
                # UTC 22:30 = İstanbul'da ertesi gün 01:30
                sale_date=datetime(2026, 12, 19, 22, 30, tzinfo=timezone.utc),
            )
            for name in ("Balata", "Disk")
        ]
        self.db.add_all(sales)
        self.db.commit()
        self.ids = [s.id for s in sales]
        self.receipt = f"/api/sales/{self.ids[0]}/receipt-pdf"
        self.statement = f"/api/customers/{customer.id}/statement-pdf"
        self.customer_id = customer.id

    def test_bytes_with_istanbul_time_and_nothing_on_disk(self):
        static = os.path.join(BACKEND_DIR, "static")
        before = _files_under(static)
        self.login(self.staff[1])
        for url, name in (
            (self.receipt, f"ONPAR_SATIS_FISI_{self.ids[0]}.pdf"),
            (f"{self.receipt}?sale_ids={self.ids[0]},{self.ids[1]}", f"ONPAR_SATIS_FISI_SEPET_{self.ids[0]}.pdf"),
            (self.statement, f"ONPAR_CARI_EKSTRE_{self.customer_id}.pdf"),
        ):
            with patch("services.pdf_generator.datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(2026, 12, 20, 21, 5, tzinfo=timezone.utc)
                res = self.client.get(url)
            self.assertEqual(res.status_code, 200, res.text[:200])
            self.assertEqual(res.headers["content-type"], "application/pdf")
            self.assertIn(f'filename="{name}"', res.headers["content-disposition"])
            self.assertIn("no-store", res.headers["cache-control"])
            self.assertNotIn("static", str(res.headers))
            text = re.sub(r"\s+", " ", " ".join(p.extract_text() for p in PdfReader(io.BytesIO(res.content)).pages))
            self.assertIn("20.12.2026 01:30", text)
            self.assertNotIn("19.12.2026", text)
            self.assertIn("Düzenlenme Tarihi: 21.12.2026 00:05", text)
        self.assertEqual(_files_under(static), before)

    def test_requires_login(self):
        for url in (self.receipt, self.statement):
            self.assertEqual(self.client.get(url).status_code, 401)

    def test_url_format_points_to_the_protected_endpoint(self):
        self.login(self.staff[1])
        for url in (f"{self.receipt}?sale_ids={self.ids[0]},{self.ids[1]}&", f"{self.statement}?"):
            target = self.client.get(f"{url}response_format=url").json()["pdf_url"]
            self.assertNotIn("static", target)
            res = self.client.get(target)
            self.assertTrue(res.content.startswith(b"%PDF"))
        self.assertIn("SEPET", self.client.get(
            self.client.get(f"{self.receipt}?sale_ids={self.ids[0]},{self.ids[1]}&response_format=url").json()["pdf_url"]
        ).headers["content-disposition"])

    def test_missing_records_return_404(self):
        self.login(self.admin)
        for url in ("/api/sales/9999/receipt-pdf", "/api/customers/9999/statement-pdf"):
            self.assertEqual(self.client.get(url).status_code, 404)


CRITICAL_ENDPOINTS = [
    ("POST", "/pricing/pending-approvals/1/action"),
    ("POST", "/pricing/pending-approvals/bulk-approve"),
    ("POST", "/pricing/pending-approvals/bulk-reject"),
    ("POST", "/pricing/pending-approvals/bulk-delete"),
    ("GET", "/pricing/pending-approvals/zero-price-cleanup"),
    ("POST", "/pricing/pending-approvals/zero-price-cleanup"),
    ("POST", "/pricing/price-history/1/revert"),
    ("POST", "/pricing/price-history/batch/B1/revert"),
    ("POST", "/spare-parts/approve-price/1"),
    ("POST", "/spare-parts/reject-price/1"),
    ("POST", "/sale-price-queue/apply"),
    ("POST", "/sale-price-queue/dismiss"),
    ("POST", "/sale-price-queue/1/apply"),
    ("POST", "/sale-price-queue/1/dismiss"),
    ("POST", "/purchase-invoices/1/approve"),
    ("POST", "/purchase-invoices/1/reject"),
    ("POST", "/purchase-invoices/1/revert"),
    ("GET", "/archive"),
    ("POST", "/archive/spare_parts/1/restore"),
    ("GET", "/toros/work-orders/1/pdf?variant=owner"),
]


class TestCriticalRbac(Phase6TestCase):
    def test_staff_gets_403_and_anonymous_401(self):
        for method, path in CRITICAL_ENDPOINTS:
            for prefix in ("/api", ""):
                url = prefix + path
                app.dependency_overrides.pop(get_current_user, None)
                with self.subTest(url=url, user=None):
                    self.assertEqual(self.client.request(method, url, json={}).status_code, 401)
                for user in self.staff:
                    self.login(user)
                    with self.subTest(url=url, user=user.role):
                        self.assertEqual(self.client.request(method, url, json={}).status_code, 403)

    def test_admin_is_not_blocked(self):
        self.login(self.admin)
        for method, path in CRITICAL_ENDPOINTS:
            with self.subTest(path=path):
                self.assertNotIn(self.client.request(method, "/api" + path, json={}).status_code, (401, 403))


def _find_bash():
    """Windows'ta PATH'teki bash WSL olabilir; yalnız Git Bash kabul edilir."""
    if os.name != "nt":
        return shutil.which("bash")
    return next((p for p in (r"C:\Program Files\Git\bin\bash.exe",) if os.path.exists(p)), None)


BASH = _find_bash()

FAKE_DOCKER = """#!/usr/bin/env bash
# Gerçek docker yerine: pg_dump sahte içerik verir, tar yerel klasörde çalışır.
[ "$2" = "-i" ] && { cat > /dev/null; exit 0; }
case "$2" in
  *postgres*) echo SAHTE_DOKUM ;;
  *) [ -n "${TAR_FAILS:-}" ] && exit 2; shift 2; [ "$3" = /app ] && set -- "$1" "$2" "$FAKE_APP" "${@:4}"; exec "$@" ;;
esac
"""


@unittest.skipUnless(BASH, "bash bulunamadı")
class TestBackupScript(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        for d in ("scripts", "bin", "yedek"):
            os.makedirs(os.path.join(self.root, d))
        shutil.copy(os.path.join(BACKEND_DIR, "scripts", "backup_db.sh"), os.path.join(self.root, "scripts"))
        fake = os.path.join(self.root, "bin", "docker")
        with open(fake, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(FAKE_DOCKER)
        os.chmod(fake, 0o755)

    def run_backup(self, **env):
        script = (
            'cd "$(cygpath -u "$1" 2>/dev/null || echo "$1")" && export PATH="$PWD/bin:$PATH" FAKE_APP="$PWD" '
            'BACKUP_DIR="$PWD/yedek" ENV_FILE="$PWD/yok" && bash scripts/backup_db.sh'
        )
        clean = {k: v for k, v in os.environ.items() if k != "BACKUP_PASSPHRASE"}
        return subprocess.run(
            [BASH, "-c", script, "bash", self.root], env={**clean, **env},
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )

    def add_invoice(self):
        folder = os.path.join(self.root, "private_uploads", "invoices")
        os.makedirs(folder)
        with open(os.path.join(folder, "fatura.xml"), "w", encoding="utf-8") as fh:
            fh.write("<Invoice/>")

    def backups(self):
        return sorted(os.listdir(os.path.join(self.root, "yedek")))

    def test_missing_folder_is_skipped_without_error(self):
        res = self.run_backup()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("private_uploads klasörü yok", res.stdout)
        self.assertEqual(len(self.backups()), 1)

    def test_uploads_are_archived_and_only_own_old_files_deleted(self):
        self.add_invoice()
        old = os.path.join(self.root, "yedek", "onpar_private_uploads_2020-01-01_000000.tar.gz")
        other = os.path.join(self.root, "yedek", "baskasinin.tar.gz")
        for path in (old, other):
            open(path, "w").close()
            os.utime(path, (1, 1))
        res = self.run_backup()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(other))
        archive = next(f for f in self.backups() if f.startswith("onpar_private_uploads_"))
        self.assertRegex(archive, r"^onpar_private_uploads_\d{4}-\d\d-\d\d_\d{6}\.tar\.gz$")
        with tarfile.open(os.path.join(self.root, "yedek", archive)) as tar:
            self.assertIn("private_uploads/invoices/fatura.xml", tar.getnames())

    def test_archive_is_encrypted_like_the_database(self):
        self.add_invoice()
        res = self.run_backup(BACKUP_PASSPHRASE="test-parolasi")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertTrue(all(f.endswith(".enc") for f in self.backups()), self.backups())
        self.assertEqual(len(self.backups()), 2)

    def test_failed_archive_reports_error_and_keeps_every_backup(self):
        self.add_invoice()
        old = os.path.join(self.root, "yedek", "onpar_db_2020-01-01_000000.dump")
        open(old, "w").close()
        os.utime(old, (1, 1))
        res = self.run_backup(TAR_FAILS="1")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("HATA", res.stderr)
        self.assertTrue(os.path.exists(old))
        self.assertTrue(any(f.endswith(".dump") and "2020" not in f for f in self.backups()))
        self.assertFalse(any("private_uploads" in f for f in self.backups()))


if __name__ == "__main__":
    unittest.main()
