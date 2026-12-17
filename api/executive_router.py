"""
On-Par Enterprise ERP - Faz 6: Patron Ekranı (Executive Dashboard) Router
Prefix: /api/executive
RBAC: Yalnızca 'patron' / 'admin' rolündeki kullanıcılar erişebilir (require_admin).
Finansal Hassasiyet: Tüm tutar hesaplamaları Numeric/Decimal (to_decimal) ile yapılır.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func
from sqlalchemy.orm import Session

import models
from api.deps import (
    TR_TIMEZONE,
    get_or_create_kasa,
    is_toros_virman_sale,
    record_cash_transaction,
    require_admin,
    sync_toros_virman_sales_for_work_order,
)
from database import get_db
from models import to_decimal
from schemas.executive import (
    AwaitingPaymentWorkOrderAlert,
    BulkSettleIntercompanyResponse,
    CashTransactionItem,
    CriticalStockPartAlert,
    ExecutiveActivityItem,
    ExecutiveAlertsResponse,
    ExecutiveConsolidatedKpis,
    ExecutiveDashboardSummary,
    ExecutiveIntercompanySummary,
    ExecutiveIntercompanyTxItem,
    ExecutiveRevenueChartResponse,
    ManualVirmanCreate,
    ManualVirmanResponse,
    OnparExecutiveStats,
    RevenueChartPoint,
    TorosExecutiveStats,
)

executive_router = APIRouter(
    prefix="/api/executive",
    tags=["Faz 6: Patron Ekranı (Executive Dashboard)"],
)

TR_WEEKDAYS = ["Pzt", "Sal", "Çar", "Per", "Cum", "Cmt", "Paz"]


def _get_utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _resolve_period_start(period: str, now_utc: datetime) -> tuple[str, Optional[datetime]]:
    """Türkiye iş günü (UTC+3) sınırlarına göre UTC başlangıç zamanını hesaplar."""
    normalized = (period or "today").strip().lower()
    now_tr = now_utc.astimezone(TR_TIMEZONE)
    today_start_tr = now_tr.replace(hour=0, minute=0, second=0, microsecond=0)
    if normalized == "today":
        return "today", today_start_tr.astimezone(timezone.utc)
    if normalized == "week":
        return "week", (today_start_tr - timedelta(days=6)).astimezone(timezone.utc)
    if normalized == "month":
        return "month", today_start_tr.replace(day=1).astimezone(timezone.utc)
    if normalized == "all":
        return "all", None
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Geçersiz dönem parametresi. 'today', 'week', 'month' veya 'all' olmalıdır.",
    )


def _get_or_create_toros_kasa(db: Session, for_update: bool = False, create_if_missing: bool = True) -> Optional[models.Toros_Kasa]:
    return get_or_create_kasa(
        db,
        kasa_name="TOROS_KASA",
        for_update=for_update,
        create_if_missing=create_if_missing,
    )


def _get_or_create_onpar_kasa(db: Session, for_update: bool = False, create_if_missing: bool = True) -> Optional[models.Toros_Kasa]:
    return get_or_create_kasa(
        db,
        kasa_name="ONPAR_KASA",
        for_update=for_update,
        create_if_missing=create_if_missing,
    )


def _serialize_intercompany_tx(tx: models.Intercompany_Transaction) -> ExecutiveIntercompanyTxItem:
    return ExecutiveIntercompanyTxItem(
        id=tx.id,
        source_company=tx.source_company,
        target_company=tx.target_company,
        transaction_type=tx.transaction_type,
        customer_id=tx.customer_id,
        customer_name=tx.customer.name if tx.customer else None,
        work_order_id=tx.work_order_id,
        work_order_number=tx.work_order.order_number if tx.work_order else None,
        amount=float(to_decimal(tx.amount)),
        payment_method=tx.payment_method or "Nakit",
        status=tx.status,
        description=tx.description,
        created_by_username=tx.created_by.username if tx.created_by else None,
        settled_by_username=tx.settled_by.username if tx.settled_by else None,
        settled_at=tx.settled_at,
        created_at=tx.created_at,
    )


# ==============================================================================
# 1. GET /api/executive/summary?period=today|week|month|all
# ==============================================================================

@executive_router.get("/summary", response_model=ExecutiveDashboardSummary)
def get_executive_summary(
    period: str = Query("today", description="Dönem filtresi: today, week, month, all"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """
    Patron Ekranı konsolide finansal & operasyonel özeti:
    - Toros Tamirhane Özeti (ciro + işçilik/parça kırılımı, tahsilat, aktif/acil/ödeme bekleyen, Toros alacak)
    - OnPar Yedek Parça Özeti (satış cirosu, stok maliyet/satış değeri, kritik stok, veresiye alacak)
    - Çift Kasa & Mahsuplaşma Özeti (Toros_Kasa, bekleyen virman toplamı & adedi, bugün mahsuplaşılan tutar)
    """
    now = _get_utc_now()
    today_start = (
        now.astimezone(TR_TIMEZONE)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .astimezone(timezone.utc)
    )
    period_key, period_start = _resolve_period_start(period, now)

    # ------------------------------------------------------------------
    # A. ONPAR YEDEK PARÇA ÖZETİ
    # ------------------------------------------------------------------
    sales_q = db.query(models.SaleRecord).filter(models.SaleRecord.is_deleted == False)
    if period_start is not None:
        sales_q = sales_q.filter(models.SaleRecord.sale_date >= period_start)
    period_sales = sales_q.all()

    onpar_period_revenue = Decimal("0.00")
    onpar_internal_virman_revenue = Decimal("0.00")
    onpar_internal_virman_sales_count = 0
    onpar_cash_revenue = Decimal("0.00")
    onpar_credit_revenue = Decimal("0.00")
    onpar_external_sales_count = 0
    onpar_items_sold = 0
    onpar_estimated_profit = Decimal("0.00")
    payment_breakdown_dec: Dict[str, Decimal] = {}

    for sale in period_sales:
        total = to_decimal(sale.total_price)
        # KRİTİK KORUMA 2 (ÇİFT CİRO ENGELİ):
        # Toros iş emirlerinde kullanılan parça bedelleri Toros cirosuna zaten dahil olduğu için
        # TOROS_VIRMAN iç satışları konsolide ciro ve OnPar dış cirosunda iki kez sayılmaz;
        # şeffaflık amacıyla internal_virman_revenue ve gross_period_revenue alanında ayrı raporlanır.
        if is_toros_virman_sale(sale):
            onpar_internal_virman_revenue = to_decimal(onpar_internal_virman_revenue + total)
            onpar_internal_virman_sales_count += 1
            continue

        onpar_period_revenue = to_decimal(onpar_period_revenue + total)
        onpar_external_sales_count += 1
        onpar_items_sold += int(sale.quantity or 0)
        method = (sale.payment_method or "Nakit").strip()
        payment_breakdown_dec[method] = to_decimal(
            payment_breakdown_dec.get(method, Decimal("0.00")) + total
        )

        if method.lower() in ("açık hesap", "acik hesap", "veresiye"):
            onpar_credit_revenue = to_decimal(onpar_credit_revenue + total)
        else:
            onpar_cash_revenue = to_decimal(onpar_cash_revenue + total)

        unit_buy = None
        if getattr(sale, "unit_buy_price", None) is not None:
            unit_buy = to_decimal(sale.unit_buy_price)
        elif sale.spare_part is not None:
            unit_buy = to_decimal(sale.spare_part.buy_price)

        if unit_buy is not None:
            unit_sell = to_decimal(sale.unit_price)
            line_profit = to_decimal((unit_sell - unit_buy) * Decimal(str(sale.quantity or 0)))
            onpar_estimated_profit = to_decimal(onpar_estimated_profit + line_profit)

    onpar_gross_period_revenue = to_decimal(onpar_period_revenue + onpar_internal_virman_revenue)

    active_parts = db.query(models.SparePart).filter(models.SparePart.is_deleted == False).all()
    total_parts_count = len(active_parts)
    out_of_stock_count = 0
    critical_stock_count = 0
    inv_cost_val = Decimal("0.00")
    inv_retail_val = Decimal("0.00")

    for part in active_parts:
        qty = int(part.stock_quantity or 0)
        min_alert = int(part.min_stock_alert or 0)
        if qty > 0:
            inv_cost_val = to_decimal(inv_cost_val + to_decimal(part.buy_price) * Decimal(str(qty)))
            inv_retail_val = to_decimal(inv_retail_val + to_decimal(part.sell_price) * Decimal(str(qty)))
        if qty <= 0:
            out_of_stock_count += 1
        elif qty <= min_alert:
            critical_stock_count += 1

    onpar_customers = db.query(models.Customer).filter(models.Customer.is_deleted == False).all()
    onpar_customers_receivable = sum(
        (to_decimal(c.onpar_balance) for c in onpar_customers if to_decimal(c.onpar_balance) > Decimal("0.00")),
        Decimal("0.00"),
    )
    legacy_toros_receivable = sum(
        (to_decimal(c.toros_balance) for c in onpar_customers if to_decimal(c.toros_balance) > Decimal("0.00")),
        Decimal("0.00"),
    )

    active_suppliers = db.query(models.Supplier).filter(models.Supplier.is_deleted == False).all()
    suppliers_payable = sum(
        (to_decimal(s.balance) for s in active_suppliers if to_decimal(s.balance) > Decimal("0.00")),
        Decimal("0.00"),
    )

    pending_price_approvals_count = (
        db.query(models.PendingPriceApproval)
        .filter(models.PendingPriceApproval.status.in_(["PENDING", "NOT_FOUND"]))
        .count()
    )
    active_opportunities_count = (
        db.query(models.OpportunityProduct)
        .filter(models.OpportunityProduct.is_active == True)
        .count()
    )

    onpar_stats = OnparExecutiveStats(
        period_revenue=float(to_decimal(onpar_period_revenue)),
        gross_period_revenue=float(to_decimal(onpar_gross_period_revenue)),
        internal_virman_revenue=float(to_decimal(onpar_internal_virman_revenue)),
        internal_virman_sales_count=onpar_internal_virman_sales_count,
        period_cash_revenue=float(to_decimal(onpar_cash_revenue)),
        period_credit_revenue=float(to_decimal(onpar_credit_revenue)),
        period_sales_count=onpar_external_sales_count,
        period_items_sold=onpar_items_sold,
        estimated_gross_profit=float(to_decimal(onpar_estimated_profit)),
        total_parts_count=total_parts_count,
        critical_stock_count=critical_stock_count,
        out_of_stock_count=out_of_stock_count,
        low_stock_total_count=critical_stock_count + out_of_stock_count,
        inventory_cost_value=float(to_decimal(inv_cost_val)),
        inventory_retail_value=float(to_decimal(inv_retail_val)),
        customers_receivable=float(to_decimal(onpar_customers_receivable)),
        suppliers_payable=float(to_decimal(suppliers_payable)),
        pending_price_approvals_count=pending_price_approvals_count,
        active_opportunities_count=active_opportunities_count,
        payment_breakdown={k: float(to_decimal(v)) for k, v in payment_breakdown_dec.items()},
    )

    # ------------------------------------------------------------------
    # B. TOROS TAMİRHANE ÖZETİ
    # ------------------------------------------------------------------
    active_statuses = ("CREATED", "DIAGNOSTICS", "IN_PROGRESS", "AWAITING_PAYMENT")
    active_orders = (
        db.query(models.WorkOrder)
        .filter(models.WorkOrder.status.in_(active_statuses))
        .all()
    )

    created_count = sum(1 for o in active_orders if o.status == "CREATED")
    diagnostics_count = sum(1 for o in active_orders if o.status == "DIAGNOSTICS")
    in_progress_count = sum(1 for o in active_orders if o.status == "IN_PROGRESS")
    awaiting_orders = [o for o in active_orders if o.status == "AWAITING_PAYMENT"]
    awaiting_payment_count = len(awaiting_orders)
    urgent_active_count = sum(1 for o in active_orders if (o.priority or "NORMAL").upper() == "URGENT")

    awaiting_payment_amount = sum(
        (
            max(Decimal("0.00"), to_decimal(o.grand_total or o.total_cost) - to_decimal(o.paid_amount))
            for o in awaiting_orders
        ),
        Decimal("0.00"),
    )

    closed_q = db.query(models.WorkOrder).filter(models.WorkOrder.status == "CLOSED")
    if period_start is not None:
        closed_q = closed_q.filter(
            func.coalesce(models.WorkOrder.closed_at, models.WorkOrder.updated_at, models.WorkOrder.created_at)
            >= period_start
        )
    closed_orders = closed_q.all()

    toros_period_revenue = sum((to_decimal(o.grand_total or o.total_cost) for o in closed_orders), Decimal("0.00"))
    toros_period_parts_rev = sum((to_decimal(o.total_parts_amount) for o in closed_orders), Decimal("0.00"))
    toros_period_labor_rev = sum((to_decimal(o.total_labor_amount) for o in closed_orders), Decimal("0.00"))
    toros_period_discount = sum((to_decimal(o.discount_amount) for o in closed_orders), Decimal("0.00"))

    # Dönem içi tahsil edilen tutar: TorosCustomerTransaction(TAHSILAT) + Misafir iş emri peşin tahsilatları
    toros_tx_q = db.query(models.TorosCustomerTransaction).filter(
        models.TorosCustomerTransaction.transaction_type == "TAHSILAT"
    )
    if period_start is not None:
        toros_tx_q = toros_tx_q.filter(models.TorosCustomerTransaction.created_at >= period_start)
    customer_tahsilat_sum = sum((to_decimal(t.amount) for t in toros_tx_q.all()), Decimal("0.00"))

    guest_paid_sum = sum(
        (to_decimal(o.paid_amount) for o in closed_orders if o.toros_customer_id is None),
        Decimal("0.00"),
    )
    toros_period_collected = to_decimal(customer_tahsilat_sum + guest_paid_sum)

    toros_customers = (
        db.query(models.TorosCustomer)
        .filter(models.TorosCustomer.is_deleted == False)
        .all()
    )
    toros_crm_receivable = sum(
        (to_decimal(tc.balance) for tc in toros_customers if to_decimal(tc.balance) > Decimal("0.00")),
        Decimal("0.00"),
    )
    toros_total_receivable = to_decimal(toros_crm_receivable + legacy_toros_receivable)
    toros_vehicles_count = db.query(models.TorosVehicle).count()

    toros_kasa = _get_or_create_toros_kasa(db, create_if_missing=False)
    onpar_kasa = _get_or_create_onpar_kasa(db, create_if_missing=False)
    toros_kasa_bal_dec = to_decimal(toros_kasa.balance if toros_kasa else Decimal("0.00"))
    onpar_kasa_bal_dec = to_decimal(onpar_kasa.balance if onpar_kasa else Decimal("0.00"))
    total_cash_bal_dec = to_decimal(toros_kasa_bal_dec + onpar_kasa_bal_dec)

    toros_stats = TorosExecutiveStats(
        period_revenue=float(to_decimal(toros_period_revenue)),
        period_parts_revenue=float(to_decimal(toros_period_parts_rev)),
        period_labor_revenue=float(to_decimal(toros_period_labor_rev)),
        period_discount_amount=float(to_decimal(toros_period_discount)),
        period_collected_amount=float(toros_period_collected),
        closed_orders_count=len(closed_orders),
        active_work_orders_count=len(active_orders),
        created_count=created_count,
        diagnostics_count=diagnostics_count,
        in_progress_count=in_progress_count,
        awaiting_payment_count=awaiting_payment_count,
        urgent_active_count=urgent_active_count,
        awaiting_payment_amount=float(to_decimal(awaiting_payment_amount)),
        toros_kasa_balance=float(toros_kasa_bal_dec),
        toros_customers_receivable=float(toros_total_receivable),
        toros_customers_count=len(toros_customers),
        toros_vehicles_count=toros_vehicles_count,
    )

    # ------------------------------------------------------------------
    # C. ÇİFT KASA & MAHSUPLAŞMA (INTERCOMPANY VİRMAN - ÇİFT YÖNLÜ) ÖZETİ
    # ------------------------------------------------------------------
    pending_ic_txs = (
        db.query(models.Intercompany_Transaction)
        .filter(models.Intercompany_Transaction.status == "PENDING_SETTLEMENT")
        .order_by(models.Intercompany_Transaction.created_at.desc())
        .all()
    )
    pending_t2o = sum(
        (
            to_decimal(tx.amount)
            for tx in pending_ic_txs
            if (tx.source_company or "").upper() == "TOROS" and (tx.target_company or "").upper() == "ONPAR"
        ),
        Decimal("0.00"),
    )
    pending_o2t = sum(
        (
            to_decimal(tx.amount)
            for tx in pending_ic_txs
            if (tx.source_company or "").upper() == "ONPAR" and (tx.target_company or "").upper() == "TOROS"
        ),
        Decimal("0.00"),
    )
    pending_ic_total = to_decimal(pending_t2o + pending_o2t)
    net_pending_t2o = to_decimal(pending_t2o - pending_o2t)

    settled_ic_all = (
        db.query(models.Intercompany_Transaction)
        .filter(models.Intercompany_Transaction.status == "SETTLED")
        .order_by(models.Intercompany_Transaction.settled_at.desc(), models.Intercompany_Transaction.id.desc())
        .all()
    )
    settled_ic_total = sum((to_decimal(tx.amount) for tx in settled_ic_all), Decimal("0.00"))
    settled_today_total = sum(
        (
            to_decimal(tx.amount)
            for tx in settled_ic_all
            if (_ensure_utc(tx.settled_at or tx.created_at) or now) >= today_start
        ),
        Decimal("0.00"),
    )
    settled_period_total = sum(
        (
            to_decimal(tx.amount)
            for tx in settled_ic_all
            if period_start is None
            or (_ensure_utc(tx.settled_at or tx.created_at) or now) >= period_start
        ),
        Decimal("0.00"),
    )

    toros_net_cash_after_virman = to_decimal(toros_kasa_bal_dec - pending_t2o + pending_o2t)
    onpar_net_cash_after_virman = to_decimal(onpar_kasa_bal_dec + pending_t2o - pending_o2t)

    intercompany_summary = ExecutiveIntercompanySummary(
        toros_kasa_balance=float(toros_kasa_bal_dec),
        onpar_kasa_balance=float(onpar_kasa_bal_dec),
        total_cash_balance=float(total_cash_bal_dec),
        pending_settlement_total=float(to_decimal(pending_ic_total)),
        pending_settlement_count=len(pending_ic_txs),
        pending_toros_to_onpar_total=float(to_decimal(pending_t2o)),
        pending_onpar_to_toros_total=float(to_decimal(pending_o2t)),
        net_pending_toros_to_onpar=float(net_pending_t2o),
        settled_today_total=float(to_decimal(settled_today_total)),
        settled_total=float(to_decimal(settled_ic_total)),
        settled_period_total=float(to_decimal(settled_period_total)),
        toros_net_cash_after_virman=float(toros_net_cash_after_virman),
        onpar_net_cash_after_virman=float(onpar_net_cash_after_virman),
        pending_transactions=[_serialize_intercompany_tx(tx) for tx in pending_ic_txs[:25]],
        recent_settled_transactions=[_serialize_intercompany_tx(tx) for tx in settled_ic_all[:15]],
    )

    # ------------------------------------------------------------------
    # D. KONSOLİDE PATRON KPI'LARI & CANLI DENETİM İZİ
    # ------------------------------------------------------------------
    total_revenue = to_decimal(onpar_period_revenue + toros_period_revenue)
    total_receivables = to_decimal(onpar_customers_receivable + toros_total_receivable)
    # Çift Kasa Korunumu: Virman mahsuplaşmasında para kasalar arası yer değiştirir, toplam nakit pozisyonu değişmez
    net_working_position = to_decimal(
        total_cash_bal_dec + total_receivables - suppliers_payable
    )

    consolidated = ExecutiveConsolidatedKpis(
        total_revenue=float(total_revenue),
        onpar_revenue=float(to_decimal(onpar_period_revenue)),
        toros_revenue=float(to_decimal(toros_period_revenue)),
        intercompany_revenue_eliminated=float(to_decimal(onpar_internal_virman_revenue)),
        toros_kasa_balance=float(toros_kasa_bal_dec),
        onpar_kasa_balance=float(onpar_kasa_bal_dec),
        total_cash_balance=float(total_cash_bal_dec),
        onpar_period_cash_revenue=float(to_decimal(onpar_cash_revenue)),
        pending_virman_total=float(to_decimal(pending_ic_total)),
        pending_virman_count=len(pending_ic_txs),
        settled_virman_total=float(to_decimal(settled_ic_total)),
        settled_today_total=float(to_decimal(settled_today_total)),
        total_receivables=float(total_receivables),
        total_supplier_payables=float(to_decimal(suppliers_payable)),
        net_working_position=float(net_working_position),
    )

    recent_logs = (
        db.query(models.AuditLog)
        .order_by(models.AuditLog.created_at.desc())
        .limit(10)
        .all()
    )
    user_ids = {lg.user_id for lg in recent_logs if lg.user_id is not None}
    users_map: Dict[int, str] = {}
    if user_ids:
        for u in db.query(models.User).filter(models.User.id.in_(user_ids)).all():
            users_map[u.id] = u.username

    recent_activities = [
        ExecutiveActivityItem(
            id=lg.id,
            username=users_map.get(lg.user_id, "Sistem") if lg.user_id else "Sistem",
            action=lg.action,
            entity=lg.entity_name,
            details=lg.details,
            created_at=lg.created_at,
        )
        for lg in recent_logs
    ]

    return ExecutiveDashboardSummary(
        period=period_key,
        generated_at=now,
        consolidated=consolidated,
        onpar=onpar_stats,
        toros=toros_stats,
        intercompany=intercompany_summary,
        recent_activities=recent_activities,
    )


# ==============================================================================
# 2. GET /api/executive/charts/revenue?days=7|30
# ==============================================================================

@executive_router.get("/charts/revenue", response_model=ExecutiveRevenueChartResponse)
def get_executive_revenue_chart(
    days: int = Query(7, description="Zaman aralığı (7 veya 30 gün)"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """
    Son 7 veya 30 gün için günlük bazda Toros Cirosu vs. OnPar Cirosu
    zaman serisi (date, label, toros_total, onpar_total, combined_total) döner.
    """
    if days not in (7, 30):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="days parametresi 7 veya 30 olmalıdır.",
        )

    now = _get_utc_now()
    today_date = now.astimezone(TR_TIMEZONE).date()
    start_dt = (
        datetime(today_date.year, today_date.month, today_date.day, tzinfo=TR_TIMEZONE)
        - timedelta(days=days - 1)
    ).astimezone(timezone.utc)

    sales = (
        db.query(models.SaleRecord)
        .filter(
            models.SaleRecord.is_deleted == False,
            models.SaleRecord.sale_date >= start_dt,
        )
        .all()
    )
    closed_work_orders = (
        db.query(models.WorkOrder)
        .filter(
            models.WorkOrder.status == "CLOSED",
            func.coalesce(models.WorkOrder.closed_at, models.WorkOrder.updated_at, models.WorkOrder.created_at)
            >= start_dt,
        )
        .all()
    )

    onpar_by_day: Dict[str, Decimal] = {}
    toros_by_day: Dict[str, Decimal] = {}
    for i in range(days):
        d_str = (today_date - timedelta(days=days - 1 - i)).isoformat()
        onpar_by_day[d_str] = Decimal("0.00")
        toros_by_day[d_str] = Decimal("0.00")

    for sale in sales:
        if is_toros_virman_sale(sale):
            continue
        dt = _ensure_utc(sale.sale_date)
        if dt:
            key = dt.astimezone(TR_TIMEZONE).date().isoformat()
            if key in onpar_by_day:
                onpar_by_day[key] = to_decimal(onpar_by_day[key] + to_decimal(sale.total_price))

    for wo in closed_work_orders:
        dt = _ensure_utc(wo.closed_at or wo.updated_at or wo.created_at)
        if dt:
            key = dt.astimezone(TR_TIMEZONE).date().isoformat()
            if key in toros_by_day:
                toros_by_day[key] = to_decimal(
                    toros_by_day[key] + to_decimal(wo.grand_total or wo.total_cost)
                )

    points: List[RevenueChartPoint] = []
    toros_sum = Decimal("0.00")
    onpar_sum = Decimal("0.00")

    for i in range(days):
        d_obj = today_date - timedelta(days=days - 1 - i)
        d_str = d_obj.isoformat()
        tr_val = to_decimal(toros_by_day[d_str])
        op_val = to_decimal(onpar_by_day[d_str])
        comb_val = to_decimal(tr_val + op_val)

        toros_sum = to_decimal(toros_sum + tr_val)
        onpar_sum = to_decimal(onpar_sum + op_val)

        label = TR_WEEKDAYS[d_obj.weekday()] if days == 7 else d_obj.strftime("%d.%m")
        points.append(
            RevenueChartPoint(
                date=d_str,
                label=label,
                toros_total=float(tr_val),
                onpar_total=float(op_val),
                combined_total=float(comb_val),
            )
        )

    return ExecutiveRevenueChartResponse(
        days=days,
        toros_period_total=float(toros_sum),
        onpar_period_total=float(onpar_sum),
        combined_period_total=float(to_decimal(toros_sum + onpar_sum)),
        points=points,
    )


# ==============================================================================
# 3. GET /api/executive/alerts
# ==============================================================================

@executive_router.get("/alerts", response_model=ExecutiveAlertsResponse)
def get_executive_alerts(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """
    Patronun anında görmesi gereken 3 kritik aksiyon listesi:
    1. Bekleyen (PENDING_SETTLEMENT) virman işlemleri
    2. Ödeme bekleyen (AWAITING_PAYMENT) Toros iş emirleri
    3. Kritik stok seviyesine düşen OnPar yedek parçaları
    """
    now = _get_utc_now()

    # 1. Bekleyen Virman İşlemleri (TOROS -> ONPAR ve ONPAR -> TOROS her iki yön)
    pending_virmans = (
        db.query(models.Intercompany_Transaction)
        .filter(models.Intercompany_Transaction.status == "PENDING_SETTLEMENT")
        .order_by(models.Intercompany_Transaction.created_at.desc())
        .all()
    )
    pending_virmans_total = sum((to_decimal(tx.amount) for tx in pending_virmans), Decimal("0.00"))

    # 2. Ödeme Bekleyen İş Emirleri (AWAITING_PAYMENT)
    awaiting_orders = (
        db.query(models.WorkOrder)
        .filter(models.WorkOrder.status == "AWAITING_PAYMENT")
        .order_by(models.WorkOrder.updated_at.desc(), models.WorkOrder.id.desc())
        .all()
    )
    awaiting_alerts: List[AwaitingPaymentWorkOrderAlert] = []
    awaiting_total = Decimal("0.00")

    for wo in awaiting_orders:
        plate = wo.vehicle_plate or (wo.vehicle.plate if wo.vehicle else None)
        v_info = f"{wo.vehicle.brand} {wo.vehicle.model}".strip() if wo.vehicle else None
        if wo.toros_customer:
            c_name = wo.toros_customer.full_name
            c_phone = wo.toros_customer.phone
        elif wo.customer:
            c_name = wo.customer.name
            c_phone = wo.customer.phone
        else:
            c_name = (wo.guest_customer_name or "").strip() or "Misafir Müşteri"
            c_phone = wo.guest_customer_phone

        grand = to_decimal(wo.grand_total or wo.total_cost)
        paid = to_decimal(wo.paid_amount)
        rem = to_decimal(max(Decimal("0.00"), grand - paid))
        awaiting_total = to_decimal(awaiting_total + rem)

        awaiting_alerts.append(
            AwaitingPaymentWorkOrderAlert(
                id=wo.id,
                order_number=wo.order_number,
                plate_number=plate,
                vehicle_info=v_info,
                customer_name=c_name,
                customer_phone=c_phone,
                priority=wo.priority or "NORMAL",
                status=wo.status,
                grand_total=float(grand),
                paid_amount=float(paid),
                remaining_amount=float(rem),
                created_at=wo.created_at,
            )
        )

    # 3. Kritik Stok Seviyesine Düşen OnPar Yedek Parçaları
    low_stock_q = db.query(models.SparePart).filter(
        models.SparePart.is_deleted == False,
        models.SparePart.stock_quantity <= models.SparePart.min_stock_alert,
    )
    total_critical_stock_count = low_stock_q.count()
    low_stock_parts = (
        low_stock_q
        .order_by(models.SparePart.stock_quantity.asc(), models.SparePart.name.asc())
        .limit(50)
        .all()
    )
    critical_alerts = [
        CriticalStockPartAlert(
            id=p.id,
            name=p.name,
            brand=p.brand,
            oem_code=p.oem_code,
            barcode=p.barcode,
            stock_quantity=int(p.stock_quantity or 0),
            min_stock_alert=int(p.min_stock_alert or 5),
            sell_price=float(to_decimal(p.sell_price)),
            buy_price=float(to_decimal(p.buy_price)),
        )
        for p in low_stock_parts
    ]

    return ExecutiveAlertsResponse(
        generated_at=now,
        pending_virmans_count=len(pending_virmans),
        pending_virmans_total=float(to_decimal(pending_virmans_total)),
        awaiting_payment_count=len(awaiting_alerts),
        awaiting_payment_total=float(to_decimal(awaiting_total)),
        critical_stock_count=total_critical_stock_count,
        pending_virmans=[_serialize_intercompany_tx(tx) for tx in pending_virmans],
        awaiting_payment_work_orders=awaiting_alerts,
        critical_stock_parts=critical_alerts,
    )


# ==============================================================================
# 4. TEK TUŞLA TOPLU MAHSUPLAŞMA & MANUEL VİRMAN UÇ NOKTALARI
# ==============================================================================

@executive_router.post(
    "/intercompany/settle-all",
    response_model=BulkSettleIntercompanyResponse,
)
def settle_all_pending_intercompany(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """
    Bekleyen tüm şirketler arası virman kayıtlarını (TOROS -> ONPAR ve ONPAR -> TOROS)
    çift kasada atomik mahsuplaştırır ve parça virmanlarını OnPar Satış Defterine işler.
    """
    pending_txs = (
        db.query(models.Intercompany_Transaction)
        .filter(models.Intercompany_Transaction.status == "PENDING_SETTLEMENT")
        .order_by(models.Intercompany_Transaction.id.asc())
        .with_for_update()
        .all()
    )

    now = _get_utc_now()
    toros_kasa = _get_or_create_toros_kasa(db, for_update=True)
    onpar_kasa = _get_or_create_onpar_kasa(db, for_update=True)

    if not pending_txs:
        db.commit()
        return BulkSettleIntercompanyResponse(
            status="NO_PENDING",
            settled_count=0,
            settled_total=0.0,
            toros_to_onpar_settled=0.0,
            onpar_to_toros_settled=0.0,
            net_toros_to_onpar=0.0,
            toros_kasa_new_balance=float(to_decimal(toros_kasa.balance)),
            onpar_kasa_new_balance=float(to_decimal(onpar_kasa.balance)),
            settled_transaction_ids=[],
            timestamp=now,
        )

    t2o_total = Decimal("0.00")
    o2t_total = Decimal("0.00")
    t2o_ids: List[int] = []
    o2t_ids: List[int] = []
    settled_ids: List[int] = []
    t2o_wo_txs: List[models.Intercompany_Transaction] = []

    for tx in pending_txs:
        amt = to_decimal(tx.amount)
        src = (tx.source_company or "TOROS").upper()
        tgt = (tx.target_company or "ONPAR").upper()
        if src == "ONPAR" and tgt == "TOROS":
            o2t_total = to_decimal(o2t_total + amt)
            o2t_ids.append(tx.id)
        else:
            t2o_total = to_decimal(t2o_total + amt)
            t2o_ids.append(tx.id)
            if tx.work_order_id:
                t2o_wo_txs.append(tx)

        tx.status = "SETTLED"
        tx.settled_at = now
        tx.settled_by_user_id = current_user.id
        tx.updated_at = now
        settled_ids.append(tx.id)

    total_settled = to_decimal(t2o_total + o2t_total)
    net_t2o = to_decimal(t2o_total - o2t_total)

    if t2o_total > Decimal("0.00"):
        toros_kasa.balance = to_decimal(to_decimal(toros_kasa.balance) - t2o_total)
        toros_kasa.updated_at = now
        onpar_kasa.balance = to_decimal(to_decimal(onpar_kasa.balance) + t2o_total)
        onpar_kasa.updated_at = now
        record_cash_transaction(
            db,
            kasa=toros_kasa,
            direction="OUT",
            amount=t2o_total,
            transaction_type="INTERCOMPANY_BULK_VIRMAN_OUT",
            payment_method="Virman",
            reference_type="intercompany_bulk",
            reference_id=t2o_ids[0],
            description=f"Toplu Gün Sonu Mahsuplaşma Çıkışı → OnPar Kasası ({len(t2o_ids)} işlem: {t2o_ids})",
            user_id=current_user.id,
            created_at=now,
        )
        record_cash_transaction(
            db,
            kasa=onpar_kasa,
            direction="IN",
            amount=t2o_total,
            transaction_type="INTERCOMPANY_BULK_VIRMAN_IN",
            payment_method="Virman",
            reference_type="intercompany_bulk",
            reference_id=t2o_ids[0],
            description=f"Toplu Gün Sonu Mahsuplaşma Girişi ← Toros Kasası ({len(t2o_ids)} işlem: {t2o_ids})",
            user_id=current_user.id,
            created_at=now,
        )

    if o2t_total > Decimal("0.00"):
        onpar_kasa.balance = to_decimal(to_decimal(onpar_kasa.balance) - o2t_total)
        onpar_kasa.updated_at = now
        toros_kasa.balance = to_decimal(to_decimal(toros_kasa.balance) + o2t_total)
        toros_kasa.updated_at = now
        record_cash_transaction(
            db,
            kasa=onpar_kasa,
            direction="OUT",
            amount=o2t_total,
            transaction_type="INTERCOMPANY_BULK_VIRMAN_OUT",
            payment_method="Virman",
            reference_type="intercompany_bulk",
            reference_id=o2t_ids[0],
            description=f"Toplu Gün Sonu Ters Virman Çıkışı → Toros Kasası ({len(o2t_ids)} işlem: {o2t_ids})",
            user_id=current_user.id,
            created_at=now,
        )
        record_cash_transaction(
            db,
            kasa=toros_kasa,
            direction="IN",
            amount=o2t_total,
            transaction_type="INTERCOMPANY_BULK_VIRMAN_IN",
            payment_method="Virman",
            reference_type="intercompany_bulk",
            reference_id=o2t_ids[0],
            description=f"Toplu Gün Sonu Ters Virman Girişi ← OnPar Kasası ({len(o2t_ids)} işlem: {o2t_ids})",
            user_id=current_user.id,
            created_at=now,
        )

    # GÖREV 1: Mahsuplaşılan TOROS -> ONPAR iş emri parça virmanlarını OnPar Satış Defterine (TOROS_VIRMAN) işle!
    for wtx in t2o_wo_txs:
        linked_wo = (
            db.query(models.WorkOrder)
            .filter(models.WorkOrder.id == wtx.work_order_id)
            .first()
        )
        if linked_wo:
            sync_toros_virman_sales_for_work_order(
                db=db,
                wo=linked_wo,
                user_id=current_user.id,
                now=now,
                intercompany_tx_id=wtx.id,
            )

    db.add(
        models.AuditLog(
            user_id=current_user.id,
            action="INTERCOMPANY_BULK_SETTLED",
            entity_name="intercompany_transactions",
            entity_id=settled_ids[0],
            details=(
                f"[PATRON TOPLU MAHSUP] {len(settled_ids)} virman (Toplam Hacim: {total_settled} TL | "
                f"TOROS->ONPAR: {t2o_total} TL, ONPAR->TOROS: {o2t_total} TL, Net: {net_t2o} TL) "
                f"mahsuplaşıldı. TOROS_KASA: {toros_kasa.balance} TL | ONPAR_KASA: {onpar_kasa.balance} TL"
            ),
            created_at=now,
        )
    )
    db.commit()
    db.refresh(toros_kasa)
    db.refresh(onpar_kasa)

    return BulkSettleIntercompanyResponse(
        status="SUCCESS",
        settled_count=len(settled_ids),
        settled_total=float(total_settled),
        toros_to_onpar_settled=float(t2o_total),
        onpar_to_toros_settled=float(o2t_total),
        net_toros_to_onpar=float(net_t2o),
        toros_kasa_new_balance=float(to_decimal(toros_kasa.balance)),
        onpar_kasa_new_balance=float(to_decimal(onpar_kasa.balance)),
        settled_transaction_ids=settled_ids,
        timestamp=now,
    )


@executive_router.post(
    "/intercompany/manual-virman",
    response_model=ManualVirmanResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_manual_virman(
    payload: ManualVirmanCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Patron manuel kasa transferi (TOROS_TO_ONPAR veya ONPAR_TO_TOROS — çift kasa senkron)."""
    direction = (payload.direction or "TOROS_TO_ONPAR").strip().upper()
    if direction not in ("TOROS_TO_ONPAR", "ONPAR_TO_TOROS"):
        raise HTTPException(
            status_code=400,
            detail="Geçersiz yön. 'TOROS_TO_ONPAR' veya 'ONPAR_TO_TOROS' olmalıdır.",
        )

    now = _get_utc_now()
    amount_dec = to_decimal(payload.amount)
    toros_kasa = _get_or_create_toros_kasa(db, for_update=True)
    onpar_kasa = _get_or_create_onpar_kasa(db, for_update=True)

    if direction == "TOROS_TO_ONPAR":
        source_co, target_co = "TOROS", "ONPAR"
        toros_kasa.balance = to_decimal(to_decimal(toros_kasa.balance) - amount_dec)
        onpar_kasa.balance = to_decimal(to_decimal(onpar_kasa.balance) + amount_dec)
        default_desc = f"Patron Manuel Virman: Toros Kasası → OnPar ({payload.payment_method})"
    else:
        source_co, target_co = "ONPAR", "TOROS"
        onpar_kasa.balance = to_decimal(to_decimal(onpar_kasa.balance) - amount_dec)
        toros_kasa.balance = to_decimal(to_decimal(toros_kasa.balance) + amount_dec)
        default_desc = f"Patron Manuel Kasa Takviyesi: OnPar → Toros Kasası ({payload.payment_method})"

    toros_kasa.updated_at = now
    onpar_kasa.updated_at = now
    desc = (payload.description or "").strip() or default_desc

    tx = models.Intercompany_Transaction(
        source_company=source_co,
        target_company=target_co,
        transaction_type="MANUAL_EXECUTIVE_VIRMAN",
        amount=amount_dec,
        payment_method=payload.payment_method or "Nakit",
        status="SETTLED",
        description=desc,
        created_by_user_id=current_user.id,
        settled_by_user_id=current_user.id,
        settled_at=now,
        created_at=now,
        updated_at=now,
    )
    db.add(tx)
    db.flush()

    if direction == "TOROS_TO_ONPAR":
        record_cash_transaction(
            db,
            kasa=toros_kasa,
            direction="OUT",
            amount=amount_dec,
            transaction_type="MANUAL_VIRMAN_OUT",
            payment_method=payload.payment_method or "Nakit",
            reference_type="intercompany_tx",
            reference_id=tx.id,
            description=f"Manuel Virman #{tx.id} Çıkışı → OnPar Kasası | {desc}",
            user_id=current_user.id,
            created_at=now,
        )
        record_cash_transaction(
            db,
            kasa=onpar_kasa,
            direction="IN",
            amount=amount_dec,
            transaction_type="MANUAL_VIRMAN_IN",
            payment_method=payload.payment_method or "Nakit",
            reference_type="intercompany_tx",
            reference_id=tx.id,
            description=f"Manuel Virman #{tx.id} Girişi ← Toros Kasası | {desc}",
            user_id=current_user.id,
            created_at=now,
        )
    else:
        record_cash_transaction(
            db,
            kasa=onpar_kasa,
            direction="OUT",
            amount=amount_dec,
            transaction_type="MANUAL_VIRMAN_OUT",
            payment_method=payload.payment_method or "Nakit",
            reference_type="intercompany_tx",
            reference_id=tx.id,
            description=f"Manuel Virman #{tx.id} Çıkışı → Toros Kasası | {desc}",
            user_id=current_user.id,
            created_at=now,
        )
        record_cash_transaction(
            db,
            kasa=toros_kasa,
            direction="IN",
            amount=amount_dec,
            transaction_type="MANUAL_VIRMAN_IN",
            payment_method=payload.payment_method or "Nakit",
            reference_type="intercompany_tx",
            reference_id=tx.id,
            description=f"Manuel Virman #{tx.id} Girişi ← OnPar Kasası | {desc}",
            user_id=current_user.id,
            created_at=now,
        )

    db.add(
        models.AuditLog(
            user_id=current_user.id,
            action="MANUAL_EXECUTIVE_VIRMAN",
            entity_name="intercompany_transactions",
            entity_id=tx.id,
            details=(
                f"{source_co} -> {target_co} Manuel Virman: {amount_dec} TL ({payload.payment_method}) | "
                f"TOROS_KASA: {toros_kasa.balance} TL, ONPAR_KASA: {onpar_kasa.balance} TL | {desc}"
            ),
            created_at=now,
        )
    )
    db.commit()
    db.refresh(tx)
    db.refresh(toros_kasa)
    db.refresh(onpar_kasa)

    return ManualVirmanResponse(
        status="SUCCESS",
        transaction=_serialize_intercompany_tx(tx),
        toros_kasa_new_balance=float(to_decimal(toros_kasa.balance)),
        onpar_kasa_new_balance=float(to_decimal(onpar_kasa.balance)),
        message=f"{amount_dec} TL tutarındaki {source_co} → {target_co} kasa transferi kaydedildi.",
    )


@executive_router.get("/cash-transactions", response_model=List[CashTransactionItem])
def list_cash_transactions(
    register_name: Optional[str] = Query(None, description="TOROS_KASA veya ONPAR_KASA"),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    """Her iki şirketin (TOROS_KASA & ONPAR_KASA) kasa hareket defterini döner."""
    q = db.query(models.CashTransaction)
    if register_name and register_name.strip().upper() in ("TOROS_KASA", "ONPAR_KASA"):
        q = q.filter(models.CashTransaction.register_name == register_name.strip().upper())
    rows = q.order_by(models.CashTransaction.created_at.desc(), models.CashTransaction.id.desc()).limit(limit).all()
    return [CashTransactionItem.model_validate(r) for r in rows]
