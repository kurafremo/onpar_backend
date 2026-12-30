"""
On-Par & Toros Otomotiv ERP & POS - Enterprise Backend Entrypoint
Version: 4.7.0 (Clean Architecture Modüler Router Mimarisi)
"""

import asyncio
from contextlib import asynccontextmanager
import logging
import os
import sys

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import inspect, text
from starlette.exceptions import HTTPException as StarletteHTTPException

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("on_par_api")

load_dotenv()

if not os.getenv("SQLALCHEMY_DATABASE_URL"):
    print("KRITIK HATA: .env dosyasi veya SQLALCHEMY_DATABASE_URL bulunamadi!")
    sys.exit(1)

import models
from api.admin_agents_router import admin_agents_router
from api.ai_router import ai_router
from api.archive_router import archive_router
from api.auth_router import FAILED_LOGIN_ATTEMPTS, auth_router
from api.cash_router import cash_router
from api.customers_router import customers_router
from api.deps import (
    get_client_ip,
    get_current_user,
    get_password_hash,
    log_audit_trail,
    require_admin,
    verify_password,
)
from api.executive_router import executive_router
from api.parts_router import parts_router
from api.pricing_router import pricing_router
from api.purchase_invoices_router import purchase_invoices_router
from api.sale_price_queue_router import sale_price_queue_router
from api.sales_router import sales_router
from api.suppliers_router import suppliers_router
from api.system_router import system_router
from api.toros_router import toros_router
from config.settings import settings
from database import engine
from services.scheduler import agent_scheduler


def ensure_database_schema_columns(db_engine) -> None:
    """Mevcut PostgreSQL / SQLite veritabanlarında eksik tablo ve sütunları idempotent olarak doğrular ve ekler."""
    try:
        insp = inspect(db_engine)
        existing_tables = set(insp.get_table_names())
        migrations = {
            "sale_records": [
                ("sale_type", "VARCHAR(30) NOT NULL DEFAULT 'RETAIL'"),
                ("work_order_id", "INTEGER"),
                ("work_order_item_id", "INTEGER"),
                ("intercompany_tx_id", "INTEGER"),
                ("vehicle_plate", "VARCHAR(20)"),
                ("buyer_name", "VARCHAR(150)"),
                ("list_unit_price", "NUMERIC(10, 2)"),
                ("discount_amount", "NUMERIC(10, 2)"),
                ("credit_amount", "NUMERIC(10, 2)"),
            ],
            "customers": [
                ("deleted_at", "TIMESTAMP WITH TIME ZONE"),
            ],
            "spare_parts": [
                ("market_reference_price", "NUMERIC(10, 2)"),
                ("market_reference_at", "TIMESTAMP WITH TIME ZONE"),
                ("last_purchase_price", "NUMERIC(10, 2)"),
                ("avg_purchase_cost", "NUMERIC(10, 2)"),
            ],
            "supplier_transactions": [
                ("due_date", "DATE"),
            ],
            "pending_price_approvals": [
                ("confidence_score", "INTEGER"),
                ("source_name", "VARCHAR(200)"),
                ("raw_matched_title", "TEXT"),
                ("vat_included", "BOOLEAN"),
                ("fetched_at", "TIMESTAMP WITH TIME ZONE"),
                ("is_outlier", "BOOLEAN DEFAULT FALSE"),
                ("match_type", "VARCHAR(30)"),
            ],
            "toros_vehicles": [
                ("is_deleted", "BOOLEAN NOT NULL DEFAULT FALSE"),
                ("deleted_at", "TIMESTAMP WITH TIME ZONE"),
            ],
            "toros_customer_transactions": [
                ("target_register", "VARCHAR(50) DEFAULT 'TOROS_KASA'"),
            ],
            "work_orders": [
                ("toros_kasa_paid_amount", "NUMERIC(10, 2) NOT NULL DEFAULT 0.00"),
                ("onpar_kasa_paid_amount", "NUMERIC(10, 2) NOT NULL DEFAULT 0.00"),
                ("last_payment_method", "VARCHAR(50)"),
                ("last_payment_register", "VARCHAR(50)"),
                ("next_service_km", "INTEGER"),
                ("is_deleted", "BOOLEAN NOT NULL DEFAULT FALSE"),
                ("deleted_at", "TIMESTAMP WITH TIME ZONE"),
                ("deleted_by_user_id", "INTEGER"),
            ],
        }
        with db_engine.begin() as conn:
            for tbl, cols in migrations.items():
                if tbl not in existing_tables:
                    continue
                existing_cols = {c["name"] for c in insp.get_columns(tbl)}
                for col_name, col_ddl in cols:
                    if col_name not in existing_cols:
                        ddl = col_ddl
                        if db_engine.dialect.name == "sqlite":
                            ddl = ddl.replace("TIMESTAMP WITH TIME ZONE", "DATETIME")
                        if db_engine.dialect.name == "postgresql":
                            conn.execute(
                                text(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS {col_name} {ddl}")
                            )
                        else:
                            conn.execute(
                                text(f"ALTER TABLE {tbl} ADD COLUMN {col_name} {ddl}")
                            )
            if (
                db_engine.dialect.name == "postgresql"
                and "sale_records" in existing_tables
            ):
                conn.execute(
                    text(
                        "ALTER TABLE sale_records ALTER COLUMN payment_method TYPE VARCHAR(50)"
                    )
                )
        # Faz 1.5 + Faz 2 + Faz 4 tabloları (varsa dokunulmaz)
        models.Base.metadata.create_all(
            bind=db_engine,
            tables=[
                models.AgentFeedbackLog.__table__,
                models.DomainReliability.__table__,
                models.PurchaseInvoice.__table__,
                models.PurchaseInvoiceItem.__table__,
                models.SupplierProductAlias.__table__,
                models.SalePriceUpdateQueue.__table__,
                models.VerifiedBarcodeCache.__table__,
            ],
            checkfirst=True,
        )
    except Exception as schema_exc:
        logger.warning(f"Otomatik şema sütun kontrolü uyarısı: {schema_exc}")


models.Base.metadata.create_all(bind=engine)
ensure_database_schema_columns(engine)


@asynccontextmanager
async def lifespan(application: FastAPI):
    try:
        agent_scheduler.start()
        logger.info(
            "Otonom Fiyat ve Fırsat Ajanı zamanlayıcısı (APScheduler) başarıyla başlatıldı."
        )
    except Exception as exc:
        logger.error(f"Zamanlayıcı başlatılamadı: {exc}")
    yield
    try:
        agent_scheduler.shutdown()
        logger.info(
            "Otonom Fiyat ve Fırsat Ajanı zamanlayıcısı güvenle durduruldu."
        )
    except Exception as exc:
        logger.error(f"Zamanlayıcı durdurulurken hata: {exc}")


app = FastAPI(
    title="On-Par Otomotiv ERP API",
    version=settings.APP_LATEST_VERSION,
    description="Enterprise Seviye Otomotiv Yedek Parça, Tamirhane ve Stok Yönetim Sistemi",
    lifespan=lifespan,
    docs_url=None if settings.IS_PRODUCTION else "/docs",
    redoc_url=None if settings.IS_PRODUCTION else "/redoc",
    openapi_url=None if settings.IS_PRODUCTION else "/openapi.json",
)

# --- CORS & GÜVENLİK BAŞLIKLARI ---
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "X-Requested-With"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    return response


# --- GLOBAL HATA YÖNETİCİLERİ ---
@app.exception_handler(StarletteHTTPException)
async def custom_http_exception_handler(
    request: Request, exc: StarletteHTTPException
):
    if exc.status_code == 404:
        detail_msg = (
            exc.detail
            if exc.detail and exc.detail != "Not Found"
            else "Sayfa Bulunamadı veya Henüz Yapım Aşamasında"
        )
        return JSONResponse(
            status_code=404,
            content={
                "status": "not_found",
                "status_code": 404,
                "detail": detail_msg,
                "path": request.url.path,
            },
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
    )


@app.exception_handler(Exception)
async def global_unhandled_exception_handler(request: Request, exc: Exception):
    """Üretim güvenliği: Beklenmeyen hatalarda stack trace veya SQL detayı sızdırmaz."""
    logger.exception(
        f"Beklenmeyen sunucu hatası [{request.method} {request.url.path}]: {exc}"
    )
    return JSONResponse(
        status_code=500,
        content={
            "detail": "Sunucuda beklenmeyen bir hata oluştu. Lütfen sistem yöneticisine bildirin."
        },
    )


# --- MODÜLER ROUTER BAĞLANTILARI ---
app.include_router(system_router)
app.include_router(admin_agents_router)
app.include_router(auth_router)
app.include_router(parts_router)
app.include_router(sales_router)
app.include_router(customers_router)
app.include_router(suppliers_router)
app.include_router(cash_router)
app.include_router(pricing_router)
app.include_router(purchase_invoices_router)
app.include_router(sale_price_queue_router)
app.include_router(toros_router)
app.include_router(ai_router)
app.include_router(executive_router)
app.include_router(archive_router)

__all__ = [
    "app",
    "FAILED_LOGIN_ATTEMPTS",
    "get_client_ip",
    "get_current_user",
    "get_password_hash",
    "log_audit_trail",
    "require_admin",
    "verify_password",
]
