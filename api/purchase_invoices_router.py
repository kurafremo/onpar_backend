"""
On-Par Enterprise ERP - Alış Faturası İçe Aktarma & Stok Onay Router (Faz 2)

Tüm uçlar Patron/Yönetici yetkilidir: fatura maliyet bilgisi içerir. Yüklenen dosya static/ dışında,
private_uploads/invoices altında saklanır ve yalnız GET .../{id}/file ile (token'lı) indirilir.
"""

import hashlib
import logging
import os
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import models
from api.deps import require_admin
from database import get_db
from schemas.purchase_invoices import InvoiceApprove, InvoiceReject, InvoiceRevert, InvoiceUpdate
from services import invoice_import as importer
from services.agent_learning import recent_invoice_corrections
from services.invoice_import import InvoiceError
from services.invoice_parser import InvoiceParseError, parse_invoice
from services.llm_extractor import GeminiServiceError
from services.rate_limiter import ai_limiter
from services.upload_security import (
    INVOICE_EXTENSIONS, MAX_INVOICE_BYTES, file_extension, stored_filename, validate_upload,
)

logger = logging.getLogger("on_par_api")
purchase_invoices_router = APIRouter(tags=["OnPar Alış Faturası İçe Aktarma"])

_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INVOICE_STORAGE_DIR = os.path.join(_BACKEND_DIR, "private_uploads", "invoices")
_MEDIA_TYPES = {".xml": "application/xml", ".pdf": "application/pdf", ".png": "image/png"}


def _route(method: str, path: str) -> Callable:
    """Proje deseni: her uç /api'li, /api'siz ve sondaki '/' ile yayınlanır."""
    def decorate(func: Callable) -> Callable:
        for prefix in ("/api", ""):
            for slash in ("", "/"):
                purchase_invoices_router.add_api_route(f"{prefix}/purchase-invoices{path}{slash}", func, methods=[method])
        return func
    return decorate


def _commit(db: Session, action: Callable[[], Any]) -> Any:
    """İşlemi tek transaction olarak yürütür; iş kuralı reddinde her şey geri alınır."""
    try:
        result = action()
        db.commit()
        return result
    except InvoiceError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    except IntegrityError as exc:
        db.rollback()
        logger.warning("Fatura işlemi benzersizlik ihlali: %s", type(exc.orig).__name__)
        raise HTTPException(
            status_code=409,
            detail={"message": "Çakışma: bu fatura veya barkod aynı anda kaydedilmiş. Listeyi yenileyip tekrar deneyin."},
        )
    except Exception:
        db.rollback()
        raise


def _get(db: Session, invoice_id: int) -> models.PurchaseInvoice:
    inv = db.query(models.PurchaseInvoice).filter(models.PurchaseInvoice.id == invoice_id).first()
    if inv is None:
        raise HTTPException(status_code=404, detail="Fatura bulunamadı.")
    return inv


@_route("POST", "/upload")
def upload_invoice(
    file: UploadFile = File(...),
    supplier_id: Optional[int] = Form(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """XML / PDF / JPG / PNG faturayı okur ve TASLAK oluşturur. Stok, maliyet ve cari değişmez."""
    content = file.file.read(MAX_INVOICE_BYTES + 1)
    name = os.path.basename((file.filename or "").replace("\\", "/"))
    validate_upload(name, content, INVOICE_EXTENSIONS, MAX_INVOICE_BYTES)
    ext = file_extension(name)
    user_id = current_user.id
    if ext != ".xml":
        ai_limiter.hit(f"user:{user_id}")
    if supplier_id is not None and not db.query(models.Supplier.id).filter(
        models.Supplier.id == supplier_id, models.Supplier.is_deleted == False  # noqa: E712
    ).first():
        raise HTTPException(status_code=404, detail="Tedarikçi bulunamadı.")
    sha256 = hashlib.sha256(content).hexdigest()
    try:
        # Aynı dosya tekrar yüklendiyse yapay zekaya hiç gitme.
        importer.raise_if_duplicate(db, ettn=None, invoice_no=None, invoice_date=None, supplier_id=None, sha256=sha256)
    except InvoiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    corrections = recent_invoice_corrections(db, supplier_id) if ext != ".xml" else []
    db.rollback()  # yapay zeka yanıtı beklenirken veritabanı bağlantısı tutulmaz
    try:
        parsed = parse_invoice(ext, content, corrections)
    except InvoiceParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except GeminiServiceError as exc:
        raise HTTPException(status_code=503, detail=exc.user_message)

    os.makedirs(INVOICE_STORAGE_DIR, mode=0o700, exist_ok=True)
    stored = stored_filename(name)
    path = os.path.join(INVOICE_STORAGE_DIR, stored)
    with open(path, "xb") as fh:
        fh.write(content)
    try:
        inv = _commit(db, lambda: importer.create_draft(
            db, parsed, supplier_id=supplier_id, user_id=user_id, file_name=name, file_path=stored, sha256=sha256,
        ))
    except Exception:
        os.remove(path)
        raise
    return importer.invoice_detail(db, inv)


@_route("GET", "")
def list_invoices(
    status: Optional[str] = None,
    supplier_id: Optional[int] = None,
    limit: int = 100,
    offset: int = 0,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    query = db.query(models.PurchaseInvoice)
    if status:
        query = query.filter(models.PurchaseInvoice.status == status.upper())
    if supplier_id is not None:
        query = query.filter(models.PurchaseInvoice.supplier_id == supplier_id)
    rows = query.order_by(models.PurchaseInvoice.id.desc()).offset(max(0, offset)).limit(max(1, min(limit, 500))).all()
    return [importer.invoice_summary(r) for r in rows]


@_route("GET", "/{invoice_id}")
def get_invoice(invoice_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)):
    return importer.invoice_detail(db, _get(db, invoice_id))


@_route("GET", "/{invoice_id}/file")
def download_invoice_file(
    invoice_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)
):
    inv = _get(db, invoice_id)
    path = os.path.join(INVOICE_STORAGE_DIR, os.path.basename(inv.file_path or ""))
    if not inv.file_path or not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Fatura dosyası bulunamadı.")
    return FileResponse(
        path, media_type=_MEDIA_TYPES.get(file_extension(path), "image/jpeg"), filename=inv.file_name or inv.file_path,
        content_disposition_type="attachment", headers={"Cache-Control": "private, no-store"},
    )


@_route("PUT", "/{invoice_id}")
def update_invoice(
    invoice_id: int, body: InvoiceUpdate, db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    inv = _commit(db, lambda: importer.update_draft(db, invoice_id, body))
    return importer.invoice_detail(db, inv)


@_route("POST", "/{invoice_id}/approve")
def approve_invoice(
    invoice_id: int, body: InvoiceApprove, db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Onayla ve Stoğa İşle. Satış fiyatı değişmez."""
    user_id = current_user.id
    result = _commit(db, lambda: importer.approve(db, invoice_id, body, user_id))
    return {"status": "success", **result, "invoice": importer.invoice_detail(db, _get(db, invoice_id))}


@_route("POST", "/{invoice_id}/reject")
def reject_invoice(
    invoice_id: int, body: InvoiceReject, db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    user_id = current_user.id
    _commit(db, lambda: importer.reject(db, invoice_id, body.note, user_id))
    return {"status": "success", "message": "Fatura taslağı reddedildi; stok ve alış değişmedi."}


@_route("POST", "/{invoice_id}/revert")
def revert_invoice(
    invoice_id: int, body: InvoiceRevert, db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Faturayı Geri Al: ters stok, maliyet düzeltmesi, cari iade, bekleyen kuyruk iptali."""
    user_id = current_user.id
    result = _commit(db, lambda: importer.revert(db, invoice_id, body.note, body.force, user_id))
    return {"status": "success", **result}
