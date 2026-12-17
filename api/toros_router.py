"""
On-Par Enterprise ERP - Toros (Tamirhane / Bağımsız Servis CRM) Router
Faz 5.5: TorosCustomer (toros_customers), TorosVehicle (toros_vehicles),
Akıllı Plaka Lookup (/vehicles/lookup/{plate}), Plaka Servis Geçmişi (/vehicles/{plate}/history),
Profesyonel Araç Kabul, Atomik Stok İç Talep, Toros Tahsilat & Çift Kasa Virman.
"""

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status, Query
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from sqlalchemy import func, or_
from typing import List, Optional
from datetime import datetime, timezone
from decimal import Decimal
import json

import models
from models import to_decimal
from database import get_db
from api.deps import (
    TR_TIMEZONE,
    get_current_user,
    get_or_create_kasa,
    record_cash_transaction,
    require_admin,
    is_manager_or_owner,
    enforce_collection_discount,
    enforce_discount_policy,
    display_vehicle_plate,
    normalize_vehicle_plate,
    sanitize_like_term,
    sync_toros_virman_sales_for_work_order,
)
from schemas.toros import (
    WorkOrderItemType,
    TorosCustomerCreate,
    TorosCustomerUpdate,
    TorosCustomerResponse,
    TorosCustomerTransactionCreate,
    BalanceAdjustRequest,
    WorkOrderItemUpdate,
    WorkOrderPricingUpdate,
    TorosCustomerTransactionResponse,
    TorosCustomerDetailResponse,
    TorosMechanicResponse,
    TorosVehicleCreate,
    TorosVehicleUpdate,
    VehicleWorkOrderBrief,
    TorosVehicleResponse,
    VehicleLookupResponse,
    VehicleHistoryResponse,
    WorkOrderItemCreate,
    WorkOrderItemResponse,
    WorkOrderCreate,
    WorkOrderStatusUpdate,
    WorkOrderUpdate,
    WorkOrderPaymentCreate,
    WorkOrderPaymentResponse,
    WorkOrderResponse,
    WorkOrderDetailResponse,
    TorosDashboardSummary,
    CrossCompanyPaymentCreate,
    CrossCompanyPaymentResponse,
    TorosKasaResponse,
    IntercompanyTransactionResponse,
    ActiveByPlateResponse,
    WorkOrderPartTransferRequest,
    WorkOrderPartTransferResponse,
)
from services.pdf_generator import generate_toros_work_order_pdf
from services.notification_service import send_b2b_push_notification
from services.pricing_engine import process_cross_company_payment
from services.erp_finance import compute_discount, compute_line_total, split_payment

toros_router = APIRouter(tags=["Toros Tamirhane / Servis CRM & ERP"])


def get_utc_now():
    return datetime.now(timezone.utc)


def format_plate(plate: str) -> str:
    """Plakayı boşluksuz ve büyük harfe normalize eder (örn: '34 abc 123' -> '34ABC123')."""
    return "".join(plate.strip().upper().split())


def generate_order_number(db: Session) -> str:
    """Benzersiz ve artan formatta iş emri numarası üretir (Örn: TOROS-2026-0001)."""
    current_year = datetime.now().year
    prefix = f"TOROS-{current_year}-"
    last_order = (
        db.query(models.WorkOrder)
        .execution_options(include_deleted=True)
        .filter(models.WorkOrder.order_number.like(f"{prefix}%"))
        .order_by(models.WorkOrder.id.desc())
        .first()
    )
    if last_order and last_order.order_number:
        try:
            seq_part = int(last_order.order_number.split("-")[-1])
            new_seq = seq_part + 1
        except Exception:
            new_seq = 1
    else:
        new_seq = 1
    return f"{prefix}{new_seq:04d}"


def recalculate_work_order_totals(work_order: models.WorkOrder):
    """İş emrinin parça, işçilik ve genel toplamlarını Decimal hassasiyetle yeniden hesaplar."""
    parts_total = sum((to_decimal(i.total_price) for i in work_order.items if i.item_type == "PART"), Decimal("0.00"))
    labor_total = sum((to_decimal(i.total_price) for i in work_order.items if i.item_type == "LABOR"), Decimal("0.00"))
    discount = to_decimal(work_order.discount_amount)

    work_order.total_parts_amount = to_decimal(parts_total)
    work_order.total_labor_amount = to_decimal(labor_total)
    subtotal = (parts_total + labor_total) - discount
    final_total = to_decimal(max(Decimal("0.00"), subtotal))
    work_order.grand_total = final_total
    work_order.total_cost = final_total

    paid = to_decimal(work_order.paid_amount)
    if work_order.payment_status != "ON_ACCOUNT":
        if final_total > Decimal("0.00") and paid >= final_total:
            work_order.payment_status = "PAID"
        elif paid > Decimal("0.00"):
            work_order.payment_status = "PARTIAL"
        else:
            work_order.payment_status = "UNPAID"

    work_order.updated_at = get_utc_now()


def _get_or_create_toros_kasa(db: Session, for_update: bool = False, create_if_missing: bool = True) -> Optional[models.Toros_Kasa]:
    return get_or_create_kasa(
        db,
        kasa_name="TOROS_KASA",
        for_update=for_update,
        create_if_missing=create_if_missing,
    )


def _normalize_target_register(raw_register: Optional[str]) -> str:
    """Hedef kasa adını ('TOROS_KASA' veya 'ONPAR_KASA') doğrular ve normalize eder."""
    norm = (raw_register or "TOROS_KASA").strip().upper()
    if norm in ("TOROS_KASA", "TOROS"):
        return "TOROS_KASA"
    if norm in ("ONPAR_KASA", "ONPAR", "ON_PAR_KASA"):
        return "ONPAR_KASA"
    raise HTTPException(
        status_code=400,
        detail="Geçersiz hedef kasa seçimi. 'TOROS_KASA' veya 'ONPAR_KASA' olmalıdır.",
    )


def _resolve_wo_onpar_customer_id(wo: models.WorkOrder) -> Optional[int]:
    if wo.customer_id:
        return wo.customer_id
    if getattr(wo, "toros_customer", None) and wo.toros_customer.linked_onpar_customer_id:
        return wo.toros_customer.linked_onpar_customer_id
    return None


def _adjust_pending_virman_list(
    db: Session,
    pending_list: List[models.Intercompany_Transaction],
    target_pending: Decimal,
    source_company: str,
    target_company: str,
    transaction_type: str,
    wo: models.WorkOrder,
    payment_method: str,
    user_id: int,
    now: datetime,
    description: str,
    audit_action: str,
) -> Optional[models.Intercompany_Transaction]:
    cur_pending = sum((to_decimal(tx.amount) for tx in pending_list), Decimal("0.00"))
    diff = to_decimal(target_pending - cur_pending)
    if diff > Decimal("0.00"):
        ic_tx = models.Intercompany_Transaction(
            source_company=source_company,
            target_company=target_company,
            transaction_type=transaction_type,
            customer_id=_resolve_wo_onpar_customer_id(wo),
            work_order_id=wo.id,
            amount=diff,
            payment_method=payment_method or "Nakit",
            status="PENDING_SETTLEMENT",
            description=description,
            created_by_user_id=user_id,
            created_at=now,
            updated_at=now,
        )
        db.add(ic_tx)
        db.flush()
        db.add(
            models.AuditLog(
                user_id=user_id,
                action=audit_action,
                entity_name="intercompany_transactions",
                entity_id=ic_tx.id,
                details=(
                    f"İş Emri #{wo.order_number} için otomatik {source_company} -> {target_company} "
                    f"virmanı oluşturuldu: {diff} TL"
                ),
                created_at=now,
            )
        )
        return ic_tx

    if diff < Decimal("0.00"):
        to_reduce = to_decimal(-diff)
        for ptx in sorted(pending_list, key=lambda x: x.id or 0, reverse=True):
            if to_reduce <= Decimal("0.00"):
                break
            amt = to_decimal(ptx.amount)
            if amt <= to_reduce:
                ptx.status = "CANCELLED"
                ptx.updated_at = now
                to_reduce = to_decimal(to_reduce - amt)
            else:
                ptx.amount = to_decimal(amt - to_reduce)
                ptx.updated_at = now
                to_reduce = Decimal("0.00")

    active_remaining = [x for x in pending_list if x.status == "PENDING_SETTLEMENT"]
    return active_remaining[-1] if active_remaining else None


def _reconcile_work_order_intercompany_and_sales(
    db: Session,
    wo: models.WorkOrder,
    payment_method: str,
    user_id: int,
    now: datetime,
) -> Optional[models.Intercompany_Transaction]:
    """
    Çift Kasa & Çift Yönlü Virman + OnPar Satış Defteri Uzlaştırıcısı (Faz 8):
    - TOROS_KASA tahsilatlarında: OnPar parça payı kadar TOROS -> ONPAR bekleyen virman oluşturur.
    - ONPAR_KASA tahsilatlarında: OnPar parça payı zaten OnPar'a girdiği için stok düşmeden
      OnPar Satış Defterine (TOROS_VIRMAN) anında işler; kalan işçilik/Toros payı kadar ise
      ONPAR -> TOROS yönünde (ters yönlü) bekleyen virman oluşturur.
    """
    parts_gross = sum(
        (
            to_decimal(item.total_price)
            for item in (wo.items or [])
            if item.item_type == "PART" and item.stock_deducted
        ),
        Decimal("0.00"),
    )
    grand = to_decimal(wo.grand_total or wo.total_cost)
    parts_entitlement = min(parts_gross, grand) if grand > Decimal("0.00") else parts_gross

    c_onpar = to_decimal(getattr(wo, "onpar_kasa_paid_amount", None) or Decimal("0.00"))
    raw_toros = to_decimal(getattr(wo, "toros_kasa_paid_amount", None) or Decimal("0.00"))
    c_toros = max(raw_toros, max(Decimal("0.00"), to_decimal(to_decimal(wo.paid_amount) - c_onpar)))

    wo_ic_txs = (
        db.query(models.Intercompany_Transaction)
        .filter(
            models.Intercompany_Transaction.work_order_id == wo.id,
            models.Intercompany_Transaction.transaction_type.in_(
                ["INTERNAL_PARTS_USAGE_VIRMAN", "REVERSE_TOROS_COLLECTION_VIRMAN"]
            ),
            models.Intercompany_Transaction.status != "CANCELLED",
        )
        .with_for_update()
        .all()
    )

    v_t2o_settled = sum(
        (
            to_decimal(tx.amount)
            for tx in wo_ic_txs
            if tx.source_company == "TOROS" and tx.target_company == "ONPAR" and tx.status == "SETTLED"
        ),
        Decimal("0.00"),
    )
    t2o_pending_list = [
        tx
        for tx in wo_ic_txs
        if tx.source_company == "TOROS" and tx.target_company == "ONPAR" and tx.status == "PENDING_SETTLEMENT"
    ]

    v_o2t_settled = sum(
        (
            to_decimal(tx.amount)
            for tx in wo_ic_txs
            if tx.source_company == "ONPAR" and tx.target_company == "TOROS" and tx.status == "SETTLED"
        ),
        Decimal("0.00"),
    )
    o2t_pending_list = [
        tx
        for tx in wo_ic_txs
        if tx.source_company == "ONPAR" and tx.target_company == "TOROS" and tx.status == "PENDING_SETTLEMENT"
    ]

    p_rem = max(Decimal("0.00"), to_decimal(parts_entitlement - v_t2o_settled))
    k_onpar = min(p_rem, c_onpar)

    target_o2t_total = max(Decimal("0.00"), to_decimal(c_onpar - k_onpar))
    target_o2t_pending = max(Decimal("0.00"), to_decimal(target_o2t_total - v_o2t_settled))

    unsettled_toros_cash = max(Decimal("0.00"), to_decimal(c_toros - v_t2o_settled))
    target_t2o_pending = min(max(Decimal("0.00"), to_decimal(p_rem - k_onpar)), unsettled_toros_cash)

    t2o_tx = _adjust_pending_virman_list(
        db=db,
        pending_list=t2o_pending_list,
        target_pending=target_t2o_pending,
        source_company="TOROS",
        target_company="ONPAR",
        transaction_type="INTERNAL_PARTS_USAGE_VIRMAN",
        wo=wo,
        payment_method=payment_method,
        user_id=user_id,
        now=now,
        description=(
            f"İş Emri #{wo.order_number} ({wo.vehicle_plate or '-'}) "
            f"OnPar Yedek Parça İç Kullanım Virmanı"
        ),
        audit_action="INTERNAL_PARTS_VIRMAN_CREATED",
    )

    o2t_tx = _adjust_pending_virman_list(
        db=db,
        pending_list=o2t_pending_list,
        target_pending=target_o2t_pending,
        source_company="ONPAR",
        target_company="TOROS",
        transaction_type="REVERSE_TOROS_COLLECTION_VIRMAN",
        wo=wo,
        payment_method=payment_method,
        user_id=user_id,
        now=now,
        description=(
            f"İş Emri #{wo.order_number} ({wo.vehicle_plate or '-'}) "
            f"OnPar Kasasına Tahsilat - Toros İşçilik/Servis Payı Ters Virmanı"
        ),
        audit_action="REVERSE_TOROS_VIRMAN_CREATED",
    )

    # OnPar parça bedeli doğrudan ONPAR_KASA'ya girmişse Satış Defteri'ne (TOROS_VIRMAN) anında işle!
    if (
        parts_entitlement > Decimal("0.00")
        and k_onpar > Decimal("0.00")
        and to_decimal(v_t2o_settled + k_onpar) >= parts_entitlement
    ):
        sync_toros_virman_sales_for_work_order(
            db=db,
            wo=wo,
            user_id=user_id,
            now=now,
            intercompany_tx_id=o2t_tx.id if o2t_tx else None,
        )

    return o2t_tx or t2o_tx


_sync_work_order_parts_virman = _reconcile_work_order_intercompany_and_sales


def _enrich_toros_customer(tc: models.TorosCustomer) -> TorosCustomerResponse:
    resp = TorosCustomerResponse.model_validate(tc)
    resp.balance = float(to_decimal(tc.balance))
    resp.vehicle_count = len(tc.vehicles) if tc.vehicles else 0
    resp.work_order_count = len(tc.work_orders) if tc.work_orders else 0
    resp.plates = [v.plate for v in (tc.vehicles or []) if v.plate]
    if tc.linked_onpar_customer and not tc.linked_onpar_customer.is_deleted:
        resp.linked_onpar_customer_name = tc.linked_onpar_customer.name
        resp.linked_onpar_balance = float(to_decimal(tc.linked_onpar_customer.onpar_balance))
    else:
        resp.linked_onpar_customer_name = None
        resp.linked_onpar_balance = 0.0
    return resp


def _build_wo_brief(o: models.WorkOrder) -> VehicleWorkOrderBrief:
    return VehicleWorkOrderBrief(
        id=o.id,
        order_number=o.order_number,
        status=o.status,
        priority=o.priority or "NORMAL",
        service_type=o.service_type,
        complaints=o.complaints or o.complaint,
        diagnosis=o.diagnosis,
        mileage_in=o.mileage_in,
        grand_total=float(to_decimal(o.grand_total or o.total_cost)),
        payment_status=o.payment_status or "UNPAID",
        created_at=o.created_at,
        closed_at=o.closed_at,
        next_service_km=getattr(o, "next_service_km", None),
    )


def _enrich_vehicle(v: models.TorosVehicle, include_recent_orders: bool = False) -> TorosVehicleResponse:
    orders = list(v.work_orders or [])
    resp = TorosVehicleResponse(
        id=v.id,
        plate=v.plate,
        plate_number=v.plate,
        toros_customer_id=v.toros_customer_id,
        brand=v.brand,
        model=v.model,
        year=v.year,
        model_year=v.year,
        vin=v.vin,
        vin_number=v.vin,
        engine_code=v.engine_code,
        fuel_type=v.fuel_type,
        color=v.color,
        last_km=v.last_km or 0,
        mileage=v.last_km or 0,
        notes=v.notes,
        is_deleted=bool(getattr(v, "is_deleted", False)),
        created_at=v.created_at,
        updated_at=v.updated_at,
        toros_customer_name=(
            v.toros_customer.full_name
            if v.toros_customer and not v.toros_customer.is_deleted
            else None
        ),
        toros_customer_phone=(
            v.toros_customer.phone
            if v.toros_customer and not v.toros_customer.is_deleted
            else None
        ),
        toros_customer_type=(
            v.toros_customer.customer_type
            if v.toros_customer and not v.toros_customer.is_deleted
            else None
        ),
        work_order_count=len(orders),
        last_service_date=orders[0].created_at if orders else None,
        recent_work_orders=[_build_wo_brief(o) for o in orders[:5]] if include_recent_orders else [],
    )
    return resp


def _enrich_work_order(wo: models.WorkOrder, include_items: bool = False):
    model_cls = WorkOrderDetailResponse if include_items else WorkOrderResponse
    resp = model_cls.model_validate(wo)

    plate = wo.vehicle_plate or (wo.vehicle.plate if wo.vehicle else None)
    resp.plate_number = plate
    resp.vehicle_plate = plate
    resp.toros_customer_id = wo.toros_customer_id
    resp.service_customer_id = wo.toros_customer_id
    resp.delivered_by_name = wo.delivered_by_name
    resp.delivered_by = wo.delivered_by_name
    resp.estimated_delivery_at = wo.estimated_delivery_at
    resp.estimated_delivery_date = wo.estimated_delivery_at
    resp.priority = wo.priority or "NORMAL"

    if wo.vehicle:
        year_part = f" ({wo.vehicle.year})" if wo.vehicle.year else ""
        resp.vehicle_info = f"{wo.vehicle.brand} {wo.vehicle.model}{year_part}".strip()
    else:
        resp.vehicle_info = None

    # Müşteri çözümlemesi: 1) TorosCustomer -> 2) Legacy OnPar Customer -> 3) Misafir
    if wo.toros_customer:
        tc = wo.toros_customer
        resp.customer_name = tc.full_name
        resp.customer_phone = tc.phone
        resp.customer_toros_balance = float(to_decimal(tc.balance))
        resp.is_guest_customer = False
        if tc.linked_onpar_customer and not tc.linked_onpar_customer.is_deleted:
            resp.linked_onpar_customer_id = tc.linked_onpar_customer.id
            resp.customer_onpar_balance = float(to_decimal(tc.linked_onpar_customer.onpar_balance))
        elif wo.customer:
            resp.linked_onpar_customer_id = wo.customer.id
            resp.customer_onpar_balance = float(to_decimal(wo.customer.onpar_balance))
        else:
            resp.linked_onpar_customer_id = None
            resp.customer_onpar_balance = 0.0
    elif wo.customer:
        resp.customer_name = wo.customer.name
        resp.customer_phone = wo.customer.phone
        resp.customer_toros_balance = float(to_decimal(wo.customer.toros_balance))
        resp.linked_onpar_customer_id = wo.customer.id
        resp.customer_onpar_balance = float(to_decimal(wo.customer.onpar_balance))
        resp.is_guest_customer = False
    else:
        resp.customer_name = (wo.guest_customer_name or "").strip() or "Misafir Müşteri"
        resp.customer_phone = wo.guest_customer_phone
        resp.customer_toros_balance = 0.0
        resp.customer_onpar_balance = 0.0
        resp.linked_onpar_customer_id = None
        resp.is_guest_customer = True

    resp.mechanic_name = wo.assigned_mechanic.username if wo.assigned_mechanic else "Atanmadı"
    resp.total_parts_amount = float(to_decimal(wo.total_parts_amount))
    resp.total_labor_amount = float(to_decimal(wo.total_labor_amount))
    resp.subtotal_amount = float(
        to_decimal(to_decimal(wo.total_parts_amount) + to_decimal(wo.total_labor_amount))
    )
    resp.parts_cost_amount = float(_work_order_cost(wo))
    resp.discount_amount = float(to_decimal(wo.discount_amount))
    final_tot = to_decimal(wo.grand_total or wo.total_cost)
    paid = to_decimal(wo.paid_amount)
    resp.total_cost = float(final_tot)
    resp.grand_total = float(final_tot)
    resp.paid_amount = float(paid)
    resp.remaining_amount = float(max(Decimal("0.00"), final_tot - paid))
    if wo.estimated_cost is not None:
        resp.estimated_cost = float(to_decimal(wo.estimated_cost))

    if include_items:
        item_responses = []
        for i in wo.items:
            ir = WorkOrderItemResponse.model_validate(i)
            ir.quantity = float(to_decimal(i.quantity, "1.00"))
            ir.unit_price = float(to_decimal(i.unit_price))
            ir.total_price = float(to_decimal(i.total_price))
            ir.unit_cost = float(to_decimal(i.unit_cost)) if i.unit_cost is not None else None
            if i.spare_part:
                ir.oem_code = i.spare_part.oem_code
                ir.barcode = i.spare_part.barcode
            item_responses.append(ir)
        resp.items = item_responses

    return resp


def _work_order_cost(wo: models.WorkOrder) -> Decimal:
    """İş emrindeki PART kalemlerinin toplam alış maliyeti (zararına satış kontrolü)."""
    return sum(
        (
            to_decimal(to_decimal(i.unit_cost) * to_decimal(i.quantity, "1.00"))
            for i in (wo.items or [])
            if i.item_type == "PART" and i.unit_cost is not None
        ),
        Decimal("0.00"),
    )


def _build_vehicle_history_response(db: Session, vehicle: models.TorosVehicle) -> VehicleHistoryResponse:
    # Hem vehicle_id hem de normalize edilmiş vehicle_plate eşleşen tüm iş emirlerini kronolojik (yeniden eskiye) çek
    orders = (
        db.query(models.WorkOrder)
        .filter(
            or_(
                models.WorkOrder.vehicle_id == vehicle.id,
                models.WorkOrder.vehicle_plate == vehicle.plate,
            )
        )
        .order_by(models.WorkOrder.created_at.desc(), models.WorkOrder.id.desc())
        .all()
    )
    orders_detail = [_enrich_work_order(wo, include_items=True) for wo in orders]
    total_spent = sum(
        (to_decimal(wo.grand_total or wo.total_cost) for wo in orders if wo.status != "CANCELLED"),
        Decimal("0.00"),
    )
    owner_resp = (
        _enrich_toros_customer(vehicle.toros_customer)
        if vehicle.toros_customer and not vehicle.toros_customer.is_deleted
        else None
    )
    return VehicleHistoryResponse(
        vehicle=_enrich_vehicle(vehicle, include_recent_orders=True),
        toros_customer=owner_resp,
        total_visits=len(orders),
        total_spent=float(to_decimal(total_spent)),
        work_orders=orders_detail,
    )


# ==============================================================================
# 0. TOROS BAĞIMSIZ MÜŞTERİLERİ (toros_customers - SERVİS CRM)
# ==============================================================================

@toros_router.get("/api/toros/customers", response_model=List[TorosCustomerResponse])
@toros_router.get("/toros/customers", response_model=List[TorosCustomerResponse])
def list_toros_customers(
    q: Optional[str] = Query(None, description="Arama terimi (Ad Soyad / Şirket / Telefon / Plaka)"),
    query: Optional[str] = Query(None, description="Alternatif arama parametresi"),
    customer_type: Optional[str] = None,
    only_with_debt: bool = False,
    limit: int = 100,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """OnPar'dan tamamen bağımsız Toros Servis Müşterilerini listeler ve ?q= ile arar."""
    search_term = (q if q is not None else query) or ""
    db_q = db.query(models.TorosCustomer).filter(models.TorosCustomer.is_deleted == False)

    if customer_type and customer_type.upper() != "ALL":
        ct = customer_type.strip().upper()
        if ct == "CORPORATE":
            ct = "COMPANY"
        db_q = db_q.filter(models.TorosCustomer.customer_type == ct)

    if only_with_debt:
        db_q = db_q.filter(models.TorosCustomer.balance > Decimal("0.00"))

    if search_term.strip():
        raw = search_term.strip()
        norm_plate = format_plate(raw)
        db_q = db_q.outerjoin(
            models.TorosVehicle,
            models.TorosVehicle.toros_customer_id == models.TorosCustomer.id,
        ).filter(
            or_(
                models.TorosCustomer.full_name.ilike(f"%{raw}%"),
                models.TorosCustomer.phone.ilike(f"%{raw}%"),
                models.TorosCustomer.secondary_phone.ilike(f"%{raw}%"),
                models.TorosCustomer.company_name.ilike(f"%{raw}%"),
                models.TorosCustomer.tax_number.ilike(f"%{raw}%"),
                models.TorosVehicle.plate.ilike(f"%{norm_plate}%"),
            )
        ).distinct()

    customers = (
        db_q.order_by(models.TorosCustomer.updated_at.desc(), models.TorosCustomer.id.desc())
        .limit(limit)
        .all()
    )
    return [_enrich_toros_customer(tc) for tc in customers]


@toros_router.post("/api/toros/customers", response_model=TorosCustomerResponse, status_code=status.HTTP_201_CREATED)
@toros_router.post("/toros/customers", response_model=TorosCustomerResponse, status_code=status.HTTP_201_CREATED)
def create_toros_customer(
    tc_in: TorosCustomerCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Yeni bağımsız Toros Müşterisi (INDIVIDUAL / COMPANY) oluşturur."""
    if tc_in.linked_onpar_customer_id is not None:
        onpar_c = db.query(models.Customer).filter(
            models.Customer.id == tc_in.linked_onpar_customer_id,
            models.Customer.is_deleted == False,
        ).first()
        if not onpar_c:
            raise HTTPException(status_code=404, detail="Bağlanmak istenen OnPar carisi bulunamadı.")

    now = get_utc_now()
    tc = models.TorosCustomer(
        customer_type=tc_in.customer_type,
        full_name=tc_in.full_name.strip(),
        phone=tc_in.phone.strip() if tc_in.phone else None,
        secondary_phone=tc_in.secondary_phone.strip() if tc_in.secondary_phone else None,
        tax_number=tc_in.tax_number.strip() if tc_in.tax_number else None,
        tax_office=tc_in.tax_office.strip() if tc_in.tax_office else None,
        email=tc_in.email.strip() if tc_in.email else None,
        company_name=tc_in.company_name.strip() if tc_in.company_name else None,
        address=tc_in.address.strip() if tc_in.address else None,
        notes=tc_in.notes.strip() if tc_in.notes else None,
        linked_onpar_customer_id=tc_in.linked_onpar_customer_id,
        balance=Decimal("0.00"),
        created_at=now,
        updated_at=now,
    )
    db.add(tc)
    db.flush()

    db.add(models.AuditLog(
        user_id=current_user.id,
        action="TOROS_CUSTOMER_CREATED",
        entity_name="toros_customers",
        entity_id=tc.id,
        details=f"Toros Müşterisi Oluşturuldu: {tc.full_name} ({tc.customer_type}, {tc.phone or '-'})",
        created_at=now,
    ))
    db.commit()
    db.refresh(tc)
    return _enrich_toros_customer(tc)


@toros_router.get("/api/toros/customers/{tc_id}", response_model=TorosCustomerDetailResponse)
@toros_router.get("/toros/customers/{tc_id}", response_model=TorosCustomerDetailResponse)
def get_toros_customer_detail(
    tc_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Toros müşterisinin profilini, araçlarını, iş emirlerini ve servis cari hareketlerini döner."""
    tc = db.query(models.TorosCustomer).filter(
        models.TorosCustomer.id == tc_id,
        models.TorosCustomer.is_deleted == False,
    ).first()
    if not tc:
        raise HTTPException(status_code=404, detail="Toros servis müşterisi bulunamadı.")

    base = _enrich_toros_customer(tc)
    tx_list = []
    for tx in (tc.transactions or []):
        tx_resp = TorosCustomerTransactionResponse.model_validate(tx)
        tx_resp.amount = float(to_decimal(tx.amount))
        tx_resp.work_order_number = tx.work_order.order_number if tx.work_order else None
        tx_list.append(tx_resp)

    return TorosCustomerDetailResponse(
        **base.model_dump(),
        vehicles=[_enrich_vehicle(v, include_recent_orders=False) for v in (tc.vehicles or [])],
        work_orders=[_enrich_work_order(wo, include_items=False) for wo in (tc.work_orders or [])],
        transactions=tx_list,
    )


@toros_router.put("/api/toros/customers/{tc_id}", response_model=TorosCustomerResponse)
@toros_router.put("/toros/customers/{tc_id}", response_model=TorosCustomerResponse)
def update_toros_customer(
    tc_id: int,
    tc_in: TorosCustomerUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Toros Müşterisi bilgilerini günceller."""
    tc = db.query(models.TorosCustomer).filter(
        models.TorosCustomer.id == tc_id,
        models.TorosCustomer.is_deleted == False,
    ).first()
    if not tc:
        raise HTTPException(status_code=404, detail="Toros servis müşterisi bulunamadı.")

    if tc_in.full_name is not None and tc_in.full_name.strip():
        tc.full_name = tc_in.full_name.strip()
    if tc_in.customer_type is not None:
        ct = tc_in.customer_type.strip().upper()
        tc.customer_type = "COMPANY" if ct in ("COMPANY", "CORPORATE") else "INDIVIDUAL"
    if tc_in.phone is not None:
        tc.phone = tc_in.phone.strip() or None
    if tc_in.secondary_phone is not None:
        tc.secondary_phone = tc_in.secondary_phone.strip() or None
    if tc_in.tax_number is not None:
        tc.tax_number = tc_in.tax_number.strip() or None
    if tc_in.tax_office is not None:
        tc.tax_office = tc_in.tax_office.strip() or None
    if tc_in.email is not None:
        tc.email = tc_in.email.strip() or None
    if tc_in.company_name is not None:
        tc.company_name = tc_in.company_name.strip() or None
    if tc_in.address is not None:
        tc.address = tc_in.address.strip() or None
    if tc_in.notes is not None:
        tc.notes = tc_in.notes.strip() or None

    if tc_in.unlink_onpar_customer:
        tc.linked_onpar_customer_id = None
    elif tc_in.linked_onpar_customer_id is not None:
        onpar_c = db.query(models.Customer).filter(
            models.Customer.id == tc_in.linked_onpar_customer_id,
            models.Customer.is_deleted == False,
        ).first()
        if not onpar_c:
            raise HTTPException(status_code=404, detail="Bağlanmak istenen OnPar carisi bulunamadı.")
        tc.linked_onpar_customer_id = onpar_c.id

    tc.updated_at = get_utc_now()
    db.commit()
    db.refresh(tc)
    return _enrich_toros_customer(tc)


@toros_router.delete("/api/toros/customers/{tc_id}")
@toros_router.delete("/toros/customers/{tc_id}")
def delete_toros_customer(
    tc_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Toros müşterisini güvenli arşivler (Soft Delete)."""
    tc = db.query(models.TorosCustomer).filter(
        models.TorosCustomer.id == tc_id,
        models.TorosCustomer.is_deleted == False,
    ).first()
    if not tc:
        raise HTTPException(status_code=404, detail="Toros servis müşterisi bulunamadı.")

    # Cari bütünlüğü: bakiyesi kapanmamış veya açık iş emri olan müşteri arşivlenmez
    # (aksi halde borç/alacak ve aktif araç kabulü sahipsiz kalır).
    if to_decimal(tc.balance) != Decimal("0.00"):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Müşterinin {to_decimal(tc.balance)} TL açık cari bakiyesi var. "
                "Önce tahsilat/mahsup ile bakiyeyi kapatın."
            ),
        )
    open_wo = (
        db.query(models.WorkOrder)
        .filter(
            models.WorkOrder.toros_customer_id == tc.id,
            models.WorkOrder.status.notin_(["CLOSED", "CANCELLED"]),
        )
        .count()
    )
    if open_wo:
        raise HTTPException(
            status_code=400,
            detail=f"Müşterinin {open_wo} açık iş emri var. Önce iş emirlerini kapatın veya iptal edin.",
        )

    now = get_utc_now()
    tc.is_deleted = True
    tc.deleted_at = now
    tc.updated_at = now
    db.add(models.AuditLog(
        user_id=current_user.id,
        action="TOROS_CUSTOMER_DELETED",
        entity_name="toros_customers",
        entity_id=tc.id,
        details=f"Toros Müşterisi Silindi (Soft Delete): {tc.full_name}",
        created_at=now,
    ))
    db.commit()
    return {"status": "success", "message": "Toros servis müşterisi başarıyla silindi."}


@toros_router.post(
    "/api/toros/customers/{tc_id}/transactions",
    response_model=TorosCustomerTransactionResponse,
    status_code=status.HTTP_201_CREATED,
)
@toros_router.post(
    "/toros/customers/{tc_id}/transactions",
    response_model=TorosCustomerTransactionResponse,
    status_code=status.HTTP_201_CREATED,
)
def add_toros_customer_transaction(
    tc_id: int,
    tx_in: TorosCustomerTransactionCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Toros Servis Müşterisi cari hareketi (TAHSILAT -> TOROS_KASA / ONPAR_KASA'ya giriş + ters virman, BORCLANDIRMA, IADE)."""
    tx_type = tx_in.transaction_type.strip().upper()
    if tx_type not in ("TAHSILAT", "BORCLANDIRMA", "IADE"):
        raise HTTPException(status_code=400, detail="Geçersiz işlem türü. TAHSILAT, BORCLANDIRMA veya IADE olmalıdır.")

    target_reg = (
        _normalize_target_register(tx_in.target_register)
        if tx_type == "TAHSILAT"
        else "TOROS_KASA"
    )

    tc = (
        db.query(models.TorosCustomer)
        .filter(models.TorosCustomer.id == tc_id, models.TorosCustomer.is_deleted == False)
        .with_for_update()
        .first()
    )
    if not tc:
        raise HTTPException(status_code=404, detail="Toros servis müşterisi bulunamadı.")

    amount_dec = to_decimal(tx_in.amount)
    method = (tx_in.payment_method or "Nakit").strip() or "Nakit"
    now = get_utc_now()
    cur_bal = to_decimal(tc.balance)
    created_ic_tx: Optional[models.Intercompany_Transaction] = None
    # İskonto / Yuvarlama: yalnız TAHSILAT'ta; kasaya girmez, cari bakiyeden düşer
    discount_dec = (
        to_decimal(tx_in.discount_amount)
        if tx_type == "TAHSILAT" and tx_in.discount_amount
        else Decimal("0.00")
    )
    enforce_collection_discount(db, current_user, amount_dec, discount_dec)

    if tx_type == "BORCLANDIRMA":
        tc.balance = to_decimal(cur_bal + amount_dec)
    elif tx_type in ("TAHSILAT", "IADE"):
        tc.balance = to_decimal(cur_bal - amount_dec - discount_dec)

    tc.updated_at = now
    tx = models.TorosCustomerTransaction(
        toros_customer_id=tc.id,
        work_order_id=tx_in.work_order_id,
        transaction_type=tx_type,
        amount=amount_dec,
        payment_method=method,
        target_register=target_reg if tx_type == "TAHSILAT" else None,
        description=tx_in.description or f"Toros Servis {tx_type}",
        user_id=current_user.id,
        created_at=now,
    )
    db.add(tx)
    db.flush()

    if tx_type == "TAHSILAT":
        target_kasa = get_or_create_kasa(db, target_reg, for_update=True)
        target_kasa.balance = to_decimal(to_decimal(target_kasa.balance) + amount_dec)
        target_kasa.updated_at = now
        kasa_note_suffix = (
            " (Toros Cari Tahsilatı -> OnPar Kasası)"
            if target_reg == "ONPAR_KASA"
            else ""
        )
        record_cash_transaction(
            db,
            kasa=target_kasa,
            direction="IN",
            amount=amount_dec,
            transaction_type="TOROS_CUSTOMER_COLLECTION",
            payment_method=method,
            reference_type="toros_customer_tx",
            reference_id=tx.id,
            description=(
                (tx_in.description or f"Toros Cari Tahsilat: {tc.full_name}") + kasa_note_suffix
            ).strip(),
            user_id=current_user.id,
            created_at=now,
        )

        # Açık hesaptaki (ON_ACCOUNT) iş emirlerine FIFO / hedefli dağıtım ve virman/satış defteri senkronizasyonu
        rem_to_alloc = amount_dec
        candidate_orders: List[models.WorkOrder] = []
        if tx_in.work_order_id:
            specific_wo = (
                db.query(models.WorkOrder)
                .filter(
                    models.WorkOrder.id == tx_in.work_order_id,
                    models.WorkOrder.toros_customer_id == tc.id,
                    models.WorkOrder.status != "CANCELLED",
                )
                .with_for_update()
                .first()
            )
            if specific_wo:
                candidate_orders.append(specific_wo)
        else:
            candidate_orders = (
                db.query(models.WorkOrder)
                .filter(
                    models.WorkOrder.toros_customer_id == tc.id,
                    models.WorkOrder.payment_status == "ON_ACCOUNT",
                    models.WorkOrder.status != "CANCELLED",
                )
                .order_by(models.WorkOrder.created_at.asc(), models.WorkOrder.id.asc())
                .with_for_update()
                .all()
            )

        for open_wo in candidate_orders:
            if rem_to_alloc <= Decimal("0.00"):
                break
            wo_grand = to_decimal(open_wo.grand_total or open_wo.total_cost)
            wo_paid = to_decimal(open_wo.paid_amount)
            wo_rem = max(Decimal("0.00"), to_decimal(wo_grand - wo_paid))
            if wo_rem <= Decimal("0.00"):
                continue
            alloc = min(rem_to_alloc, wo_rem)
            open_wo.paid_amount = to_decimal(wo_paid + alloc)
            if target_reg == "ONPAR_KASA":
                open_wo.onpar_kasa_paid_amount = to_decimal(
                    to_decimal(open_wo.onpar_kasa_paid_amount) + alloc
                )
            else:
                open_wo.toros_kasa_paid_amount = to_decimal(
                    to_decimal(open_wo.toros_kasa_paid_amount) + alloc
                )
            open_wo.last_payment_method = method
            open_wo.last_payment_register = target_reg
            if open_wo.paid_amount >= wo_grand:
                open_wo.payment_status = "PAID"
            open_wo.updated_at = now
            wo_ic = _reconcile_work_order_intercompany_and_sales(
                db=db,
                wo=open_wo,
                payment_method=method,
                user_id=current_user.id,
                now=now,
            )
            if wo_ic is not None:
                created_ic_tx = wo_ic
            rem_to_alloc = to_decimal(rem_to_alloc - alloc)

        # İskonto/yuvarlama tutarını hâlâ kalanı olan iş emirlerine iskonto olarak dağıt
        # (iş emri kalanı ile cari bakiye birlikte sıfırlanır; kasa etkilenmez).
        disc_left = discount_dec
        if disc_left > Decimal("0.00"):
            db.add(models.TorosCustomerTransaction(
                toros_customer_id=tc.id,
                work_order_id=tx_in.work_order_id,
                transaction_type="ISKONTO",
                amount=disc_left,
                payment_method="İskonto/Yuvarlama",
                target_register=None,
                description=f"Tahsilat İskontosu / Yuvarlama ({tx_in.description or tc.full_name})",
                user_id=current_user.id,
                created_at=now,
            ))
            for open_wo in candidate_orders:
                if disc_left <= Decimal("0.00"):
                    break
                wo_rem = max(
                    Decimal("0.00"),
                    to_decimal(to_decimal(open_wo.grand_total or open_wo.total_cost) - to_decimal(open_wo.paid_amount)),
                )
                if wo_rem <= Decimal("0.00"):
                    continue
                d_alloc = min(disc_left, wo_rem)
                open_wo.discount_amount = to_decimal(to_decimal(open_wo.discount_amount) + d_alloc)
                recalculate_work_order_totals(open_wo)
                if to_decimal(open_wo.paid_amount) >= to_decimal(open_wo.grand_total):
                    open_wo.payment_status = "PAID"
                _reconcile_work_order_intercompany_and_sales(
                    db=db, wo=open_wo, payment_method=method, user_id=current_user.id, now=now
                )
                disc_left = to_decimal(disc_left - d_alloc)

        # İş emrine bağlı olmayan saf Toros cari alacağı ONPAR_KASA'ya tahsil edildiyse ters virman oluştur
        if rem_to_alloc > Decimal("0.00") and target_reg == "ONPAR_KASA":
            created_ic_tx = models.Intercompany_Transaction(
                source_company="ONPAR",
                target_company="TOROS",
                transaction_type="REVERSE_TOROS_COLLECTION_VIRMAN",
                customer_id=tc.linked_onpar_customer_id,
                work_order_id=tx_in.work_order_id,
                amount=rem_to_alloc,
                payment_method=method,
                status="PENDING_SETTLEMENT",
                description=(
                    f"Toros Cari Tahsilatı ({tc.full_name}) OnPar Kasasına Alındı - "
                    f"Toros Servis Alacağı Ters Virmanı"
                ),
                created_by_user_id=current_user.id,
                created_at=now,
                updated_at=now,
            )
            db.add(created_ic_tx)
            db.flush()

    db.add(models.AuditLog(
        user_id=current_user.id,
        action=f"TOROS_CUSTOMER_{tx_type}",
        entity_name="toros_customer_transactions",
        entity_id=tx.id,
        details=(
            f"Toros Müşterisi #{tc.id} ({tc.full_name}) {tx_type}: {amount_dec} TL "
            f"({tx.payment_method}, Kasa: {target_reg if tx_type == 'TAHSILAT' else '-'})"
            + (f" | İskonto/Yuvarlama: {discount_dec} TL" if discount_dec > Decimal("0.00") else "")
        ),
        created_at=now,
    ))
    db.commit()
    db.refresh(tx)

    toros_k = get_or_create_kasa(db, "TOROS_KASA", create_if_missing=False)
    onpar_k = get_or_create_kasa(db, "ONPAR_KASA", create_if_missing=False)

    resp = TorosCustomerTransactionResponse.model_validate(tx)
    resp.amount = float(to_decimal(tx.amount))
    resp.target_register = tx.target_register or "TOROS_KASA"
    resp.toros_kasa_new_balance = float(to_decimal(toros_k.balance)) if toros_k else 0.0
    resp.onpar_kasa_new_balance = float(to_decimal(onpar_k.balance)) if onpar_k else 0.0
    resp.intercompany_transaction_id = created_ic_tx.id if created_ic_tx else None
    resp.work_order_number = tx.work_order.order_number if tx.work_order else None
    return resp


@toros_router.post("/api/toros/customers/{tc_id}/balance-adjust", response_model=TorosCustomerResponse)
@toros_router.post("/toros/customers/{tc_id}/balance-adjust", response_model=TorosCustomerResponse)
def adjust_toros_customer_balance(
    tc_id: int,
    adj_in: BalanceAdjustRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Patron: Toros cari bakiyesini doğrudan düzeltir (kasa etkilenmez, zorunlu not + Audit Log)."""
    tc = (
        db.query(models.TorosCustomer)
        .filter(models.TorosCustomer.id == tc_id, models.TorosCustomer.is_deleted == False)
        .with_for_update()
        .first()
    )
    if not tc:
        raise HTTPException(status_code=404, detail="Toros servis müşterisi bulunamadı.")
    old_bal = to_decimal(tc.balance)
    if adj_in.new_balance is not None:
        new_bal = to_decimal(adj_in.new_balance)
    elif adj_in.delta is not None:
        new_bal = to_decimal(old_bal + to_decimal(adj_in.delta))
    else:
        raise HTTPException(status_code=400, detail="new_balance veya delta alanlarından biri zorunludur.")
    diff = to_decimal(new_bal - old_bal)
    if diff == Decimal("0.00"):
        return _enrich_toros_customer(tc)
    now = get_utc_now()
    tc.balance = new_bal
    tc.updated_at = now
    db.add(models.TorosCustomerTransaction(
        toros_customer_id=tc.id,
        transaction_type="BAKIYE_DUZELTME",
        amount=abs(diff),
        payment_method="Düzeltme",
        target_register=None,
        description=f"Cari Bakiye Düzeltme ({'Borç +' if diff > 0 else 'Alacak -'}{abs(diff)} TL): {adj_in.note.strip()}",
        user_id=current_user.id,
        created_at=now,
    ))
    db.add(models.AuditLog(
        user_id=current_user.id,
        action="TOROS_CUSTOMER_BALANCE_ADJUSTED",
        entity_name="toros_customers",
        entity_id=tc.id,
        details=json.dumps({
            "customer": tc.full_name,
            "old_balance": str(old_bal),
            "new_balance": str(new_bal),
            "diff": str(diff),
            "note": adj_in.note.strip(),
        }, ensure_ascii=False),
        created_at=now,
    ))
    db.commit()
    db.refresh(tc)
    return _enrich_toros_customer(tc)


# ==============================================================================
# 0b. SORUMLU USTA (MECHANICS) LİSTESİ
# ==============================================================================

@toros_router.get("/api/toros/mechanics", response_model=List[TorosMechanicResponse])
@toros_router.get("/toros/mechanics", response_model=List[TorosMechanicResponse])
def list_toros_mechanics(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """İş emrine atanabilecek aktif ustaları ve servis yetkililerini listeler."""
    users = db.query(models.User).filter(models.User.is_active == True).all()
    eligible = [u for u in users if ((u.role or "").lower() in ("mechanic", "usta") or is_manager_or_owner(u))]
    if not eligible:
        eligible = users
    eligible.sort(key=lambda u: (0 if (u.role or "").lower() in ("mechanic", "usta") else 1, u.username.lower()))
    return [TorosMechanicResponse.model_validate(u) for u in eligible]


# ==============================================================================
# 1. TOROS ARAÇLAR (toros_vehicles), AKILLI PLAKA LOOKUP & PLAKA SERVİS GEÇMİŞİ
# ==============================================================================

@toros_router.get("/api/toros/vehicles", response_model=List[TorosVehicleResponse])
@toros_router.get("/toros/vehicles", response_model=List[TorosVehicleResponse])
def list_toros_vehicles(
    q: Optional[str] = Query(None, description="Plaka, marka, model, şasi veya müşteri arama"),
    query: Optional[str] = Query(None, description="Alternatif arama parametresi"),
    toros_customer_id: Optional[int] = None,
    limit: int = 100,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Toros kayıtlı araçlarını listeler (plaka / müşteri / marka / model aramalı)."""
    search_term = (q if q is not None else query) or ""
    db_q = db.query(models.TorosVehicle)
    if toros_customer_id:
        db_q = db_q.filter(models.TorosVehicle.toros_customer_id == toros_customer_id)

    if search_term.strip():
        raw = search_term.strip()
        norm_q = format_plate(raw)
        db_q = db_q.outerjoin(
            models.TorosCustomer,
            models.TorosVehicle.toros_customer_id == models.TorosCustomer.id,
        ).filter(
            or_(
                models.TorosVehicle.plate.ilike(f"%{norm_q}%"),
                models.TorosVehicle.brand.ilike(f"%{raw}%"),
                models.TorosVehicle.model.ilike(f"%{raw}%"),
                models.TorosVehicle.vin.ilike(f"%{raw}%"),
                models.TorosCustomer.full_name.ilike(f"%{raw}%"),
                models.TorosCustomer.phone.ilike(f"%{raw}%"),
            )
        ).distinct()

    vehicles = (
        db_q.order_by(models.TorosVehicle.updated_at.desc(), models.TorosVehicle.id.desc())
        .limit(limit)
        .all()
    )
    return [_enrich_vehicle(v, include_recent_orders=False) for v in vehicles]


@toros_router.get("/api/toros/vehicles/lookup/{plate}", response_model=VehicleLookupResponse)
@toros_router.get("/toros/vehicles/lookup/{plate}", response_model=VehicleLookupResponse)
def lookup_vehicle_by_plate(
    plate: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    GÖREV 2: Akıllı Plaka Sorgulama (GET /api/toros/vehicles/lookup/{plate})
    Plaka girildiğinde araç kayıtlıysa araç bilgilerini, bağlı TorosCustomer bilgisini
    ve son iş emri özetini (son km, son tarih, toplam ziyaret) döner.
    """
    norm_plate = format_plate(plate)
    vehicle = db.query(models.TorosVehicle).filter(models.TorosVehicle.plate == norm_plate).first()
    if not vehicle:
        return VehicleLookupResponse(found=False, plate=norm_plate)

    orders = (
        db.query(models.WorkOrder)
        .filter(
            or_(
                models.WorkOrder.vehicle_id == vehicle.id,
                models.WorkOrder.vehicle_plate == vehicle.plate,
            )
        )
        .order_by(models.WorkOrder.created_at.desc(), models.WorkOrder.id.desc())
        .all()
    )
    last_wo = _build_wo_brief(orders[0]) if orders else None
    owner_resp = (
        _enrich_toros_customer(vehicle.toros_customer)
        if vehicle.toros_customer and not vehicle.toros_customer.is_deleted
        else None
    )

    last_km = vehicle.last_km or (last_wo.mileage_in if last_wo else None)
    return VehicleLookupResponse(
        found=True,
        plate=vehicle.plate,
        vehicle=_enrich_vehicle(vehicle, include_recent_orders=True),
        toros_customer=owner_resp,
        last_work_order=last_wo,
        total_visits=len(orders),
        last_km=last_km,
        last_visit_at=last_wo.created_at if last_wo else vehicle.updated_at,
    )


@toros_router.get("/api/toros/vehicles/by-plate/{plate}", response_model=TorosVehicleResponse)
@toros_router.get("/toros/vehicles/by-plate/{plate}", response_model=TorosVehicleResponse)
def get_vehicle_by_plate(
    plate: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Plakaya göre araç kaydını getirir (uyumluluk ucu)."""
    norm_plate = format_plate(plate)
    vehicle = db.query(models.TorosVehicle).filter(models.TorosVehicle.plate == norm_plate).first()
    if not vehicle:
        raise HTTPException(status_code=404, detail="Araç bulunamadı.")
    return _enrich_vehicle(vehicle, include_recent_orders=True)


@toros_router.get("/api/toros/vehicles/{plate}/history", response_model=VehicleHistoryResponse)
@toros_router.get("/toros/vehicles/{plate}/history", response_model=VehicleHistoryResponse)
def get_vehicle_history_by_plate(
    plate: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    GÖREV 2: Plaka Servis Geçmişi (GET /api/toros/vehicles/{plate}/history)
    O plakaya ait bugüne kadar açılmış tüm iş emirlerini, içindeki parça (PART) ve
    işçilik (LABOR) kalemlerini, giriş kilometrelerini ve tutarlarını kronolojik (yeniden eskiye) döner.
    """
    norm_plate = format_plate(plate)
    vehicle = db.query(models.TorosVehicle).filter(models.TorosVehicle.plate == norm_plate).first()
    if not vehicle:
        raise HTTPException(status_code=404, detail=f"'{norm_plate}' plakalı araç bulunamadı.")
    return _build_vehicle_history_response(db, vehicle)


@toros_router.get("/api/toros/vehicles/{vehicle_id}", response_model=VehicleHistoryResponse)
@toros_router.get("/toros/vehicles/{vehicle_id}", response_model=VehicleHistoryResponse)
def get_vehicle_detail_by_id(
    vehicle_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Araç ID'sine göre Plaka Servis Karnesi ve kronolojik geçmişi döner."""
    vehicle = db.query(models.TorosVehicle).filter(models.TorosVehicle.id == vehicle_id).first()
    if not vehicle:
        raise HTTPException(status_code=404, detail="Araç bulunamadı.")
    return _build_vehicle_history_response(db, vehicle)


@toros_router.post("/api/toros/vehicles", response_model=TorosVehicleResponse, status_code=status.HTTP_201_CREATED)
@toros_router.post("/toros/vehicles", response_model=TorosVehicleResponse, status_code=status.HTTP_201_CREATED)
def create_toros_vehicle(
    v_in: TorosVehicleCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Yeni Toros araç kaydı oluşturur."""
    norm_plate = format_plate(v_in.plate or "")
    existing = (
        db.query(models.TorosVehicle)
        .execution_options(include_deleted=True)
        .filter(models.TorosVehicle.plate == norm_plate)
        .first()
    )
    if existing and not existing.is_deleted:
        raise HTTPException(status_code=400, detail=f"'{norm_plate}' plakalı araç zaten kayıtlı.")
    if existing and existing.is_deleted:
        # Arşivdeki aynı plakalı araç yeni bilgilerle geri yüklenir (plaka UNIQUE çakışması olmaz)
        now = get_utc_now()
        existing.is_deleted = False
        existing.deleted_at = None
        existing.toros_customer_id = v_in.toros_customer_id
        existing.brand = v_in.brand.strip()
        existing.model = v_in.model.strip()
        existing.year = v_in.year
        existing.vin = v_in.vin.strip() if v_in.vin else existing.vin
        existing.last_km = max(existing.last_km or 0, v_in.last_km or 0)
        existing.updated_at = now
        db.add(models.AuditLog(
            user_id=current_user.id,
            action="TOROS_VEHICLE_RESTORED",
            entity_name="toros_vehicles",
            entity_id=existing.id,
            details=f"Arşivdeki {norm_plate} plakalı araç yeniden kaydedildi.",
            created_at=now,
        ))
        db.commit()
        db.refresh(existing)
        return _enrich_vehicle(existing, include_recent_orders=False)

    now = get_utc_now()
    vehicle = models.TorosVehicle(
        plate=norm_plate,
        toros_customer_id=v_in.toros_customer_id,
        brand=v_in.brand.strip(),
        model=v_in.model.strip(),
        year=v_in.year,
        vin=v_in.vin.strip() if v_in.vin else None,
        engine_code=v_in.engine_code.strip() if v_in.engine_code else None,
        fuel_type=v_in.fuel_type.strip() if v_in.fuel_type else None,
        color=v_in.color.strip() if v_in.color else None,
        last_km=v_in.last_km or 0,
        notes=v_in.notes,
        created_at=now,
        updated_at=now,
    )
    db.add(vehicle)
    db.commit()
    db.refresh(vehicle)
    return _enrich_vehicle(vehicle, include_recent_orders=False)


@toros_router.put("/api/toros/vehicles/{vehicle_id}", response_model=TorosVehicleResponse)
@toros_router.put("/toros/vehicles/{vehicle_id}", response_model=TorosVehicleResponse)
def update_toros_vehicle(
    vehicle_id: int,
    v_in: TorosVehicleUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Kayıtlı Toros aracını günceller."""
    vehicle = (
        db.query(models.TorosVehicle)
        .filter(models.TorosVehicle.id == vehicle_id)
        .with_for_update()
        .first()
    )
    if not vehicle:
        raise HTTPException(status_code=404, detail="Araç bulunamadı.")

    now = get_utc_now()
    audit_notes: List[str] = []
    new_plate_raw = v_in.plate if v_in.plate is not None else v_in.plate_number
    if new_plate_raw is not None and new_plate_raw.strip():
        new_plate = format_plate(new_plate_raw)
        if new_plate != vehicle.plate:
            clash = (
                db.query(models.TorosVehicle)
                .execution_options(include_deleted=True)
                .filter(models.TorosVehicle.plate == new_plate, models.TorosVehicle.id != vehicle.id)
                .first()
            )
            if clash:
                raise HTTPException(
                    status_code=400,
                    detail=f"'{new_plate}' plakası başka bir araç kaydında kullanılıyor"
                    + (" (arşivde)." if clash.is_deleted else "."),
                )
            old_plate = vehicle.plate
            vehicle.plate = new_plate
            # Servis geçmişinin kopmaması için bu araca bağlı iş emirlerinin plaka sütunu da güncellenir
            for wo_row in (
                db.query(models.WorkOrder)
                .execution_options(include_deleted=True)
                .filter(
                    or_(
                        models.WorkOrder.vehicle_id == vehicle.id,
                        models.WorkOrder.vehicle_plate == old_plate,
                    )
                )
                .all()
            ):
                wo_row.vehicle_plate = new_plate
                wo_row.vehicle_id = vehicle.id
            audit_notes.append(f"Plaka: {old_plate} -> {new_plate}")

    if v_in.unlink_customer:
        if vehicle.toros_customer_id is not None:
            audit_notes.append(f"Sahip bağı kaldırıldı (eski müşteri #{vehicle.toros_customer_id})")
        vehicle.toros_customer_id = None
    elif v_in.toros_customer_id is not None and v_in.toros_customer_id != vehicle.toros_customer_id:
        new_owner = (
            db.query(models.TorosCustomer)
            .filter(models.TorosCustomer.id == v_in.toros_customer_id, models.TorosCustomer.is_deleted == False)
            .first()
        )
        if not new_owner:
            raise HTTPException(status_code=404, detail="Devredilecek yeni sahip (Toros müşterisi) bulunamadı.")
        audit_notes.append(
            f"Sahip devri: #{vehicle.toros_customer_id or '-'} -> #{new_owner.id} ({new_owner.full_name})"
            + (f" | Not: {v_in.transfer_note.strip()}" if v_in.transfer_note else "")
        )

    if v_in.brand is not None and v_in.brand.strip():
        vehicle.brand = v_in.brand.strip()
    if v_in.model is not None and v_in.model.strip():
        vehicle.model = v_in.model.strip()
    resolved_year = v_in.year if v_in.year is not None else v_in.model_year
    if resolved_year is not None:
        vehicle.year = resolved_year
    resolved_vin = v_in.vin if v_in.vin is not None else v_in.vin_number
    if resolved_vin is not None:
        vehicle.vin = resolved_vin.strip() or None
    if v_in.engine_code is not None:
        vehicle.engine_code = v_in.engine_code.strip() or None
    if v_in.fuel_type is not None:
        vehicle.fuel_type = v_in.fuel_type.strip() or None
    if v_in.color is not None:
        vehicle.color = v_in.color.strip() or None
    resolved_km = v_in.last_km if v_in.last_km is not None else v_in.mileage
    if resolved_km is not None:
        vehicle.last_km = resolved_km
    if v_in.toros_customer_id is not None and not v_in.unlink_customer:
        vehicle.toros_customer_id = v_in.toros_customer_id
    if v_in.notes is not None:
        vehicle.notes = v_in.notes

    vehicle.updated_at = now
    if audit_notes:
        db.add(models.AuditLog(
            user_id=current_user.id,
            action="TOROS_VEHICLE_UPDATED",
            entity_name="toros_vehicles",
            entity_id=vehicle.id,
            details=f"Araç {vehicle.plate} güncellendi: " + "; ".join(audit_notes),
            created_at=now,
        ))
    db.commit()
    db.refresh(vehicle)
    return _enrich_vehicle(vehicle, include_recent_orders=False)


@toros_router.delete("/api/toros/vehicles/{vehicle_id}")
@toros_router.delete("/api/toros/vehicles/{vehicle_id}/")
@toros_router.delete("/toros/vehicles/{vehicle_id}")
@toros_router.delete("/toros/vehicles/{vehicle_id}/")
def delete_toros_vehicle(
    vehicle_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Aracı/plakayı arşivler (soft delete). Açık iş emri varsa 409 + iş emri bilgisi döner.

    Geçmiş (kapanmış) iş emirleri ve faturalar bozulmaz; araç Arşiv ekranından geri yüklenebilir.
    """
    vehicle = (
        db.query(models.TorosVehicle)
        .filter(models.TorosVehicle.id == vehicle_id)
        .with_for_update()
        .first()
    )
    if not vehicle:
        raise HTTPException(status_code=404, detail="Araç bulunamadı.")
    open_wo = (
        db.query(models.WorkOrder)
        .filter(
            or_(
                models.WorkOrder.vehicle_id == vehicle.id,
                models.WorkOrder.vehicle_plate == vehicle.plate,
            ),
            models.WorkOrder.status.notin_(["CLOSED", "CANCELLED"]),
        )
        .order_by(models.WorkOrder.id.desc())
        .first()
    )
    if open_wo:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "VEHICLE_HAS_OPEN_WORK_ORDER",
                "message": (
                    f"{display_vehicle_plate(vehicle.plate)} plakalı aracın açık İş Emri "
                    f"#{open_wo.order_number} var. Önce iş emrini kapatın, iptal edin veya silin."
                ),
                "work_order_id": open_wo.id,
                "order_number": open_wo.order_number,
            },
        )
    now = get_utc_now()
    vehicle.is_deleted = True
    vehicle.deleted_at = now
    vehicle.updated_at = now
    db.add(models.AuditLog(
        user_id=current_user.id,
        action="TOROS_VEHICLE_DELETED",
        entity_name="toros_vehicles",
        entity_id=vehicle.id,
        details=f"Araç arşivlendi (soft delete): {vehicle.plate} {vehicle.brand} {vehicle.model}",
        created_at=now,
    ))
    db.commit()
    return {"status": "success", "message": f"{display_vehicle_plate(vehicle.plate)} plakalı araç arşivlendi."}


# ==============================================================================
# 2. İŞ EMİRLERİ (WORK ORDERS) YÖNETİMİ
# ==============================================================================

@toros_router.get("/api/toros/work-orders", response_model=List[WorkOrderResponse])
@toros_router.get("/toros/work-orders", response_model=List[WorkOrderResponse])
def list_work_orders(
    status_filter: Optional[str] = None,
    priority: Optional[str] = None,
    mechanic_id: Optional[int] = None,
    toros_customer_id: Optional[int] = None,
    customer_id: Optional[int] = None,
    search: Optional[str] = None,
    limit: int = 50,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """İş emirlerini listeler ve filtreler (Plaka, İş Emri No, Toros Müşterisi, Telefon, Öncelik)."""
    q = db.query(models.WorkOrder)

    if (current_user.role or "").lower() in ("mechanic", "usta"):
        q = q.filter(
            (models.WorkOrder.assigned_mechanic_id == current_user.id)
            | (models.WorkOrder.assigned_mechanic_id.is_(None))
        )
    elif mechanic_id:
        q = q.filter(models.WorkOrder.assigned_mechanic_id == mechanic_id)

    if status_filter and status_filter.upper() != "ALL":
        q = q.filter(models.WorkOrder.status == status_filter.upper())
    if priority and priority.upper() != "ALL":
        q = q.filter(models.WorkOrder.priority == priority.upper())
    if toros_customer_id:
        q = q.filter(models.WorkOrder.toros_customer_id == toros_customer_id)
    if customer_id:
        q = q.filter(models.WorkOrder.customer_id == customer_id)
    if search and search.strip():
        raw = sanitize_like_term(search)
        if raw:
            search_norm = format_plate(raw)
            q = (
                q.outerjoin(models.TorosVehicle, models.WorkOrder.vehicle_id == models.TorosVehicle.id)
                .outerjoin(models.TorosCustomer, models.WorkOrder.toros_customer_id == models.TorosCustomer.id)
                .outerjoin(models.Customer, models.WorkOrder.customer_id == models.Customer.id)
                .filter(
                    or_(
                        models.WorkOrder.order_number.ilike(f"%{raw}%"),
                        models.WorkOrder.vehicle_plate.ilike(f"%{search_norm}%"),
                        models.TorosVehicle.plate.ilike(f"%{search_norm}%"),
                        models.TorosCustomer.full_name.ilike(f"%{raw}%"),
                        models.TorosCustomer.phone.ilike(f"%{raw}%"),
                        models.Customer.name.ilike(f"%{raw}%"),
                        models.WorkOrder.guest_customer_name.ilike(f"%{raw}%"),
                        models.WorkOrder.guest_customer_phone.ilike(f"%{raw}%"),
                    )
                )
                .distinct()
            )

    orders = q.order_by(models.WorkOrder.created_at.desc()).limit(limit).all()
    return [_enrich_work_order(o, include_items=False) for o in orders]


@toros_router.post("/api/toros/work-orders", response_model=WorkOrderDetailResponse, status_code=status.HTTP_201_CREATED)
@toros_router.post("/toros/work-orders", response_model=WorkOrderDetailResponse, status_code=status.HTTP_201_CREATED)
def create_work_order(
    wo_in: WorkOrderCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    GÖREV 2: Profesyonel Araç Kabul & İş Emri Açılışı
    - plate zorunlu, toros_customer_id tamamen opsiyoneldir (müşteri seçmeden açılabilir).
    - Plaka toros_vehicles tablosunda yoksa otomatik oluşturur, varsa last_km ve araç bilgilerini günceller.
    - delivered_by_name, delivered_by_phone, priority (NORMAL/URGENT), estimated_delivery_at alanlarını kaydeder.
    """
    now = get_utc_now()
    toros_customer = None
    legacy_customer = None
    guest_name = (wo_in.guest_customer_name or "").strip() or None
    guest_phone = (wo_in.guest_customer_phone or "").strip() or None

    # 1. Opsiyonel Müşteri Çözümlemesi
    if wo_in.toros_customer_id is not None:
        toros_customer = db.query(models.TorosCustomer).filter(
            models.TorosCustomer.id == wo_in.toros_customer_id,
            models.TorosCustomer.is_deleted == False,
        ).first()
        if not toros_customer:
            raise HTTPException(status_code=404, detail="Seçilen Toros servis müşterisi bulunamadı.")
    elif wo_in.new_customer_name and wo_in.new_customer_name.strip():
        clean_name = wo_in.new_customer_name.strip()
        clean_phone = (wo_in.new_customer_phone or "").strip() or None
        if wo_in.save_as_customer:
            ct = (wo_in.new_customer_type or "INDIVIDUAL").strip().upper()
            if ct == "CORPORATE":
                ct = "COMPANY"
            toros_customer = models.TorosCustomer(
                customer_type=ct if ct in ("INDIVIDUAL", "COMPANY") else "INDIVIDUAL",
                full_name=clean_name,
                phone=clean_phone,
                tax_number=(wo_in.new_customer_tax_number or "").strip() or None,
                email=(wo_in.new_customer_email or "").strip() or None,
                balance=Decimal("0.00"),
                created_at=now,
                updated_at=now,
            )
            db.add(toros_customer)
            db.flush()
        else:
            guest_name = clean_name
            guest_phone = clean_phone
    elif wo_in.customer_id is not None:
        legacy_customer = db.query(models.Customer).filter(models.Customer.id == wo_in.customer_id).first()
        if not legacy_customer:
            raise HTTPException(status_code=404, detail="Belirtilen OnPar müşterisi bulunamadı.")

    # 2. Akıllı Araç Kaydı / Güncellemesi (toros_vehicles)
    norm_plate = format_plate(wo_in.plate or "")
    vehicle = (
        db.query(models.TorosVehicle)
        .execution_options(include_deleted=True)
        .filter(models.TorosVehicle.plate == norm_plate)
        .first()
    )
    if vehicle is not None and vehicle.is_deleted:
        # Arşivlenmiş plakaya yeni iş emri açılıyorsa araç otomatik geri yüklenir
        vehicle.is_deleted = False
        vehicle.deleted_at = None
        vehicle.updated_at = now

    if not vehicle:
        vehicle = models.TorosVehicle(
            plate=norm_plate,
            toros_customer_id=toros_customer.id if toros_customer else None,
            brand=(wo_in.vehicle_brand or "").strip() or "Belirtilmemiş",
            model=(wo_in.vehicle_model or "").strip() or "Belirtilmemiş",
            year=wo_in.vehicle_year,
            vin=(wo_in.vehicle_vin or "").strip() or None,
            engine_code=(wo_in.vehicle_engine_code or "").strip() or None,
            fuel_type=(wo_in.vehicle_fuel_type or "").strip() or None,
            color=(wo_in.vehicle_color or "").strip() or None,
            last_km=wo_in.mileage_in or 0,
            created_at=now,
            updated_at=now,
        )
        db.add(vehicle)
        db.flush()
    else:
        # ÇİFT KAYIT KORUMASI: Aynı plakaya son 2 dakika içinde açılmış ve hâlâ açık bir iş emri varsa
        # (çift tıklama, ağ yeniden denemesi, iki bilgisayardan aynı anda kabul) ikinci kaydı açma.
        recent_open = (
            db.query(models.WorkOrder)
            .filter(
                models.WorkOrder.vehicle_id == vehicle.id,
                models.WorkOrder.status.notin_(["CLOSED", "CANCELLED"]),
            )
            .order_by(models.WorkOrder.id.desc())
            .first()
        )
        if recent_open is not None and recent_open.created_at is not None:
            created = recent_open.created_at
            if created.tzinfo is None:
                created = created.replace(tzinfo=now.tzinfo)
            if (now - created).total_seconds() < 120:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Bu plakaya az önce İş Emri #{recent_open.order_number} açıldı. "
                        "Çift kayıt oluşmaması için yeni iş emri açılmadı; mevcut iş emrini kullanın."
                    ),
                )
        if wo_in.mileage_in is not None and wo_in.mileage_in > (vehicle.last_km or 0):
            vehicle.last_km = wo_in.mileage_in
        if wo_in.vehicle_brand and wo_in.vehicle_brand.strip():
            vehicle.brand = wo_in.vehicle_brand.strip()
        if wo_in.vehicle_model and wo_in.vehicle_model.strip():
            vehicle.model = wo_in.vehicle_model.strip()
        if wo_in.vehicle_year is not None:
            vehicle.year = wo_in.vehicle_year
        if wo_in.vehicle_vin and wo_in.vehicle_vin.strip():
            vehicle.vin = wo_in.vehicle_vin.strip()
        if wo_in.vehicle_engine_code and wo_in.vehicle_engine_code.strip():
            vehicle.engine_code = wo_in.vehicle_engine_code.strip()
        if wo_in.vehicle_fuel_type and wo_in.vehicle_fuel_type.strip():
            vehicle.fuel_type = wo_in.vehicle_fuel_type.strip()
        if wo_in.vehicle_color and wo_in.vehicle_color.strip():
            vehicle.color = wo_in.vehicle_color.strip()
        if toros_customer:
            vehicle.toros_customer_id = toros_customer.id
        vehicle.updated_at = now

    # Eğer iş emrine müşteri seçilmemiş ama kayıtlı aracın zaten bir TorosCustomer sahibi varsa ve misafir adı verilmediyse otomatik bağla
    if not toros_customer and not legacy_customer and not guest_name and vehicle.toros_customer_id:
        existing_owner = db.query(models.TorosCustomer).filter(
            models.TorosCustomer.id == vehicle.toros_customer_id,
            models.TorosCustomer.is_deleted == False,
        ).first()
        if existing_owner:
            toros_customer = existing_owner

    # 3. İş Emrini Oluştur
    order_number = generate_order_number(db)
    complaint_text = wo_in.complaints if wo_in.complaints is not None else wo_in.complaint
    resolved_customer_id = (
        legacy_customer.id
        if legacy_customer
        else (toros_customer.linked_onpar_customer_id if toros_customer else None)
    )

    work_order = models.WorkOrder(
        order_number=order_number,
        vehicle_id=vehicle.id,
        vehicle_plate=norm_plate,
        toros_customer_id=toros_customer.id if toros_customer else None,
        customer_id=resolved_customer_id,
        guest_customer_name=guest_name,
        guest_customer_phone=guest_phone,
        assigned_mechanic_id=wo_in.assigned_mechanic_id,
        status="CREATED",
        priority=wo_in.priority or "NORMAL",
        service_type=(wo_in.service_type or "ARIZA_ONARIM").upper(),
        fuel_level=(wo_in.fuel_level or "").upper() or None,
        delivered_by_name=(wo_in.delivered_by_name or "").strip() or None,
        delivered_by_phone=(wo_in.delivered_by_phone or "").strip() or None,
        estimated_delivery_at=wo_in.estimated_delivery_at,
        estimated_cost=to_decimal(wo_in.estimated_cost) if wo_in.estimated_cost is not None else None,
        intake_notes=(wo_in.intake_notes or "").strip() or None,
        complaints=complaint_text,
        complaint=complaint_text,
        mileage_in=wo_in.mileage_in if wo_in.mileage_in is not None else vehicle.last_km,
        next_service_km=wo_in.next_service_km,
        total_parts_amount=Decimal("0.00"),
        total_labor_amount=Decimal("0.00"),
        discount_amount=Decimal("0.00"),
        total_cost=Decimal("0.00"),
        grand_total=Decimal("0.00"),
        payment_status="UNPAID",
        paid_amount=Decimal("0.00"),
        created_at=now,
        updated_at=now,
    )
    db.add(work_order)
    db.flush()

    customer_label = (
        toros_customer.full_name
        if toros_customer
        else (legacy_customer.name if legacy_customer else (guest_name or "Misafir Müşteri"))
    )
    db.add(models.AuditLog(
        user_id=current_user.id,
        action="WORK_ORDER_CREATED",
        entity_name="work_orders",
        entity_id=work_order.id,
        details=f"İş Emri Açıldı: {order_number} (Plaka: {norm_plate}, Müşteri: {customer_label}, Öncelik: {work_order.priority})",
        created_at=now,
    ))
    db.commit()
    db.refresh(work_order)

    return _enrich_work_order(work_order, include_items=True)


@toros_router.get("/api/toros/work-orders/{work_order_id}", response_model=WorkOrderDetailResponse)
@toros_router.get("/toros/work-orders/{work_order_id}", response_model=WorkOrderDetailResponse)
def get_work_order_detail(
    work_order_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """İş emrinin tüm kalemleriyle birlikte detayını getirir."""
    wo = db.query(models.WorkOrder).filter(models.WorkOrder.id == work_order_id).first()
    if not wo:
        raise HTTPException(status_code=404, detail="İş emri bulunamadı.")
    return _enrich_work_order(wo, include_items=True)


# ==============================================================================
# 3. KALEM EKLEME / ÇIKARMA & İÇ TALEP (INTERNAL USAGE) STOK DÜŞÜMÜ
# ==============================================================================

@toros_router.post("/api/toros/work-orders/{work_order_id}/items", response_model=WorkOrderItemResponse)
@toros_router.post("/toros/work-orders/{work_order_id}/items", response_model=WorkOrderItemResponse)
@toros_router.post("/api/toros/work-orders/{work_order_id}/parts", response_model=WorkOrderItemResponse)
@toros_router.post("/toros/work-orders/{work_order_id}/parts", response_model=WorkOrderItemResponse)
def add_work_order_item(
    work_order_id: int,
    item_in: WorkOrderItemCreate,
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """İş emrine parça (PART) veya işçilik (LABOR) kalemi ekler (Atomik ACID Transaction)."""
    critical_stock_alert_payload = None
    try:
        wo = (
            db.query(models.WorkOrder)
            .filter(models.WorkOrder.id == work_order_id)
            .with_for_update()
            .first()
        )
        if not wo:
            raise HTTPException(status_code=404, detail="İş emri bulunamadı.")

        if wo.status in ("CLOSED", "CANCELLED"):
            raise HTTPException(status_code=400, detail="Kapanmış veya iptal edilmiş iş emrine kalem eklenemez.")

        qty_dec = to_decimal(item_in.quantity, default="1.00")
        unit_price_dec = to_decimal(item_in.unit_price, default="0.00")
        total_price_dec = to_decimal(qty_dec * unit_price_dec)
        unit_cost_dec = Decimal("0.00")
        stock_deducted = False
        spare_part = None
        target_part_id = item_in.spare_part_id if item_in.spare_part_id is not None else item_in.product_id

        if item_in.item_type == WorkOrderItemType.PART:
            if not target_part_id:
                raise HTTPException(status_code=400, detail="Yedek parça için spare_part_id (veya product_id) zorunludur.")
            if qty_dec < Decimal("1.00") or qty_dec != qty_dec.to_integral_value():
                raise HTTPException(
                    status_code=400,
                    detail="Yedek parça miktarı en az 1 ve tam sayı olmalıdır (ondalıklı parça stoktan düşülemez).",
                )
            spare_part = (
                db.query(models.SparePart)
                .filter(
                    models.SparePart.id == target_part_id,
                    models.SparePart.is_deleted == False,
                )
                .with_for_update()
                .first()
            )
            if not spare_part:
                raise HTTPException(status_code=404, detail="Belirtilen yedek parça katalogda bulunamadı.")

            req_qty_int = int(qty_dec)
            if spare_part.stock_quantity < req_qty_int:
                raise HTTPException(
                    status_code=400,
                    detail=f"Yetersiz stok! '{spare_part.name}' için mevcut stok: {spare_part.stock_quantity}, talep edilen: {req_qty_int}",
                )

            unit_cost_dec = to_decimal(spare_part.buy_price)
            if unit_price_dec <= Decimal("0.00") and spare_part.sell_price:
                unit_price_dec = to_decimal(spare_part.sell_price)
                total_price_dec = to_decimal(qty_dec * unit_price_dec)

            old_stock = spare_part.stock_quantity
            spare_part.stock_quantity = old_stock - req_qty_int
            stock_deducted = True
            spare_part.updated_at = get_utc_now()

            db.add(models.AuditLog(
                user_id=current_user.id,
                action="INTERNAL_USAGE",
                entity_name="spare_parts",
                entity_id=spare_part.id,
                details=json.dumps({
                    "work_order_id": wo.id,
                    "work_order_number": wo.order_number,
                    "spare_part_id": spare_part.id,
                    "part_name": spare_part.name,
                    "oem_code": spare_part.oem_code,
                    "quantity": req_qty_int,
                    "unit_cost": float(unit_cost_dec),
                    "unit_price": float(unit_price_dec),
                    "total_price": float(total_price_dec),
                    "old_stock": old_stock,
                    "new_stock": spare_part.stock_quantity,
                    "type": "INTERNAL_USAGE_TOROS",
                }, ensure_ascii=False),
            ))

            if spare_part.stock_quantity <= spare_part.min_stock_alert:
                db.add(models.AuditLog(
                    user_id=current_user.id,
                    action="STOCK_THRESHOLD_ALERT",
                    entity_name="spare_parts",
                    entity_id=spare_part.id,
                    details=f"KRİTİK STOK: '{spare_part.name}' stoğu {spare_part.stock_quantity} adede düştü! (Eşik: {spare_part.min_stock_alert})",
                ))
                critical_stock_alert_payload = (
                    "⚠️ Kritik Stok Uyarısı",
                    f"'{spare_part.name}' parçası kritik eşiğe indi! Kalan: {spare_part.stock_quantity}",
                    {"type": "CRITICAL_STOCK", "part_id": spare_part.id},
                )

        resolved_part_id = target_part_id if item_in.item_type == WorkOrderItemType.PART else None
        item = models.WorkOrderItem(
            work_order_id=wo.id,
            item_type=item_in.item_type.value,
            spare_part_id=resolved_part_id,
            product_id=resolved_part_id,
            description=item_in.description.strip(),
            quantity=qty_dec,
            unit_price=unit_price_dec,
            unit_cost=unit_cost_dec,
            total_price=total_price_dec,
            stock_deducted=stock_deducted,
            created_at=get_utc_now(),
        )
        db.add(item)
        db.flush()

        # Hem gerçek DB oturumu hem mock testler için çift sayımı önleyerek senkronize et
        existing_ids = {existing.id for existing in wo.items if existing.id is not None}
        if item not in wo.items and (item.id is None or item.id not in existing_ids):
            wo.items.append(item)
        recalculate_work_order_totals(wo)
        db.commit()
        db.refresh(item)

        if critical_stock_alert_payload is not None and background_tasks is not None:
            t_title, t_body, t_data = critical_stock_alert_payload
            background_tasks.add_task(send_b2b_push_notification, t_title, t_body, t_data)

        resp = WorkOrderItemResponse.model_validate(item)
        if spare_part:
            resp.oem_code = spare_part.oem_code
            resp.barcode = spare_part.barcode
        return resp

    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail="İş emrine kalem eklenirken atomik işlem hatası oluştu.",
        )


@toros_router.delete("/api/toros/work-orders/{work_order_id}/items/{item_id}")
@toros_router.delete("/toros/work-orders/{work_order_id}/items/{item_id}")
def remove_work_order_item(
    work_order_id: int,
    item_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """İş emrinden kalem siler; PART ise stoğu On-Par'a iade eder."""
    wo = db.query(models.WorkOrder).filter(models.WorkOrder.id == work_order_id).with_for_update().first()
    if not wo:
        raise HTTPException(status_code=404, detail="İş emri bulunamadı.")
    if wo.status in ("CLOSED", "CANCELLED"):
        raise HTTPException(status_code=400, detail="Kapanmış iş emrinden kalem silinemez.")

    item = (
        db.query(models.WorkOrderItem)
        .filter(models.WorkOrderItem.id == item_id, models.WorkOrderItem.work_order_id == wo.id)
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="Kalem bulunamadı.")

    ref_part_id = item.spare_part_id or item.product_id
    if item.item_type == "PART" and item.stock_deducted and ref_part_id:
        part = db.query(models.SparePart).filter(models.SparePart.id == ref_part_id).with_for_update().first()
        if part:
            old_stock = part.stock_quantity
            part.stock_quantity = int(round(float(part.stock_quantity) + float(item.quantity or 0)))
            part.updated_at = get_utc_now()
            db.add(models.AuditLog(
                user_id=current_user.id,
                action="INTERNAL_USAGE_REVERTED",
                entity_name="spare_parts",
                entity_id=part.id,
                details=f"İş Emri #{wo.order_number} kalemi silindi. {item.quantity} adet stok geri yüklendi ({old_stock} -> {part.stock_quantity}).",
            ))

    # Bu kaleme bağlı TOROS_VIRMAN satış defteri kaydı varsa (iş emri daha önce kapatılıp
    # yeniden açıldıysa) arşivle: stok iade edildiği için satış defterinde "hayalet" satış kalmasın.
    voided_sales = _void_virman_sales_for_items(db, wo, [item.id], current_user.id, "Kalem silindi")

    db.delete(item)
    db.flush()

    db.refresh(wo)
    recalculate_work_order_totals(wo)
    # Tahsilat yapılmışsa bekleyen virmanları yeni parça tutarına göre uzlaştır (idempotent)
    if to_decimal(wo.paid_amount) > Decimal("0.00"):
        _reconcile_work_order_intercompany_and_sales(
            db, wo, wo.last_payment_method or "Nakit", current_user.id, get_utc_now()
        )
    db.commit()
    return {
        "status": "success",
        "message": "Kalem başarıyla silindi ve stok senkronize edildi.",
        "voided_virman_sales": voided_sales,
    }


def _void_virman_sales_for_items(
    db: Session,
    wo: models.WorkOrder,
    item_ids: List[int],
    user_id: Optional[int],
    reason: str,
) -> int:
    """Verilen iş emri kalemlerine bağlı TOROS_VIRMAN satış kayıtlarını soft-delete eder.

    Stok/kasa oynatmaz (TOROS_VIRMAN kaydı zaten stok ve kasa hareketi üretmez).
    """
    if not item_ids:
        return 0
    rows = (
        db.query(models.SaleRecord)
        .filter(
            models.SaleRecord.work_order_id == wo.id,
            models.SaleRecord.work_order_item_id.in_(item_ids),
            models.SaleRecord.sale_type == "TOROS_VIRMAN",
            models.SaleRecord.is_deleted == False,
        )
        .with_for_update()
        .all()
    )
    now = get_utc_now()
    for s in rows:
        s.is_deleted = True
        s.deleted_at = now
        db.add(models.AuditLog(
            user_id=user_id,
            action="TOROS_VIRMAN_SALE_VOIDED",
            entity_name="sale_records",
            entity_id=s.id,
            details=f"İş Emri #{wo.order_number} TOROS_VIRMAN satışı arşivlendi ({reason}).",
            created_at=now,
        ))
    return len(rows)


@toros_router.put("/api/toros/work-orders/{work_order_id}", response_model=WorkOrderDetailResponse)
@toros_router.put("/api/toros/work-orders/{work_order_id}/", response_model=WorkOrderDetailResponse)
@toros_router.put("/toros/work-orders/{work_order_id}", response_model=WorkOrderDetailResponse)
@toros_router.put("/toros/work-orders/{work_order_id}/", response_model=WorkOrderDetailResponse)
@toros_router.patch("/api/toros/work-orders/{work_order_id}", response_model=WorkOrderDetailResponse)
@toros_router.patch("/toros/work-orders/{work_order_id}", response_model=WorkOrderDetailResponse)
def update_work_order_details(
    work_order_id: int,
    upd: WorkOrderUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """İş emri / servis geçmişi kaydını düzenler (şikayet, teşhis, KM, teslim eden, tahmini teslim...).

    Finansal alanlar (kalem, iskonto, tahsilat) burada değişmez; kasa/stok etkilenmez.
    Kapanmış (CLOSED) servis kaydını yalnız Yönetici/Patron düzenleyebilir.
    """
    wo = (
        db.query(models.WorkOrder)
        .filter(models.WorkOrder.id == work_order_id)
        .with_for_update()
        .first()
    )
    if not wo:
        raise HTTPException(status_code=404, detail="İş emri bulunamadı.")
    is_admin = is_manager_or_owner(current_user)
    if wo.status == "CANCELLED":
        raise HTTPException(status_code=400, detail="İptal edilmiş iş emri düzenlenemez.")
    if wo.status == "CLOSED" and not is_admin:
        raise HTTPException(
            status_code=403,
            detail="Teslim edilmiş servis kaydını yalnızca Yönetici/Patron düzenleyebilir.",
        )

    data = upd.model_dump(exclude_unset=True)
    changed: List[str] = []

    def _set_text(field: str, attr: Optional[str] = None):
        if field in data:
            raw = data[field]
            val = raw.strip() if isinstance(raw, str) else raw
            setattr(wo, attr or field, val if val not in ("",) else None)
            changed.append(field)

    _set_text("complaint")
    if "complaint" in data:
        wo.complaints = wo.complaint
    for f in (
        "diagnosis",
        "intake_notes",
        "fuel_level",
        "delivered_by_name",
        "delivered_by_phone",
        "guest_customer_name",
        "guest_customer_phone",
        "service_type",
    ):
        _set_text(f)

    if "mileage_in" in data:
        wo.mileage_in = data["mileage_in"]
        changed.append("mileage_in")
        if wo.vehicle and data["mileage_in"] and data["mileage_in"] > (wo.vehicle.last_km or 0):
            wo.vehicle.last_km = data["mileage_in"]
    if "priority" in data and data["priority"]:
        prio = data["priority"].strip().upper()
        if prio in ("NORMAL", "URGENT"):
            wo.priority = prio
            changed.append("priority")
    if "estimated_delivery_at" in data:
        wo.estimated_delivery_at = data["estimated_delivery_at"]
        changed.append("estimated_delivery_at")
    if "estimated_cost" in data:
        wo.estimated_cost = (
            to_decimal(data["estimated_cost"]) if data["estimated_cost"] is not None else None
        )
        changed.append("estimated_cost")
    if "assigned_mechanic_id" in data and data["assigned_mechanic_id"] is not None:
        mech = db.query(models.User).filter(models.User.id == data["assigned_mechanic_id"]).first()
        if not mech:
            raise HTTPException(status_code=404, detail="Atanmak istenen usta bulunamadı.")
        wo.assigned_mechanic_id = mech.id
        changed.append("assigned_mechanic_id")
    if "created_at" in data and data["created_at"] is not None:
        if not is_admin:
            raise HTTPException(
                status_code=403, detail="Servis giriş tarihini yalnızca Yönetici/Patron düzeltebilir."
            )
        wo.created_at = data["created_at"]
        changed.append("created_at")
    if "next_service_km" in data:
        wo.next_service_km = data["next_service_km"]
        changed.append("next_service_km")

    now_upd = get_utc_now()
    outstanding_on_acc = (
        max(Decimal("0.00"), to_decimal(to_decimal(wo.grand_total) - to_decimal(wo.paid_amount)))
        if wo.payment_status == "ON_ACCOUNT"
        else Decimal("0.00")
    )
    # Müşteri değiştir / kaldır (açık hesap borcu yeni müşteriye tutarlı taşınır)
    if data.get("clear_customer"):
        if outstanding_on_acc > Decimal("0.00"):
            raise HTTPException(
                status_code=400,
                detail="Açık hesaba yazılmış iş emrinden müşteri kaldırılamaz; önce başka bir müşteriye devredin.",
            )
        wo.toros_customer_id = None
        wo.customer_id = None
        changed.append("customer_cleared")
    elif data.get("toros_customer_id") is not None and data["toros_customer_id"] != wo.toros_customer_id:
        new_tc = (
            db.query(models.TorosCustomer)
            .filter(
                models.TorosCustomer.id == data["toros_customer_id"],
                models.TorosCustomer.is_deleted == False,
            )
            .with_for_update()
            .first()
        )
        if not new_tc:
            raise HTTPException(status_code=404, detail="Seçilen Toros servis müşterisi bulunamadı.")
        old_tc = None
        if wo.toros_customer_id:
            old_tc = (
                db.query(models.TorosCustomer)
                .filter(models.TorosCustomer.id == wo.toros_customer_id)
                .with_for_update()
                .first()
            )
        if outstanding_on_acc > Decimal("0.00"):
            if old_tc is not None:
                old_tc.balance = to_decimal(to_decimal(old_tc.balance) - outstanding_on_acc)
                db.add(models.TorosCustomerTransaction(
                    toros_customer_id=old_tc.id, work_order_id=wo.id, transaction_type="IADE",
                    amount=outstanding_on_acc, payment_method="Müşteri Devri",
                    description=f"İş Emri #{wo.order_number} açık hesabı {new_tc.full_name} carisine devredildi",
                    user_id=current_user.id, created_at=now_upd,
                ))
            new_tc.balance = to_decimal(to_decimal(new_tc.balance) + outstanding_on_acc)
            db.add(models.TorosCustomerTransaction(
                toros_customer_id=new_tc.id, work_order_id=wo.id, transaction_type="BORCLANDIRMA",
                amount=outstanding_on_acc, payment_method="Açık Hesap",
                target_register="CARI_ACIK_HESAP",
                description=f"İş Emri #{wo.order_number} açık hesabı devralındı",
                user_id=current_user.id, created_at=now_upd,
            ))
        wo.toros_customer_id = new_tc.id
        wo.customer_id = new_tc.linked_onpar_customer_id
        wo.guest_customer_name = None
        wo.guest_customer_phone = None
        changed.append("toros_customer_id")
    # Araç / plaka değiştir
    if data.get("plate"):
        new_plate = format_plate(data["plate"])
        cur_plate = wo.vehicle_plate or (wo.vehicle.plate if wo.vehicle else None)
        if new_plate and new_plate != cur_plate:
            veh = (
                db.query(models.TorosVehicle)
                .execution_options(include_deleted=True)
                .filter(models.TorosVehicle.plate == new_plate)
                .first()
            )
            if veh is None:
                veh = models.TorosVehicle(
                    plate=new_plate,
                    toros_customer_id=wo.toros_customer_id,
                    brand="Belirtilmemiş",
                    model="Belirtilmemiş",
                    last_km=wo.mileage_in or 0,
                    created_at=now_upd,
                    updated_at=now_upd,
                )
                db.add(veh)
                db.flush()
            elif veh.is_deleted:
                veh.is_deleted = False
                veh.deleted_at = None
            wo.vehicle_id = veh.id
            wo.vehicle_plate = new_plate
            changed.append(f"plate:{cur_plate}->{new_plate}")

    if not changed:
        return _enrich_work_order(wo, include_items=True)

    now = get_utc_now()
    wo.updated_at = now
    db.add(models.AuditLog(
        user_id=current_user.id,
        action="WORK_ORDER_UPDATED",
        entity_name="work_orders",
        entity_id=wo.id,
        details=f"İş Emri #{wo.order_number} düzenlendi: {', '.join(changed)}",
        created_at=now,
    ))
    db.commit()
    db.refresh(wo)
    return _enrich_work_order(wo, include_items=True)


def _reverse_work_order_payments(
    db: Session,
    wo: models.WorkOrder,
    user_id: Optional[int],
    now: datetime,
    reason: str,
) -> dict:
    """İş emrinin tüm tahsilat/cari etkisini ters kayıtla geri alır (tek transaction içinde çağrılır).

    - Her kasanın bu iş emrinden NET tuttuğu tutar (tahsilat ± mahsuplaşmış virman) OUT ile iade edilir.
    - Bekleyen virmanlar iptal edilir.
    - Açık hesaba yazılmış kalan, Toros müşteri carisinden IADE ile düşülür.
    """
    paid = to_decimal(wo.paid_amount)
    onpar_paid = to_decimal(wo.onpar_kasa_paid_amount)
    toros_paid = to_decimal(wo.toros_kasa_paid_amount)
    if to_decimal(toros_paid + onpar_paid) < paid:
        toros_paid = to_decimal(paid - onpar_paid)  # eski kayıtlar: kasa ayrımı yoksa TOROS_KASA

    ic_txs = (
        db.query(models.Intercompany_Transaction)
        .filter(
            models.Intercompany_Transaction.work_order_id == wo.id,
            models.Intercompany_Transaction.status != "CANCELLED",
        )
        .with_for_update()
        .all()
    )
    settled_t2o = sum(
        (to_decimal(t.amount) for t in ic_txs
         if t.status == "SETTLED" and t.source_company == "TOROS" and t.target_company == "ONPAR"),
        Decimal("0.00"),
    )
    settled_o2t = sum(
        (to_decimal(t.amount) for t in ic_txs
         if t.status == "SETTLED" and t.source_company == "ONPAR" and t.target_company == "TOROS"),
        Decimal("0.00"),
    )
    for t in ic_txs:
        if t.status == "PENDING_SETTLEMENT":
            t.status = "CANCELLED"
            t.updated_at = now

    refunds = {
        "TOROS_KASA": to_decimal(toros_paid - settled_t2o + settled_o2t),
        "ONPAR_KASA": to_decimal(onpar_paid + settled_t2o - settled_o2t),
    }
    for kasa_name in sorted(refunds.keys()):
        amt = refunds[kasa_name]
        if amt == Decimal("0.00"):
            continue
        kasa = get_or_create_kasa(db, kasa_name, for_update=True)
        kasa.balance = to_decimal(to_decimal(kasa.balance) - amt)
        kasa.updated_at = now
        record_cash_transaction(
            db,
            kasa=kasa,
            direction="OUT" if amt > Decimal("0.00") else "IN",
            amount=abs(amt),
            transaction_type="WORK_ORDER_PAYMENT_REVERSAL",
            payment_method=wo.last_payment_method or "Nakit",
            reference_type="work_order",
            reference_id=wo.id,
            description=f"İş Emri #{wo.order_number} tahsilatı ters kayıtla iptal edildi ({reason})",
            user_id=user_id,
            created_at=now,
        )

    on_account_reversed = Decimal("0.00")
    if wo.payment_status == "ON_ACCOUNT" and wo.toros_customer_id:
        outstanding = max(
            Decimal("0.00"), to_decimal(to_decimal(wo.grand_total or wo.total_cost) - paid)
        )
        tc = (
            db.query(models.TorosCustomer)
            .filter(models.TorosCustomer.id == wo.toros_customer_id)
            .with_for_update()
            .first()
        )
        if tc is not None and outstanding > Decimal("0.00"):
            tc.balance = to_decimal(to_decimal(tc.balance) - outstanding)
            tc.updated_at = now
            on_account_reversed = outstanding
            db.add(models.TorosCustomerTransaction(
                toros_customer_id=tc.id,
                work_order_id=wo.id,
                transaction_type="IADE",
                amount=outstanding,
                payment_method="Ters Kayıt",
                target_register="CARI_ACIK_HESAP",
                description=f"İş Emri #{wo.order_number} açık hesap borcu ters kayıtla iptal edildi ({reason})",
                user_id=user_id,
                created_at=now,
            ))

    wo.paid_amount = Decimal("0.00")
    wo.toros_kasa_paid_amount = Decimal("0.00")
    wo.onpar_kasa_paid_amount = Decimal("0.00")
    wo.payment_status = "UNPAID"
    return {
        "toros_kasa_refund": float(refunds["TOROS_KASA"]),
        "onpar_kasa_refund": float(refunds["ONPAR_KASA"]),
        "on_account_reversed": float(on_account_reversed),
    }


@toros_router.delete("/api/toros/work-orders/{work_order_id}")
@toros_router.delete("/api/toros/work-orders/{work_order_id}/")
@toros_router.delete("/toros/work-orders/{work_order_id}")
@toros_router.delete("/toros/work-orders/{work_order_id}/")
def delete_work_order(
    work_order_id: int,
    reverse_payments: bool = Query(
        False,
        description="True ise tahsilat/kasa/cari hareketleri ters kayıtla iptal edilip iş emri arşivlenir.",
    ),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """İş emrini arşivler (soft delete, yalnız Patron/Yönetici). Açık, işlemde veya teslim edilmiş olabilir.

    - Stoktan düşülmüş PART kalemleri OnPar stoğuna tek transaction'da iade edilir.
    - Tahsilat/açık hesap varsa `reverse_payments=true` olmadan silinmez (400); onaylanırsa kasa ve
      cari bakiye ters kayıtla geri alınır.
    - TOROS_VIRMAN satış kayıtları arşivlenir, bekleyen virmanlar iptal edilir. Audit Log yazılır.
    - Kayıt Arşiv ekranından geri yüklenebilir.
    """
    wo = (
        db.query(models.WorkOrder)
        .filter(models.WorkOrder.id == work_order_id)
        .with_for_update()
        .first()
    )
    if not wo:
        raise HTTPException(status_code=404, detail="İş emri bulunamadı.")
    has_money = to_decimal(wo.paid_amount) > Decimal("0.00") or wo.payment_status == "ON_ACCOUNT"
    settled = (
        db.query(models.Intercompany_Transaction)
        .filter(
            models.Intercompany_Transaction.work_order_id == wo.id,
            models.Intercompany_Transaction.status == "SETTLED",
        )
        .count()
    )
    if (has_money or settled) and not reverse_payments:
        raise HTTPException(
            status_code=400,
            detail=(
                "Tahsilat alınmış veya açık hesaba aktarılmış iş emri silinemez. "
                "Kasa ve cari bakiyeyi geri almak için 'Tahsilatı da Ters Kayıtla İptal Et ve Sil' "
                "seçeneğini kullanın (reverse_payments=true)."
            ),
        )

    now = get_utc_now()
    reversal = None
    if has_money or settled:
        reversal = _reverse_work_order_payments(db, wo, current_user.id, now, "İş emri silindi")

    restored = 0
    deducted = sorted(
        [
            it
            for it in (wo.items or [])
            if it.item_type == "PART" and it.stock_deducted and (it.spare_part_id or it.product_id)
        ],
        key=lambda it: it.spare_part_id or it.product_id or 0,
    )
    for it in deducted:
        ref_pid = it.spare_part_id or it.product_id
        part = (
            db.query(models.SparePart)
            .filter(models.SparePart.id == ref_pid)
            .with_for_update()
            .first()
        )
        if part:
            qty = int(to_decimal(it.quantity))
            old_stock = part.stock_quantity
            part.stock_quantity = old_stock + qty
            part.updated_at = now
            restored += qty
            db.add(models.AuditLog(
                user_id=current_user.id,
                action="INTERNAL_USAGE_REVERTED",
                entity_name="spare_parts",
                entity_id=part.id,
                details=(
                    f"İş Emri #{wo.order_number} SİLİNDİ. {qty} adet stok OnPar'a iade edildi "
                    f"({old_stock} -> {part.stock_quantity})."
                ),
                created_at=now,
            ))
        it.stock_deducted = False

    item_ids = [it.id for it in (wo.items or [])]
    voided = _void_virman_sales_for_items(db, wo, item_ids, current_user.id, "İş emri silindi")
    for s in (
        db.query(models.SaleRecord)
        .filter(
            models.SaleRecord.work_order_id == wo.id,
            models.SaleRecord.sale_type == "TOROS_VIRMAN",
            models.SaleRecord.is_deleted == False,
        )
        .all()
    ):
        s.is_deleted = True
        s.deleted_at = now
        voided += 1

    for vtx in (
        db.query(models.Intercompany_Transaction)
        .filter(
            models.Intercompany_Transaction.work_order_id == wo.id,
            models.Intercompany_Transaction.status == "PENDING_SETTLEMENT",
        )
        .with_for_update()
        .all()
    ):
        vtx.status = "CANCELLED"
        vtx.updated_at = now

    order_number = wo.order_number
    plate = wo.vehicle_plate
    wo.is_deleted = True
    wo.deleted_at = now
    wo.deleted_by_user_id = current_user.id
    wo.updated_at = now
    db.add(models.AuditLog(
        user_id=current_user.id,
        action="WORK_ORDER_DELETED",
        entity_name="work_orders",
        entity_id=wo.id,
        details=json.dumps({
            "order_number": order_number,
            "plate": plate,
            "status": wo.status,
            "grand_total": str(to_decimal(wo.grand_total)),
            "restored_stock_units": restored,
            "voided_virman_sales": voided,
            "payment_reversal": reversal,
        }, ensure_ascii=False),
        created_at=now,
    ))
    db.commit()
    return {
        "status": "success",
        "message": f"İş Emri #{order_number} silindi (arşivlendi).",
        "restored_stock_units": restored,
        "voided_virman_sales": voided,
        "payment_reversal": reversal,
    }


@toros_router.put("/api/toros/work-orders/{work_order_id}/items/{item_id}", response_model=WorkOrderDetailResponse)
@toros_router.put("/toros/work-orders/{work_order_id}/items/{item_id}", response_model=WorkOrderDetailResponse)
@toros_router.patch("/api/toros/work-orders/{work_order_id}/items/{item_id}", response_model=WorkOrderDetailResponse)
@toros_router.patch("/toros/work-orders/{work_order_id}/items/{item_id}", response_model=WorkOrderDetailResponse)
def update_work_order_item(
    work_order_id: int,
    item_id: int,
    upd: WorkOrderItemUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Kalem bazlı özel fiyat / adet / satır indirimi (% veya ₺). Katalog fiyatı DEĞİŞMEZ.

    Kapanmış veya tahsilatı alınmış iş emrinde yalnız Patron/Yönetici düzenleyebilir; tutar farkı
    kasa/cari ile otomatik senkronize edilir.
    """
    wo = db.query(models.WorkOrder).filter(models.WorkOrder.id == work_order_id).with_for_update().first()
    if not wo:
        raise HTTPException(status_code=404, detail="İş emri bulunamadı.")
    if wo.status == "CANCELLED":
        raise HTTPException(status_code=400, detail="İptal edilmiş iş emri düzenlenemez.")
    manager = is_manager_or_owner(current_user)
    locked = wo.status == "CLOSED" or to_decimal(wo.paid_amount) > Decimal("0.00") or wo.payment_status == "ON_ACCOUNT"
    if locked and not manager:
        raise HTTPException(
            status_code=403,
            detail="Teslim edilmiş veya tahsilatı alınmış iş emrinde fiyatı yalnızca Patron/Yönetici düzeltebilir.",
        )
    item = (
        db.query(models.WorkOrderItem)
        .filter(models.WorkOrderItem.id == item_id, models.WorkOrderItem.work_order_id == wo.id)
        .with_for_update()
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="Kalem bulunamadı.")

    now = get_utc_now()
    old_grand = to_decimal(wo.grand_total)
    old_total = to_decimal(item.total_price)
    old_unit = to_decimal(item.unit_price)
    new_qty = to_decimal(upd.quantity, "1.00") if upd.quantity is not None else to_decimal(item.quantity, "1.00")
    if item.item_type == "PART" and upd.quantity is not None:
        if new_qty < Decimal("1.00") or new_qty != new_qty.to_integral_value():
            raise HTTPException(status_code=400, detail="Yedek parça miktarı en az 1 ve tam sayı olmalıdır.")
        old_qty_int = int(to_decimal(item.quantity))
        diff_qty = int(new_qty) - old_qty_int
        ref_pid = item.spare_part_id or item.product_id
        if diff_qty != 0 and item.stock_deducted and ref_pid:
            part = db.query(models.SparePart).filter(models.SparePart.id == ref_pid).with_for_update().first()
            if part is not None:
                if diff_qty > 0 and part.stock_quantity < diff_qty:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Yetersiz stok! '{part.name}' için mevcut stok: {part.stock_quantity}",
                    )
                part.stock_quantity = part.stock_quantity - diff_qty
                part.updated_at = now
    unit = to_decimal(upd.unit_price) if upd.unit_price is not None else old_unit
    try:
        gross, disc, net = compute_line_total(unit, new_qty, upd.discount_mode, upd.discount_value)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    if disc > Decimal("0.00") and new_qty > Decimal("0.00"):
        unit = to_decimal(net / new_qty)
        net = to_decimal(unit * new_qty)
    if item.item_type == "PART" and item.unit_cost is not None:
        enforce_discount_policy(
            db, current_user,
            gross=to_decimal(to_decimal(item.spare_part.sell_price if item.spare_part else old_unit) * new_qty),
            net=net,
            cost=to_decimal(to_decimal(item.unit_cost) * new_qty),
            allow_below_cost=bool(upd.allow_below_cost),
        )
    if upd.description is not None and upd.description.strip():
        item.description = upd.description.strip()
    item.quantity = new_qty
    item.unit_price = unit
    item.total_price = net
    db.flush()
    db.refresh(wo)
    recalculate_work_order_totals(wo)
    sync_info = _sync_work_order_money_after_total_change(db, wo, old_grand, current_user.id, now)
    db.add(models.AuditLog(
        user_id=current_user.id,
        action="WORK_ORDER_ITEM_PRICE_CHANGED",
        entity_name="work_order_items",
        entity_id=item.id,
        details=json.dumps({
            "work_order": wo.order_number,
            "item": item.description,
            "old_unit_price": str(old_unit),
            "new_unit_price": str(unit),
            "old_total": str(old_total),
            "new_total": str(net),
            "old_grand_total": str(old_grand),
            "new_grand_total": str(to_decimal(wo.grand_total)),
            "sync": sync_info,
        }, ensure_ascii=False),
        created_at=now,
    ))
    db.commit()
    db.refresh(wo)
    return _enrich_work_order(wo, include_items=True)


def _sync_work_order_money_after_total_change(
    db: Session,
    wo: models.WorkOrder,
    old_grand: Decimal,
    user_id: Optional[int],
    now: datetime,
) -> dict:
    """Genel toplam değiştikten sonra kasa/cari bakiyeyi tutarlı hale getirir.

    - Açık hesap (ON_ACCOUNT): toplam farkı Toros müşteri carisine yansıtılır.
    - Tahsil edilen tutar yeni toplamı aşıyorsa fazlası son tahsilat kasasından iade edilir (OUT).
    - Yeni toplam tahsilatı aşıyorsa durum PARTIAL olur (kalan tahsil edilir).
    """
    new_grand = to_decimal(wo.grand_total)
    diff = to_decimal(new_grand - to_decimal(old_grand))
    info = {"diff": str(diff), "cari_delta": "0.00", "kasa_refund": "0.00"}
    if diff == Decimal("0.00"):
        return info
    paid = to_decimal(wo.paid_amount)
    if wo.payment_status == "ON_ACCOUNT" and wo.toros_customer_id:
        tc = db.query(models.TorosCustomer).filter(models.TorosCustomer.id == wo.toros_customer_id).with_for_update().first()
        old_out = max(Decimal("0.00"), to_decimal(to_decimal(old_grand) - paid))
        new_out = max(Decimal("0.00"), to_decimal(new_grand - paid))
        cari_delta = to_decimal(new_out - old_out)
        if tc is not None and cari_delta != Decimal("0.00"):
            tc.balance = to_decimal(to_decimal(tc.balance) + cari_delta)
            tc.updated_at = now
            db.add(models.TorosCustomerTransaction(
                toros_customer_id=tc.id,
                work_order_id=wo.id,
                transaction_type="BORCLANDIRMA" if cari_delta > 0 else "IADE",
                amount=abs(cari_delta),
                payment_method="Tutar Düzeltme",
                target_register="CARI_ACIK_HESAP",
                description=f"İş Emri #{wo.order_number} tutar düzeltmesi: {to_decimal(old_grand)} -> {new_grand} TL",
                user_id=user_id,
                created_at=now,
            ))
            info["cari_delta"] = str(cari_delta)
        if new_out <= Decimal("0.00") and paid >= new_grand:
            wo.payment_status = "PAID"
    if paid > new_grand:
        refund = to_decimal(paid - new_grand)
        reg = wo.last_payment_register if wo.last_payment_register in ("TOROS_KASA", "ONPAR_KASA") else "TOROS_KASA"
        kasa = get_or_create_kasa(db, reg, for_update=True)
        kasa.balance = to_decimal(to_decimal(kasa.balance) - refund)
        kasa.updated_at = now
        record_cash_transaction(
            db, kasa=kasa, direction="OUT", amount=refund,
            transaction_type="WORK_ORDER_PRICE_ADJUST_REFUND",
            payment_method=wo.last_payment_method or "Nakit",
            reference_type="work_order", reference_id=wo.id,
            description=f"İş Emri #{wo.order_number} tutar düzeltmesi fazla tahsilat iadesi",
            user_id=user_id, created_at=now,
        )
        wo.paid_amount = new_grand
        if reg == "ONPAR_KASA":
            wo.onpar_kasa_paid_amount = max(Decimal("0.00"), to_decimal(to_decimal(wo.onpar_kasa_paid_amount) - refund))
        else:
            wo.toros_kasa_paid_amount = max(Decimal("0.00"), to_decimal(to_decimal(wo.toros_kasa_paid_amount) - refund))
        if wo.payment_status != "ON_ACCOUNT":
            wo.payment_status = "PAID"
        info["kasa_refund"] = str(refund)
    if paid > Decimal("0.00") or wo.status == "CLOSED":
        _reconcile_work_order_intercompany_and_sales(
            db, wo, wo.last_payment_method or "Nakit", user_id, now
        )
    return info


@toros_router.put("/api/toros/work-orders/{work_order_id}/pricing", response_model=WorkOrderDetailResponse)
@toros_router.put("/toros/work-orders/{work_order_id}/pricing", response_model=WorkOrderDetailResponse)
@toros_router.post("/api/toros/work-orders/{work_order_id}/pricing", response_model=WorkOrderDetailResponse)
@toros_router.post("/toros/work-orders/{work_order_id}/pricing", response_model=WorkOrderDetailResponse)
def update_work_order_pricing(
    work_order_id: int,
    upd: WorkOrderPricingUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """3 Modlu Genel İndirim & Bakiye Düzeltme (Mod A %, Mod B ₺, Mod C Anlaşılan Son Tutar).

    Mod C'de aradaki fark otomatik `discount_amount` olarak kaydedilir; son tutar ara toplamdan
    büyükse fark negatif iskonto (ek ücret) olarak tutarlı işlenir. Teslim edilmiş/tahsil edilmiş
    iş emrinde yalnız Patron/Yönetici; kasa ve cari farkı otomatik senkronize edilir.
    """
    wo = db.query(models.WorkOrder).filter(models.WorkOrder.id == work_order_id).with_for_update().first()
    if not wo:
        raise HTTPException(status_code=404, detail="İş emri bulunamadı.")
    if wo.status == "CANCELLED":
        raise HTTPException(status_code=400, detail="İptal edilmiş iş emri düzenlenemez.")
    manager = is_manager_or_owner(current_user)
    locked = wo.status == "CLOSED" or to_decimal(wo.paid_amount) > Decimal("0.00") or wo.payment_status == "ON_ACCOUNT"
    if locked and not manager:
        raise HTTPException(
            status_code=403,
            detail="Teslim edilmiş veya tahsilatı alınmış iş emrinde tutarı yalnızca Patron/Yönetici düzeltebilir.",
        )
    subtotal = to_decimal(
        sum((to_decimal(i.total_price) for i in (wo.items or [])), Decimal("0.00"))
    )
    try:
        new_discount = compute_discount(subtotal, upd.mode, upd.value)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    new_net = to_decimal(subtotal - new_discount)
    enforce_discount_policy(
        db, current_user, gross=subtotal, net=new_net, cost=_work_order_cost(wo),
        allow_below_cost=bool(upd.allow_below_cost),
    )
    now = get_utc_now()
    old_grand = to_decimal(wo.grand_total)
    old_discount = to_decimal(wo.discount_amount)
    wo.discount_amount = new_discount
    recalculate_work_order_totals(wo)
    sync_info = _sync_work_order_money_after_total_change(db, wo, old_grand, current_user.id, now)
    db.add(models.AuditLog(
        user_id=current_user.id,
        action="WORK_ORDER_PRICING_ADJUSTED",
        entity_name="work_orders",
        entity_id=wo.id,
        details=json.dumps({
            "order_number": wo.order_number,
            "mode": upd.mode,
            "value": str(to_decimal(upd.value)),
            "subtotal": str(subtotal),
            "old_discount": str(old_discount),
            "new_discount": str(new_discount),
            "old_grand_total": str(old_grand),
            "new_grand_total": str(to_decimal(wo.grand_total)),
            "note": (upd.note or "").strip() or None,
            "sync": sync_info,
        }, ensure_ascii=False),
        created_at=now,
    ))
    db.commit()
    db.refresh(wo)
    return _enrich_work_order(wo, include_items=True)


# ==============================================================================
# 4. DURUM GÜNCELLEME, BAĞIMSIZ TOROS TAHSİLATI VE PDF SERVİSİ
# ==============================================================================

@toros_router.put("/api/toros/work-orders/{work_order_id}/status", response_model=WorkOrderDetailResponse)
@toros_router.put("/toros/work-orders/{work_order_id}/status", response_model=WorkOrderDetailResponse)
@toros_router.patch("/api/toros/work-orders/{work_order_id}/status", response_model=WorkOrderDetailResponse)
@toros_router.patch("/toros/work-orders/{work_order_id}/status", response_model=WorkOrderDetailResponse)
def update_work_order_status(
    work_order_id: int,
    status_in: WorkOrderStatusUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """İş emri durumunu, teşhis notunu, iskontosunu, önceliğini veya sorumlu ustasını günceller."""
    wo = (
        db.query(models.WorkOrder)
        .filter(models.WorkOrder.id == work_order_id)
        .with_for_update()
        .first()
    )
    if not wo:
        raise HTTPException(status_code=404, detail="İş emri bulunamadı.")

    old_status = wo.status
    new_status = status_in.status.value
    now = get_utc_now()
    is_admin = is_manager_or_owner(current_user)

    if old_status == "CANCELLED" and new_status != "CANCELLED":
        raise HTTPException(
            status_code=400,
            detail="İptal edilmiş bir iş emri tekrar açılamaz. Lütfen yeni iş emri oluşturun.",
        )
    if old_status == "CLOSED" and new_status != "CLOSED" and not is_admin:
        raise HTTPException(
            status_code=403,
            detail="Kapanmış bir iş emrinin durumunu yalnızca Yönetici/Patron değiştirebilir.",
        )

    if new_status == "CANCELLED" and old_status != "CANCELLED":
        if to_decimal(wo.paid_amount) > Decimal("0.00") or wo.payment_status == "ON_ACCOUNT":
            raise HTTPException(
                status_code=400,
                detail="Tahsilat yapılmış veya açık hesaba aktarılmış iş emri doğrudan iptal edilemez.",
            )
        # OnPar stoklarını atomik olarak iade et (deadlock önlemek için part_id sıralı kilit)
        deducted_part_items = sorted(
            [
                it
                for it in (wo.items or [])
                if it.item_type == "PART" and it.stock_deducted and (it.spare_part_id or it.product_id)
            ],
            key=lambda it: it.spare_part_id or it.product_id or 0,
        )
        for it in deducted_part_items:
            ref_pid = it.spare_part_id or it.product_id
            part = (
                db.query(models.SparePart)
                .filter(models.SparePart.id == ref_pid)
                .with_for_update()
                .first()
            )
            if part:
                old_stock = part.stock_quantity
                restore_qty = int(to_decimal(it.quantity))
                part.stock_quantity = old_stock + restore_qty
                part.updated_at = now
                db.add(
                    models.AuditLog(
                        user_id=current_user.id,
                        action="INTERNAL_USAGE_REVERTED",
                        entity_name="spare_parts",
                        entity_id=part.id,
                        details=(
                            f"İş Emri #{wo.order_number} İPTAL edildi. "
                            f"{restore_qty} adet stok OnPar'a iade edildi ({old_stock} -> {part.stock_quantity})."
                        ),
                        created_at=now,
                    )
                )
            it.stock_deducted = False

        # Varsa bekleyen iç kullanım veya ters virmanları iptal et
        pending_virmans = (
            db.query(models.Intercompany_Transaction)
            .filter(
                models.Intercompany_Transaction.work_order_id == wo.id,
                models.Intercompany_Transaction.transaction_type.in_(
                    ["INTERNAL_PARTS_USAGE_VIRMAN", "REVERSE_TOROS_COLLECTION_VIRMAN"]
                ),
                models.Intercompany_Transaction.status == "PENDING_SETTLEMENT",
            )
            .with_for_update()
            .all()
        )
        for vtx in pending_virmans:
            vtx.status = "CANCELLED"
            vtx.updated_at = now

    wo.status = new_status
    if status_in.diagnosis is not None:
        wo.diagnosis = status_in.diagnosis.strip()
    if status_in.assigned_mechanic_id is not None:
        mech = db.query(models.User).filter(models.User.id == status_in.assigned_mechanic_id).first()
        if not mech:
            raise HTTPException(status_code=404, detail="Atanmak istenen usta bulunamadı.")
        wo.assigned_mechanic_id = status_in.assigned_mechanic_id
    if status_in.priority is not None and status_in.priority.strip().upper() in ("NORMAL", "URGENT"):
        wo.priority = status_in.priority.strip().upper()
    if status_in.discount_amount is not None:
        if old_status == "CLOSED" or wo.payment_status in ("PAID", "ON_ACCOUNT"):
            raise HTTPException(
                status_code=400,
                detail="Ödemesi alınmış veya kapanmış iş emrinde iskonto değiştirilemez.",
            )
        new_discount = to_decimal(status_in.discount_amount)
        if new_discount != to_decimal(wo.discount_amount):
            items_total = to_decimal(
                sum((to_decimal(i.total_price) for i in (wo.items or [])), Decimal("0.00"))
            )
            enforce_discount_policy(
                db, current_user, gross=items_total, net=to_decimal(items_total - new_discount),
                cost=_work_order_cost(wo), allow_below_cost=True,
            )
        wo.discount_amount = new_discount
        recalculate_work_order_totals(wo)

    if new_status == "CLOSED" and old_status != "CLOSED":
        wo.closed_at = now
        wo.closed_by_user_id = current_user.id
        _reconcile_work_order_intercompany_and_sales(
            db, wo, wo.last_payment_method or "Nakit", current_user.id, now
        )

    # YANLIŞLIKLA "TESLİM EDİLDİ" GERİ ALMA: Kapanış damgası temizlenir. Kasa, stok, cari ve
    # TOROS_VIRMAN satış kayıtlarına DOKUNULMAZ (tahsilat gerçekten alındı); yeniden kapatıldığında
    # uzlaştırıcı ve satış defteri senkronu idempotent olduğundan hiçbir hareket ikinci kez yazılmaz.
    if old_status == "CLOSED" and new_status != "CLOSED":
        wo.closed_at = None
        wo.closed_by_user_id = None
        db.add(models.AuditLog(
            user_id=current_user.id,
            action="WORK_ORDER_REOPENED",
            entity_name="work_orders",
            entity_id=wo.id,
            details=(
                f"İş Emri #{wo.order_number} teslim durumu geri alındı ({old_status} -> {new_status}). "
                f"Kasa/stok/cari hareketleri korunarak yeniden açıldı."
            ),
            created_at=now,
        ))

    wo.updated_at = now

    db.add(models.AuditLog(
        user_id=current_user.id,
        action="WORK_ORDER_STATUS_CHANGED",
        entity_name="work_orders",
        entity_id=wo.id,
        details=f"İş Emri #{wo.order_number} Durumu Değişti: {old_status} -> {new_status}",
    ))
    db.commit()
    db.refresh(wo)

    return _enrich_work_order(wo, include_items=True)


def _apply_work_order_payment(
    db: Session,
    wo: models.WorkOrder,
    amount,
    payment_method: Optional[str],
    target_register: Optional[str],
    description: Optional[str],
    user_id: Optional[int],
    now: datetime,
):
    """Tek bir tahsilat/açık hesap satırını iş emrine uygular (commit etmez).

    Dönüş: (method, target_reg, amount_dec, is_on_account, tc_new_bal, created_ic_tx)
    """
    amount_dec = to_decimal(amount)
    method = (payment_method or "Nakit").strip()
    is_on_account = method.lower() in ("açık hesap", "acik hesap", "veresiye", "on_account")
    target_reg = "CARI_ACIK_HESAP" if is_on_account else _normalize_target_register(target_register)

    grand = to_decimal(wo.grand_total or wo.total_cost)
    already_paid = to_decimal(wo.paid_amount)
    remaining_before = max(Decimal("0.00"), to_decimal(grand - already_paid))

    if grand > Decimal("0.00") and remaining_before <= Decimal("0.00"):
        raise HTTPException(status_code=400, detail="Bu iş emrinin ödemesi zaten tamamen tahsil edilmiş.")
    if grand > Decimal("0.00") and amount_dec > to_decimal(remaining_before + Decimal("0.01")):
        raise HTTPException(
            status_code=400,
            detail=f"Tahsilat tutarı ({amount_dec} TL) kalan borçtan ({remaining_before} TL) fazla olamaz.",
        )

    tc_new_bal = None
    created_ic_tx: Optional[models.Intercompany_Transaction] = None
    was_on_account = wo.payment_status == "ON_ACCOUNT"

    if is_on_account:
        if was_on_account:
            raise HTTPException(
                status_code=400,
                detail="Bu iş emri zaten Açık Hesap olarak müşterinin carisine işlenmiş.",
            )
        if not wo.toros_customer_id:
            raise HTTPException(
                status_code=400,
                detail="Misafir araçlar için Açık Hesap kapatılamaz. Önce bir Toros Müşterisi bağlayın.",
            )
        tc = (
            db.query(models.TorosCustomer)
            .filter(models.TorosCustomer.id == wo.toros_customer_id)
            .with_for_update()
            .first()
        )
        if not tc:
            raise HTTPException(status_code=404, detail="İlişkili Toros müşterisi bulunamadı.")

        tc.balance = to_decimal(to_decimal(tc.balance) + amount_dec)
        tc.updated_at = now
        tc_new_bal = float(tc.balance)
        wo.payment_status = "ON_ACCOUNT"
        wo.last_payment_method = "Açık Hesap"
        wo.last_payment_register = "CARI_ACIK_HESAP"

        db.add(models.TorosCustomerTransaction(
            toros_customer_id=tc.id,
            work_order_id=wo.id,
            transaction_type="BORCLANDIRMA",
            amount=amount_dec,
            payment_method="Açık Hesap",
            target_register="CARI_ACIK_HESAP",
            description=description or f"İş Emri #{wo.order_number} ({wo.vehicle_plate}) Servis Açık Hesap",
            user_id=user_id,
            created_at=now,
        ))
    else:
        target_kasa = get_or_create_kasa(db, target_reg, for_update=True)
        target_kasa.balance = to_decimal(to_decimal(target_kasa.balance) + amount_dec)
        target_kasa.updated_at = now
        reg_suffix = (
            " (Toros İş Emri Tahsilatı -> OnPar Kasası)"
            if target_reg == "ONPAR_KASA"
            else ""
        )
        record_cash_transaction(
            db,
            kasa=target_kasa,
            direction="IN",
            amount=amount_dec,
            transaction_type="WORK_ORDER_PAYMENT",
            payment_method=method,
            reference_type="work_order",
            reference_id=wo.id,
            description=(
                (description or f"İş Emri #{wo.order_number} ({wo.vehicle_plate or '-'}) Servis Tahsilatı")
                + reg_suffix
            ).strip(),
            user_id=user_id,
            created_at=now,
        )

        wo.paid_amount = to_decimal(already_paid + amount_dec)
        if target_reg == "ONPAR_KASA":
            wo.onpar_kasa_paid_amount = to_decimal(
                to_decimal(wo.onpar_kasa_paid_amount) + amount_dec
            )
        else:
            wo.toros_kasa_paid_amount = to_decimal(
                to_decimal(wo.toros_kasa_paid_amount) + amount_dec
            )
        wo.last_payment_method = method
        wo.last_payment_register = target_reg

        if grand > Decimal("0.00") and wo.paid_amount >= grand:
            wo.payment_status = "PAID"
        elif wo.paid_amount > Decimal("0.00"):
            wo.payment_status = "PARTIAL"

        if wo.toros_customer_id:
            tc = (
                db.query(models.TorosCustomer)
                .filter(models.TorosCustomer.id == wo.toros_customer_id)
                .with_for_update()
                .first()
            )
            if tc:
                # Eğer iş emri daha önce Açık Hesap olarak carisine yazıldıysa, nakit tahsilatta cari borcu düş!
                if was_on_account:
                    tc.balance = to_decimal(to_decimal(tc.balance) - amount_dec)
                    tc.updated_at = now
                tc_new_bal = float(to_decimal(tc.balance))
                db.add(models.TorosCustomerTransaction(
                    toros_customer_id=tc.id,
                    work_order_id=wo.id,
                    transaction_type="TAHSILAT",
                    amount=amount_dec,
                    payment_method=method,
                    target_register=target_reg,
                    description=description or f"İş Emri #{wo.order_number} ({wo.vehicle_plate}) Servis Tahsilatı ({target_reg})",
                    user_id=user_id,
                    created_at=now,
                ))

        created_ic_tx = _reconcile_work_order_intercompany_and_sales(
            db, wo, method, user_id, now
        )

    return method, target_reg, amount_dec, is_on_account, tc_new_bal, created_ic_tx


@toros_router.post("/api/toros/work-orders/{work_order_id}/payment", response_model=WorkOrderPaymentResponse)
@toros_router.post("/toros/work-orders/{work_order_id}/payment", response_model=WorkOrderPaymentResponse)
def record_work_order_payment(
    work_order_id: int,
    pay_in: WorkOrderPaymentCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Çift Kasa Toros Servis Tahsilatı (Faz 8):
    - TOROS_KASA: Tutar TOROS_KASA'ya girer; OnPar parça bedeli kadar TOROS -> ONPAR bekleyen virman oluşur.
    - ONPAR_KASA: Tutar doğrudan ONPAR_KASA'ya girer; OnPar parça bedeli anında OnPar Satış Defterine
      (TOROS_VIRMAN) işlenir; kalan işçilik/Toros payı kadar ONPAR -> TOROS (ters virman) oluşur.
    - Açık Hesap: toros_customers.balance borçlandırılır.
    """
    wo = (
        db.query(models.WorkOrder)
        .filter(models.WorkOrder.id == work_order_id)
        .with_for_update()
        .first()
    )
    if not wo:
        raise HTTPException(status_code=404, detail="İş emri bulunamadı.")
    if wo.status == "CANCELLED":
        raise HTTPException(status_code=400, detail="İptal edilmiş iş emrine tahsilat işlenemez.")

    now = get_utc_now()
    splits = []
    if pay_in.payments:
        grand0 = to_decimal(wo.grand_total or wo.total_cost)
        remaining0 = max(Decimal("0.00"), to_decimal(grand0 - to_decimal(wo.paid_amount)))
        try:
            clean, _rem = split_payment(
                remaining0, [(p.payment_method, p.amount) for p in pay_in.payments]
            )
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))
        reg_by_method = {}
        for p in pay_in.payments:
            reg_by_method.setdefault((p.payment_method or "Nakit").strip() or "Nakit", p.target_register)
        for m, a in clean:
            splits.append((m, a, reg_by_method.get(m) or pay_in.target_register))
    elif pay_in.amount is not None:
        splits.append((pay_in.payment_method, pay_in.amount, pay_in.target_register))

    method = (pay_in.payment_method or "Nakit").strip()
    target_reg = pay_in.target_register
    processed = Decimal("0.00")
    tc_new_bal = None
    created_ic_tx: Optional[models.Intercompany_Transaction] = None
    is_on_account = False
    on_account_amount = Decimal("0.00")
    methods_used = []
    for sm, sa, sreg in splits:
        m_used, reg_used, amt_used, on_acc, tc_bal, ic_tx = _apply_work_order_payment(
            db, wo, sa, sm, sreg, pay_in.description, current_user.id, now
        )
        processed = to_decimal(processed + amt_used)
        methods_used.append(m_used)
        target_reg = reg_used
        if tc_bal is not None:
            tc_new_bal = tc_bal
        if ic_tx is not None:
            created_ic_tx = ic_tx
        if on_acc:
            is_on_account = True
            on_account_amount = to_decimal(on_account_amount + amt_used)

    if pay_in.remainder_to_account:
        grand1 = to_decimal(wo.grand_total or wo.total_cost)
        rem1 = max(Decimal("0.00"), to_decimal(grand1 - to_decimal(wo.paid_amount)))
        if rem1 > Decimal("0.00") and wo.payment_status != "ON_ACCOUNT":
            _m, reg_used, amt_used, _oa, tc_bal, _ic = _apply_work_order_payment(
                db, wo, rem1, "Açık Hesap", None,
                (pay_in.description or f"İş Emri #{wo.order_number} kısmi tahsilat kalanı cariye yazıldı"),
                current_user.id, now,
            )
            processed = to_decimal(processed + amt_used)
            methods_used.append("Açık Hesap")
            on_account_amount = to_decimal(on_account_amount + amt_used)
            if tc_bal is not None:
                tc_new_bal = tc_bal
            if not splits:
                is_on_account = True
                target_reg = reg_used
    if not splits and not pay_in.remainder_to_account:
        raise HTTPException(status_code=400, detail="Tahsil edilecek tutar bulunamadı.")
    if len(set(methods_used)) > 1:
        method = "Karma (" + " + ".join(dict.fromkeys(methods_used)) + ")"
    elif methods_used:
        method = methods_used[0]
    amount_dec = processed

    if pay_in.close_order and wo.status != "CLOSED":
        wo.status = "CLOSED"
        wo.closed_at = now
        wo.closed_by_user_id = current_user.id
        ic_after_close = _reconcile_work_order_intercompany_and_sales(
            db, wo, method, current_user.id, now
        )
        if created_ic_tx is None and ic_after_close is not None:
            created_ic_tx = ic_after_close

    wo.updated_at = now
    db.add(models.AuditLog(
        user_id=current_user.id,
        action="WORK_ORDER_PAYMENT",
        entity_name="work_orders",
        entity_id=wo.id,
        details=f"İş Emri #{wo.order_number} Tahsilat: {amount_dec} TL ({method}, Kasa: {target_reg}) | Durum: {wo.status}",
        created_at=now,
    ))
    db.commit()
    db.refresh(wo)

    toros_k = get_or_create_kasa(db, "TOROS_KASA", create_if_missing=False)
    onpar_k = get_or_create_kasa(db, "ONPAR_KASA", create_if_missing=False)
    toros_kasa_bal = float(to_decimal(toros_k.balance)) if toros_k else 0.0
    onpar_kasa_bal = float(to_decimal(onpar_k.balance)) if onpar_k else 0.0

    grand_dec = to_decimal(wo.grand_total or wo.total_cost)
    rem_dec = max(Decimal("0.00"), grand_dec - to_decimal(wo.paid_amount))
    return WorkOrderPaymentResponse(
        status="SUCCESS",
        work_order_id=wo.id,
        order_number=wo.order_number,
        payment_method=method,
        target_register=target_reg,
        processed_amount=float(amount_dec),
        paid_amount=float(to_decimal(wo.paid_amount)),
        remaining_amount=float(rem_dec),
        payment_status=wo.payment_status,
        work_order_status=wo.status,
        toros_kasa_new_balance=toros_kasa_bal if not is_on_account else None,
        onpar_kasa_new_balance=onpar_kasa_bal if not is_on_account else None,
        toros_customer_new_balance=tc_new_bal,
        intercompany_transaction_id=created_ic_tx.id if created_ic_tx else None,
        on_account_amount=float(on_account_amount) if on_account_amount > Decimal("0.00") else None,
    )


@toros_router.get("/api/toros/work-orders/{work_order_id}/invoice-pdf")
@toros_router.get("/toros/work-orders/{work_order_id}/invoice-pdf")
@toros_router.get("/api/toros/work-orders/{work_order_id}/pdf")
@toros_router.get("/toros/work-orders/{work_order_id}/pdf")
def get_work_order_invoice_pdf(
    work_order_id: int,
    response_format: Optional[str] = Query(None, description="'url' verilirse statik indirme URL'ini JSON döner."),
    show_discount: Optional[bool] = Query(None, description="Belgede İskonto Satırını Göster"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """'TOROS TAMİRHANE SERVİS FORMU' PDF dosyasını üretir ve döner."""
    try:
        file_path, static_url, _ = generate_toros_work_order_pdf(db=db, work_order_id=work_order_id, show_discount=show_discount)
    except ValueError as ve:
        raise HTTPException(status_code=404, detail=str(ve))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Servis formu PDF oluşturulurken hata: {str(exc)}")

    if response_format and response_format.lower() == "url":
        return {"status": "success", "work_order_id": work_order_id, "pdf_url": static_url}

    filename = file_path.split("\\")[-1].split("/")[-1]
    return FileResponse(
        path=file_path,
        media_type="application/pdf",
        filename=filename,
        headers={
            "Content-Disposition": f"inline; filename={filename}",
            "X-PDF-Download-URL": static_url,
            "Cache-Control": "no-cache, no-store, must-revalidate",
        },
    )


# ==============================================================================
# 5. TOROS TAMİRHANE DASHBOARD
# ==============================================================================

@toros_router.get("/api/toros/dashboard", response_model=TorosDashboardSummary)
@toros_router.get("/toros/dashboard", response_model=TorosDashboardSummary)
def get_toros_dashboard_summary(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Toros tamirhane kontrol paneli özet metrikleri."""
    active_statuses = ("CREATED", "DIAGNOSTICS", "IN_PROGRESS", "AWAITING_PAYMENT")
    active_count = db.query(models.WorkOrder).filter(models.WorkOrder.status.in_(active_statuses)).count()
    diag_count = db.query(models.WorkOrder).filter(models.WorkOrder.status == "DIAGNOSTICS").count()
    in_prog_count = db.query(models.WorkOrder).filter(models.WorkOrder.status == "IN_PROGRESS").count()
    await_count = db.query(models.WorkOrder).filter(models.WorkOrder.status == "AWAITING_PAYMENT").count()

    today_start = (
        datetime.now(TR_TIMEZONE)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .astimezone(timezone.utc)
    )
    closed_today = (
        db.query(models.WorkOrder)
        .filter(models.WorkOrder.status == "CLOSED", models.WorkOrder.closed_at >= today_start)
        .all()
    )
    closed_today_count = len(closed_today)
    today_revenue = sum((to_decimal(o.grand_total or o.total_cost) for o in closed_today), Decimal("0.00"))

    critical_parts_count = (
        db.query(models.SparePart)
        .filter(
            models.SparePart.is_deleted == False,
            models.SparePart.stock_quantity <= models.SparePart.min_stock_alert,
        )
        .count()
    )

    toros_kasa = db.query(models.Toros_Kasa).filter(models.Toros_Kasa.name == "TOROS_KASA").first()
    kasa_balance = float(to_decimal(toros_kasa.balance if toros_kasa else Decimal("0.00")))

    pending_ic_debt = (
        db.query(func.coalesce(func.sum(models.Intercompany_Transaction.amount), 0))
        .filter(
            models.Intercompany_Transaction.source_company == "TOROS",
            models.Intercompany_Transaction.target_company == "ONPAR",
            models.Intercompany_Transaction.status == "PENDING_SETTLEMENT",
        )
        .scalar()
    ) or Decimal("0.00")

    pending_ic_receivable = (
        db.query(func.coalesce(func.sum(models.Intercompany_Transaction.amount), 0))
        .filter(
            models.Intercompany_Transaction.source_company == "ONPAR",
            models.Intercompany_Transaction.target_company == "TOROS",
            models.Intercompany_Transaction.status == "PENDING_SETTLEMENT",
        )
        .scalar()
    ) or Decimal("0.00")

    net_pending_to_onpar = to_decimal(to_decimal(pending_ic_debt) - to_decimal(pending_ic_receivable))

    toros_customers_count = (
        db.query(models.TorosCustomer)
        .filter(models.TorosCustomer.is_deleted == False)
        .count()
    )
    toros_vehicles_count = db.query(models.TorosVehicle).count()

    return TorosDashboardSummary(
        active_work_orders_count=active_count,
        in_diagnostics_count=diag_count,
        in_progress_count=in_prog_count,
        awaiting_payment_count=await_count,
        closed_today_count=closed_today_count,
        today_revenue=float(to_decimal(today_revenue)),
        critical_stock_parts_count=critical_parts_count,
        toros_kasa_balance=kasa_balance,
        pending_intercompany_debt_to_onpar=float(to_decimal(pending_ic_debt)),
        pending_intercompany_receivable_from_onpar=float(to_decimal(pending_ic_receivable)),
        net_pending_intercompany_to_onpar=float(net_pending_to_onpar),
        toros_customers_count=toros_customers_count,
        toros_vehicles_count=toros_vehicles_count,
    )


# ==============================================================================
# 6. ÇİFT KASA (TOROS_KASA) & ŞİRKETLER ARASI (INTERCOMPANY) VİRMAN UÇ NOKTALARI
# ==============================================================================

@toros_router.post("/api/toros/cross-company-payment", response_model=CrossCompanyPaymentResponse, status_code=status.HTTP_201_CREATED)
@toros_router.post("/toros/cross-company-payment", response_model=CrossCompanyPaymentResponse, status_code=status.HTTP_201_CREATED)
@toros_router.post("/api/toros/intercompany/collect", response_model=CrossCompanyPaymentResponse, status_code=status.HTTP_201_CREATED)
def collect_cross_company_payment(
    payment_in: CrossCompanyPaymentCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Çift Kasa Virman (OnPar cari borcunu Toros kasasından tahsil etme)."""
    try:
        result = process_cross_company_payment(
            db=db,
            customer_id=payment_in.customer_id,
            amount=payment_in.amount,
            payment_method=payment_in.payment_method,
            work_order_id=payment_in.work_order_id,
            description=payment_in.description,
            performed_by_user_id=current_user.id,
        )
        return CrossCompanyPaymentResponse(**result)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Çift kasa virman işlemi sırasında hata oluştu: {str(exc)}",
        )


@toros_router.get("/api/toros/kasa", response_model=TorosKasaResponse)
@toros_router.get("/toros/kasa", response_model=TorosKasaResponse)
def get_toros_kasa_status(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Toros Kasasının anlık bakiyesini ve Intercompany virman toplamlarını döner (Salt okunur GET)."""
    toros_kasa = _get_or_create_toros_kasa(db, create_if_missing=False)

    pending_debt = (
        db.query(func.coalesce(func.sum(models.Intercompany_Transaction.amount), 0))
        .filter(
            models.Intercompany_Transaction.source_company == "TOROS",
            models.Intercompany_Transaction.target_company == "ONPAR",
            models.Intercompany_Transaction.status == "PENDING_SETTLEMENT",
        )
        .scalar()
    ) or Decimal("0.00")

    pending_receivable = (
        db.query(func.coalesce(func.sum(models.Intercompany_Transaction.amount), 0))
        .filter(
            models.Intercompany_Transaction.source_company == "ONPAR",
            models.Intercompany_Transaction.target_company == "TOROS",
            models.Intercompany_Transaction.status == "PENDING_SETTLEMENT",
        )
        .scalar()
    ) or Decimal("0.00")

    net_pending_to_onpar = to_decimal(to_decimal(pending_debt) - to_decimal(pending_receivable))

    settled_total = (
        db.query(func.coalesce(func.sum(models.Intercompany_Transaction.amount), 0))
        .filter(
            models.Intercompany_Transaction.status == "SETTLED",
        )
        .scalar()
    ) or Decimal("0.00")

    if toros_kasa is None:
        return TorosKasaResponse(
            id=0,
            name="TOROS_KASA",
            balance=0.0,
            currency="TRY",
            description="Toros Oto Servis & Tamirhane Ana Kasası",
            pending_intercompany_debt_to_onpar=float(to_decimal(pending_debt)),
            pending_intercompany_receivable_from_onpar=float(to_decimal(pending_receivable)),
            net_pending_intercompany_to_onpar=float(net_pending_to_onpar),
            settled_intercompany_total=float(to_decimal(settled_total)),
        )

    resp = TorosKasaResponse.model_validate(toros_kasa)
    resp.pending_intercompany_debt_to_onpar = float(to_decimal(pending_debt))
    resp.pending_intercompany_receivable_from_onpar = float(to_decimal(pending_receivable))
    resp.net_pending_intercompany_to_onpar = float(net_pending_to_onpar)
    resp.settled_intercompany_total = float(to_decimal(settled_total))
    return resp


@toros_router.get("/api/toros/intercompany-transactions", response_model=List[IntercompanyTransactionResponse])
@toros_router.get("/toros/intercompany-transactions", response_model=List[IntercompanyTransactionResponse])
def list_intercompany_transactions(
    status_filter: Optional[str] = None,
    customer_id: Optional[int] = None,
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Toros ve On-Par kasaları arasındaki virman hareketlerini listeler (Yalnızca Patron/Yönetici)."""
    q = db.query(models.Intercompany_Transaction)
    if status_filter and status_filter.upper() != "ALL":
        q = q.filter(models.Intercompany_Transaction.status == status_filter.upper())
    if customer_id:
        q = q.filter(models.Intercompany_Transaction.customer_id == customer_id)

    txs = q.order_by(models.Intercompany_Transaction.created_at.desc()).limit(limit).all()
    results = []
    for tx in txs:
        item = IntercompanyTransactionResponse.model_validate(tx)
        item.customer_name = tx.customer.name if tx.customer else None
        item.work_order_number = tx.work_order.order_number if tx.work_order else None
        results.append(item)
    return results


@toros_router.post("/api/toros/intercompany-transactions/{tx_id}/settle", response_model=IntercompanyTransactionResponse)
@toros_router.post("/toros/intercompany-transactions/{tx_id}/settle", response_model=IntercompanyTransactionResponse)
def settle_intercompany_transaction(
    tx_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Bekleyen bir şirketler arası virman kaydını çift kasa (TOROS_KASA <-> ONPAR_KASA) atomik mahsuplaştırır."""
    tx = (
        db.query(models.Intercompany_Transaction)
        .filter(models.Intercompany_Transaction.id == tx_id)
        .with_for_update()
        .first()
    )
    if not tx:
        raise HTTPException(status_code=404, detail="Intercompany virman kaydı bulunamadı.")
    if tx.status != "PENDING_SETTLEMENT":
        raise HTTPException(
            status_code=400,
            detail=f"Yalnızca PENDING_SETTLEMENT durumundaki virmanlar mahsuplaştırılabilir (Mevcut: {tx.status}).",
        )

    now = get_utc_now()
    amt = to_decimal(tx.amount)
    toros_kasa = get_or_create_kasa(db, "TOROS_KASA", for_update=True)
    onpar_kasa = get_or_create_kasa(db, "ONPAR_KASA", for_update=True)

    src = (tx.source_company or "TOROS").upper()
    tgt = (tx.target_company or "ONPAR").upper()
    wo_ref = f" (İş Emri #{tx.work_order.order_number})" if tx.work_order else ""
    if src == "TOROS" and tgt == "ONPAR":
        toros_kasa.balance = to_decimal(to_decimal(toros_kasa.balance) - amt)
        onpar_kasa.balance = to_decimal(to_decimal(onpar_kasa.balance) + amt)
        record_cash_transaction(
            db,
            kasa=toros_kasa,
            direction="OUT",
            amount=amt,
            transaction_type="INTERCOMPANY_VIRMAN_OUT",
            payment_method=tx.payment_method or "Nakit",
            reference_type="intercompany_tx",
            reference_id=tx.id,
            description=f"Virman #{tx.id} Mahsuplaşma Çıkışı → OnPar Kasası{wo_ref}: {tx.description or ''}".strip(),
            user_id=current_user.id,
            created_at=now,
        )
        record_cash_transaction(
            db,
            kasa=onpar_kasa,
            direction="IN",
            amount=amt,
            transaction_type="INTERCOMPANY_VIRMAN_IN",
            payment_method=tx.payment_method or "Nakit",
            reference_type="intercompany_tx",
            reference_id=tx.id,
            description=f"Virman #{tx.id} Mahsuplaşma Girişi ← Toros Kasası{wo_ref}: {tx.description or ''}".strip(),
            user_id=current_user.id,
            created_at=now,
        )
    elif src == "ONPAR" and tgt == "TOROS":
        onpar_kasa.balance = to_decimal(to_decimal(onpar_kasa.balance) - amt)
        toros_kasa.balance = to_decimal(to_decimal(toros_kasa.balance) + amt)
        record_cash_transaction(
            db,
            kasa=onpar_kasa,
            direction="OUT",
            amount=amt,
            transaction_type="INTERCOMPANY_VIRMAN_OUT",
            payment_method=tx.payment_method or "Nakit",
            reference_type="intercompany_tx",
            reference_id=tx.id,
            description=f"Virman #{tx.id} Mahsuplaşma Çıkışı → Toros Kasası: {tx.description or ''}".strip(),
            user_id=current_user.id,
            created_at=now,
        )
        record_cash_transaction(
            db,
            kasa=toros_kasa,
            direction="IN",
            amount=amt,
            transaction_type="INTERCOMPANY_VIRMAN_IN",
            payment_method=tx.payment_method or "Nakit",
            reference_type="intercompany_tx",
            reference_id=tx.id,
            description=f"Virman #{tx.id} Mahsuplaşma Girişi ← OnPar Kasası: {tx.description or ''}".strip(),
            user_id=current_user.id,
            created_at=now,
        )
    else:
        toros_kasa.balance = to_decimal(to_decimal(toros_kasa.balance) - amt)
        record_cash_transaction(
            db,
            kasa=toros_kasa,
            direction="OUT",
            amount=amt,
            transaction_type="INTERCOMPANY_VIRMAN_OUT",
            payment_method=tx.payment_method or "Nakit",
            reference_type="intercompany_tx",
            reference_id=tx.id,
            description=f"Virman #{tx.id} Mahsuplaşma Çıkışı",
            user_id=current_user.id,
            created_at=now,
        )

    toros_kasa.updated_at = now
    onpar_kasa.updated_at = now

    tx.status = "SETTLED"
    tx.settled_at = now
    tx.settled_by_user_id = current_user.id
    tx.updated_at = now

    # GÖREV 1: TOROS -> ONPAR parça virmanı mahsuplaştırıldığında OnPar Satış Defterine (TOROS_VIRMAN) işle!
    if src == "TOROS" and tgt == "ONPAR" and tx.work_order_id:
        linked_wo = (
            db.query(models.WorkOrder)
            .filter(models.WorkOrder.id == tx.work_order_id)
            .first()
        )
        if linked_wo:
            sync_toros_virman_sales_for_work_order(
                db=db,
                wo=linked_wo,
                user_id=current_user.id,
                now=now,
                intercompany_tx_id=tx.id,
            )

    db.add(models.AuditLog(
        user_id=current_user.id,
        action="INTERCOMPANY_SETTLED",
        entity_name="intercompany_transactions",
        entity_id=tx.id,
        details=(
            f"{src} -> {tgt} Virman Mahsuplaşıldı (ID: #{tx.id}, Tutar: {amt} TL) | "
            f"TOROS_KASA: {toros_kasa.balance} TL, ONPAR_KASA: {onpar_kasa.balance} TL"
        ),
        created_at=now,
    ))
    db.commit()
    db.refresh(tx)

    resp = IntercompanyTransactionResponse.model_validate(tx)
    resp.customer_name = tx.customer.name if tx.customer else None
    resp.work_order_number = tx.work_order.order_number if tx.work_order else None
    return resp


# ==============================================================================
# 9. ONPAR <-> TOROS PLAKA BAZLI ÇAPRAZ İŞLEM (AÇIK İŞ EMRİ SORGUSU & İÇ TRANSFER)
# ==============================================================================

ACTIVE_WORK_ORDER_EXCLUDED_STATUSES = ("CLOSED", "CANCELLED")


def _active_orders_for_plate(db: Session, norm_plate: str, vehicle: Optional[models.TorosVehicle]):
    conds = [models.WorkOrder.vehicle_plate == norm_plate]
    if vehicle is not None:
        conds.append(models.WorkOrder.vehicle_id == vehicle.id)
    return (
        db.query(models.WorkOrder)
        .filter(
            or_(*conds),
            models.WorkOrder.status.notin_(ACTIVE_WORK_ORDER_EXCLUDED_STATUSES),
        )
        .order_by(models.WorkOrder.created_at.desc(), models.WorkOrder.id.desc())
        .all()
    )


@toros_router.get("/api/toros/active-by-plate/{plate}", response_model=ActiveByPlateResponse)
@toros_router.get("/toros/active-by-plate/{plate}", response_model=ActiveByPlateResponse)
def get_active_work_orders_by_plate(
    plate: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Bir plakanın Toros Tamirhane'de açık (CLOSED/CANCELLED olmayan) iş emri olup olmadığını döner.
    OnPar POS ekranı plaka yazıldığında bu ucu çağırıp "Toros İş Emrine de İşle" seçeneğini gösterir.
    """
    norm_plate = normalize_vehicle_plate(plate)
    if not norm_plate:
        raise HTTPException(status_code=400, detail="Geçerli bir araç plakası girilmelidir.")

    vehicle = (
        db.query(models.TorosVehicle)
        .filter(models.TorosVehicle.plate.in_({norm_plate, format_plate(plate)}))
        .first()
    )
    orders = _active_orders_for_plate(db, norm_plate, vehicle)
    return ActiveByPlateResponse(
        plate=norm_plate,
        display_plate=display_vehicle_plate(norm_plate),
        vehicle_registered=vehicle is not None,
        has_active_work_order=bool(orders),
        vehicle=_enrich_vehicle(vehicle, include_recent_orders=False) if vehicle else None,
        active_work_orders=[_enrich_work_order(o, include_items=False) for o in orders],
    )


@toros_router.get("/api/toros/active-work-orders", response_model=List[WorkOrderResponse])
@toros_router.get("/toros/active-work-orders", response_model=List[WorkOrderResponse])
def list_active_work_orders(
    q: Optional[str] = Query(None, max_length=60, description="Plaka, iş emri no veya müşteri adı"),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Atölyede açık / işlemi süren tüm iş emirleri (barkod modalındaki araç seçim listesi)."""
    query = db.query(models.WorkOrder).filter(
        models.WorkOrder.status.notin_(ACTIVE_WORK_ORDER_EXCLUDED_STATUSES)
    )
    if (current_user.role or "").lower() in ("mechanic", "usta"):
        query = query.filter(
            (models.WorkOrder.assigned_mechanic_id == current_user.id)
            | (models.WorkOrder.assigned_mechanic_id.is_(None))
        )
    raw = sanitize_like_term(q)
    if raw:
        norm = normalize_vehicle_plate(raw) or raw
        query = (
            query.outerjoin(models.TorosCustomer, models.WorkOrder.toros_customer_id == models.TorosCustomer.id)
            .filter(
                or_(
                    models.WorkOrder.vehicle_plate.ilike(f"%{norm}%"),
                    models.WorkOrder.order_number.ilike(f"%{raw}%"),
                    models.TorosCustomer.full_name.ilike(f"%{raw}%"),
                    models.WorkOrder.guest_customer_name.ilike(f"%{raw}%"),
                )
            )
            .distinct()
        )
    orders = query.order_by(models.WorkOrder.updated_at.desc(), models.WorkOrder.id.desc()).limit(limit).all()
    return [_enrich_work_order(o, include_items=False) for o in orders]


@toros_router.post(
    "/api/toros/work-orders/{work_order_id}/transfer-parts",
    response_model=WorkOrderPartTransferResponse,
)
@toros_router.post(
    "/toros/work-orders/{work_order_id}/transfer-parts",
    response_model=WorkOrderPartTransferResponse,
)
def transfer_parts_to_work_order(
    work_order_id: int,
    transfer_in: WorkOrderPartTransferRequest,
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    OnPar POS sepetindeki parçaları tek ACID transaction ile Toros iş emrine PART kalemi olarak aktarır (İç Transfer).
    - Biri bile yetersiz stokta ise hiçbiri eklenmez (tam geri alma).
    - Stok burada BİR KEZ düşülür (stock_deducted=True); perakende satış ve kasa hareketi OLUŞTURULMAZ.
    - Maliyet (unit_cost = alış fiyatı) anlık görüntülenir; tahsilatta TOROS_VIRMAN satış kayıtları otomatik oluşur.
    """
    alerts = []
    try:
        wo = (
            db.query(models.WorkOrder)
            .filter(models.WorkOrder.id == work_order_id)
            .with_for_update()
            .first()
        )
        if not wo:
            raise HTTPException(status_code=404, detail="İş emri bulunamadı.")
        if wo.status in ACTIVE_WORK_ORDER_EXCLUDED_STATUSES:
            raise HTTPException(status_code=400, detail="Kapanmış veya iptal edilmiş iş emrine parça aktarılamaz.")

        # Aynı parça birden çok satırda gelirse miktarları birleştir; kilit sırası deterministik (deadlock önleme)
        merged = {}
        for it in transfer_in.items:
            if it.spare_part_id in merged:
                merged[it.spare_part_id]["quantity"] += it.quantity
            else:
                merged[it.spare_part_id] = {
                    "quantity": it.quantity,
                    "unit_price": it.unit_price,
                    "description": it.description,
                }

        now = get_utc_now()
        created_items = []
        parts_total = Decimal("0.00")
        cost_total = Decimal("0.00")
        source_label = (transfer_in.source or "ONPAR_POS").strip().upper()

        for part_id in sorted(merged.keys()):
            spec = merged[part_id]
            part = (
                db.query(models.SparePart)
                .filter(models.SparePart.id == part_id, models.SparePart.is_deleted == False)
                .with_for_update()
                .first()
            )
            if not part:
                raise HTTPException(status_code=404, detail=f"ID {part_id} olan yedek parça katalogda bulunamadı.")
            qty = int(spec["quantity"])
            if part.stock_quantity < qty:
                raise HTTPException(
                    status_code=400,
                    detail=f"Yetersiz stok! '{part.name}' için mevcut stok: {part.stock_quantity}, talep edilen: {qty}",
                )

            unit_price = (
                to_decimal(spec["unit_price"])
                if spec["unit_price"] is not None
                else to_decimal(part.sell_price)
            )
            unit_cost = to_decimal(part.buy_price)
            line_total = to_decimal(unit_price * Decimal(qty))
            old_stock = part.stock_quantity
            part.stock_quantity = old_stock - qty
            part.updated_at = now

            desc_text = (spec["description"] or "").strip() or part.name
            item = models.WorkOrderItem(
                work_order_id=wo.id,
                item_type="PART",
                spare_part_id=part.id,
                product_id=part.id,
                description=desc_text[:255],
                quantity=to_decimal(qty),
                unit_price=unit_price,
                unit_cost=unit_cost,
                total_price=line_total,
                stock_deducted=True,
                created_at=now,
            )
            db.add(item)
            created_items.append((item, part))
            parts_total = to_decimal(parts_total + line_total)
            cost_total = to_decimal(cost_total + unit_cost * Decimal(qty))

            db.add(models.AuditLog(
                user_id=current_user.id,
                action="INTERNAL_USAGE",
                entity_name="spare_parts",
                entity_id=part.id,
                details=json.dumps({
                    "work_order_id": wo.id,
                    "work_order_number": wo.order_number,
                    "spare_part_id": part.id,
                    "part_name": part.name,
                    "quantity": qty,
                    "unit_cost": float(unit_cost),
                    "unit_price": float(unit_price),
                    "total_price": float(line_total),
                    "old_stock": old_stock,
                    "new_stock": part.stock_quantity,
                    "type": "INTERNAL_TRANSFER_FROM_" + source_label,
                    "note": transfer_in.note,
                }, ensure_ascii=False),
            ))
            if part.stock_quantity <= part.min_stock_alert:
                alerts.append((part.id, part.name, part.stock_quantity))

        db.flush()
        for item, _ in created_items:
            if item not in wo.items:
                wo.items.append(item)
        recalculate_work_order_totals(wo)
        db.commit()
        for item, _ in created_items:
            db.refresh(item)
        db.refresh(wo)

        if background_tasks is not None:
            for pid, pname, pstock in alerts:
                background_tasks.add_task(
                    send_b2b_push_notification,
                    "⚠️ Kritik Stok Uyarısı",
                    f"'{pname}' parçası kritik eşiğe indi! Kalan: {pstock}",
                    {"type": "CRITICAL_STOCK", "part_id": pid},
                )

        item_responses = []
        for item, part in created_items:
            resp = WorkOrderItemResponse.model_validate(item)
            resp.oem_code = part.oem_code
            resp.barcode = part.barcode
            item_responses.append(resp)

        return WorkOrderPartTransferResponse(
            work_order_id=wo.id,
            order_number=wo.order_number,
            vehicle_plate=wo.vehicle_plate or (wo.vehicle.plate if wo.vehicle else None),
            transferred_count=len(item_responses),
            transferred_parts_total=float(parts_total),
            transferred_cost_total=float(cost_total),
            grand_total=float(to_decimal(wo.grand_total or wo.total_cost)),
            items=item_responses,
        )
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail="İş emrine iç transfer sırasında atomik işlem hatası oluştu; hiçbir stok değişmedi.",
        )
