"""
On-Par Enterprise ERP - Ajan Kontrol Merkezi uçları (yalnız Patron/Yönetici).

Mevcut tabloları okur/düzenler; yeni tablo yoktur. Özet ölçümler: api/system_router.py (/api/admin/agents/metrics).
0 TL temizliği: api/pricing_router.py (/api/pricing/pending-approvals/zero-price-cleanup).
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import String, cast, func, or_
from sqlalchemy.orm import Session

import models
from api.deps import log_audit_trail, require_admin
from database import get_db
from services.agent_learning import agent_diagnostics, normalize_domain, not_found_report, reset_domain_score
from services.market_price_agent import llm_circuit_open
from services.scheduler import agent_scheduler
from services.web_evidence import site_breaker

admin_agents_router = APIRouter(tags=["Ajan Kontrol Merkezi"])

BASE = "/admin/agents"


def _route(method: str, path: str):
    """Ucu projedeki dört yol deseniyle (/api'li, /api'siz, sonda / ile) yayınlar."""
    def wrap(fn):
        for prefix in ("/api", ""):
            for tail in ("", "/"):
                admin_agents_router.add_api_route(f"{prefix}{BASE}{path}{tail}", fn, methods=[method])
        return fn
    return wrap


def _utc(value: Optional[datetime]) -> Optional[datetime]:
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def _page(query, order, limit: int, offset: int):
    return query.order_by(None).count(), query.order_by(*order).offset(offset).limit(limit).all()


def _like(text: str) -> str:
    escaped = text.strip().replace("İ", "i").lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _matches(term: str, *columns):
    return or_(*(func.lower(c).like(_like(term), escape="\\") for c in columns))


# ---------------------------------------------------------------------------
# Geri bildirim günlüğü
# ---------------------------------------------------------------------------
@_route("GET", "/feedback-logs")
def list_feedback_logs(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    agent_name: Optional[str] = Query(None, max_length=40),
    decision: Optional[str] = Query(None, max_length=20),
    error_type: Optional[str] = Query(None, max_length=40),
    supplier_id: Optional[int] = None,
    source_domain: Optional[str] = Query(None, max_length=200),
    days: Optional[int] = Query(None, ge=1, le=365),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Kullanıcı kararları: ham ajan önerisi (`raw_ai_output`) ve son onaylı değer (`user_final_output`)."""
    log = models.AgentFeedbackLog
    query = (
        db.query(log, models.Supplier.name, models.User.username)
        .outerjoin(models.Supplier, models.Supplier.id == log.supplier_id)
        .outerjoin(models.User, models.User.id == log.created_by_user_id)
    )
    if agent_name:
        query = query.filter(log.agent_name == agent_name.strip().upper())
    if decision:
        query = query.filter(log.decision == decision.strip().upper())
    if error_type:
        query = query.filter(log.error_type == error_type.strip().upper())
    if supplier_id is not None:
        query = query.filter(log.supplier_id == supplier_id)
    if source_domain:
        query = query.filter(log.source_domain == source_domain.strip().lower().removeprefix("www."))
    if days is not None:
        query = query.filter(log.created_at >= datetime.now(timezone.utc) - timedelta(days=days))
    total, rows = _page(query, (log.created_at.desc(), log.id.desc()), limit, offset)

    # Fiyat ve satış fiyatı kayıtlarında input_ref stok kartı numarasıdır.
    part_ids = {
        int(r.input_ref) for r, _, _ in rows
        if r.agent_name in ("PRICING", "SALE_PRICE_SUGGESTION") and (r.input_ref or "").isdigit()
    }
    names: Dict[str, str] = {}
    if part_ids:
        part = models.SparePart
        names = {str(i): n for i, n in db.query(part.id, part.name).filter(part.id.in_(part_ids))}
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [
            {
                "id": r.id,
                "agent_name": r.agent_name,
                "input_ref": r.input_ref,
                "part_name": names.get(r.input_ref) if r.agent_name in ("PRICING", "SALE_PRICE_SUGGESTION") else None,
                "supplier_id": r.supplier_id,
                "supplier_name": supplier,
                "category": r.category,
                "source_domain": r.source_domain,
                "raw_ai_output": r.raw_ai_output,
                "user_final_output": r.user_final_output,
                "selected_rank": r.selected_rank,
                "was_corrected": r.was_corrected,
                "decision": r.decision,
                "error_type": r.error_type,
                "username": username,
                "created_at": _utc(r.created_at),
            }
            for r, supplier, username in rows
        ],
    }


# ---------------------------------------------------------------------------
# Site güvenilirliği
# ---------------------------------------------------------------------------
def _domain_row(row: models.DomainReliability) -> Dict[str, Any]:
    until = _utc(row.cooldown_until)
    return {
        "domain": row.domain,
        "reliability_score": float(row.reliability_score),
        "total_attempts": row.total_attempts,
        "valid_price_count": row.valid_price_count,
        "zero_or_empty_count": row.zero_or_empty_count,
        "bot_block_count": row.bot_block_count,
        "approved_count": row.approved_count,
        "rejected_count": row.rejected_count,
        "cooldown_until": until,
        "in_cooldown": bool(until and until > datetime.now(timezone.utc)),
        "last_checked_at": _utc(row.last_checked_at),
    }


def _domain_key(domain: str) -> str:
    key = normalize_domain(domain)
    if key is None:
        raise HTTPException(status_code=404, detail="Site kaydı bulunamadı.")
    return key


@_route("GET", "/domains")
def list_domains(db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)):
    table = models.DomainReliability
    rows = db.query(table).order_by(table.reliability_score.desc(), table.domain).all()
    return {"total": len(rows), "items": [_domain_row(r) for r in rows]}


@_route("POST", "/domains/{domain}/reset-cooldown")
def reset_domain_cooldown(
    domain: str, db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)
):
    """24 saatlik beklemeyi kaldırır. robots.txt ve site başı bekleme kuralları aynen geçerlidir."""
    key = _domain_key(domain)
    table = models.DomainReliability
    row = db.query(table).filter(table.domain == key).with_for_update().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Site kaydı bulunamadı.")
    row.cooldown_until = None
    db.commit()
    for host in (key, f"www.{key}"):  # bellekteki devre kesici de açık kalmasın
        site_breaker.success(host)
    log_audit_trail(db, "AGENT_DOMAIN_COOLDOWN_RESET", "domain_reliability", current_user.id, row.id, {"domain": key})
    return {"status": "success", "message": f"{key} için bekleme kaldırıldı.", "domain": _domain_row(row)}


@_route("POST", "/domains/{domain}/reset-score")
def reset_domain_score_endpoint(
    domain: str, db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)
):
    """Skoru 50'ye döndürür; geçmiş sayaçlar korunur, sonraki puan yalnız yeni sonuçlardan hesaplanır."""
    row = reset_domain_score(db, _domain_key(domain), current_user.id)
    if row is None:
        db.rollback()
        raise HTTPException(status_code=404, detail="Site kaydı bulunamadı.")
    db.commit()
    log_audit_trail(db, "AGENT_DOMAIN_SCORE_RESET", "domain_reliability", current_user.id, row.id, {"domain": row.domain})
    return {"status": "success", "message": f"{row.domain} puanı 50'ye döndürüldü.", "domain": _domain_row(row)}


# ---------------------------------------------------------------------------
# Öğrenme hafızası
# ---------------------------------------------------------------------------
@_route("GET", "/memory/barcodes")
def list_barcode_memory(
    q: Optional[str] = Query(None, max_length=100),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    table = models.VerifiedBarcodeCache
    query = db.query(table)
    if q and q.strip():
        query = query.filter(_matches(
            q, table.barcode, table.part_name, table.brand, table.manufacturer_code, cast(table.oem_codes, String)
        ))
    total, rows = _page(query, (table.verified_at.desc(), table.id.desc()), limit, offset)
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [
            {
                "id": r.id,
                "barcode": r.barcode,
                "part_name": r.part_name,
                "brand": r.brand,
                "manufacturer_code": r.manufacturer_code,
                "oem_codes": r.oem_codes or [],
                "category": r.category,
                "source_label": r.source_label,
                "hit_count": r.hit_count,
                "verified_at": _utc(r.verified_at),
            }
            for r in rows
        ],
    }


def _delete_memory(db: Session, table, row_id: int, user: models.User, describe) -> Dict[str, Any]:
    row = db.query(table).filter(table.id == row_id).with_for_update().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Hafıza kaydı bulunamadı.")
    details = describe(row)
    db.delete(row)
    db.commit()
    log_audit_trail(db, "AGENT_MEMORY_DELETED", table.__tablename__, user.id, row_id, details)
    return {"status": "success", "message": "Kayıt hafızadan silindi.", "id": row_id}


@_route("DELETE", "/memory/barcodes/{row_id}")
def delete_barcode_memory(
    row_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)
):
    """Yalnız öğrenilmiş eşleşmeyi siler; stok kartına dokunmaz."""
    return _delete_memory(
        db, models.VerifiedBarcodeCache, row_id, current_user,
        lambda r: {"barcode": r.barcode, "part_name": r.part_name},
    )


@_route("GET", "/memory/supplier-aliases")
def list_supplier_aliases(
    q: Optional[str] = Query(None, max_length=100),
    supplier_id: Optional[int] = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    table, part, supplier = models.SupplierProductAlias, models.SparePart, models.Supplier
    query = (
        db.query(table, supplier.name, part.name, part.oem_code)
        .outerjoin(supplier, supplier.id == table.supplier_id)
        .outerjoin(part, part.id == table.spare_part_id)
    )
    if supplier_id is not None:
        query = query.filter(table.supplier_id == supplier_id)
    if q and q.strip():
        query = query.filter(_matches(q, table.supplier_code, table.raw_name, supplier.name, part.name, part.oem_code))
    total, rows = _page(query, (table.updated_at.desc(), table.id.desc()), limit, offset)
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [
            {
                "id": a.id,
                "supplier_id": a.supplier_id,
                "supplier_name": supplier_name,
                "supplier_code": a.supplier_code,
                "raw_name": a.raw_name,
                "spare_part_id": a.spare_part_id,
                "part_name": part_name,
                "oem_code": oem_code,
                "unit": a.unit,
                "pack_multiplier": a.pack_multiplier,
                "confirm_count": a.confirm_count,
                "updated_at": _utc(a.updated_at),
            }
            for a, supplier_name, part_name, oem_code in rows
        ],
    }


@_route("DELETE", "/memory/supplier-aliases/{row_id}")
def delete_supplier_alias(
    row_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)
):
    """Yalnız öğrenilmiş eşleşmeyi siler; fatura, stok ve cari kayıtlarına dokunmaz."""
    return _delete_memory(
        db, models.SupplierProductAlias, row_id, current_user,
        lambda r: {"supplier_id": r.supplier_id, "alias_key": r.alias_key, "spare_part_id": r.spare_part_id},
    )


# ---------------------------------------------------------------------------
# Teşhis
# ---------------------------------------------------------------------------
@_route("GET", "/diagnostics")
def get_diagnostics(
    days: int = Query(7, ge=1, le=90),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Tarama sorunlarının dağılımı, günlük zamanlama, elenen ilan örnekleri ve OEM veri kirliliği (salt okunur)."""
    return {
        **agent_diagnostics(db, days),
        "llm_circuit_open": llm_circuit_open(),
        "schedule": agent_scheduler.schedule_info(),
    }


@_route("GET", "/diagnostics/export")
def export_diagnostics(
    days: int = Query(7, ge=1, le=90),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Teşhis özeti + Bulunamadı ürün ayrıntıları + site puanları tek JSON'da (salt okunur, gizli değer içermez)."""
    return {
        "report": "ONPAR_FIYAT_AJANI_TESHIS",
        **agent_diagnostics(db, days),
        "llm_circuit_open": llm_circuit_open(),
        "not_found": not_found_report(db, days),
        "domain_reliability": list_domains(db, current_user),
    }
