"""
On-Par Enterprise ERP - Faz 6: Patron Ekranı (Executive Dashboard) Pydantic Şemaları
Toros Tamirhane, OnPar Yedek Parça, Gelir Karşılaştırma Grafikleri (7/30 Gün),
Kritik Aksiyon Uyarıları ve Çift Kasa / Intercompany Virman Konsolide Şemaları.
"""

from datetime import datetime
from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field


class ExecutiveConsolidatedKpis(BaseModel):
    total_revenue: float = 0.0
    onpar_revenue: float = 0.0
    toros_revenue: float = 0.0
    intercompany_revenue_eliminated: float = 0.0
    toros_kasa_balance: float = 0.0
    onpar_kasa_balance: float = 0.0
    total_cash_balance: float = 0.0
    onpar_period_cash_revenue: float = 0.0
    pending_virman_total: float = 0.0
    pending_virman_count: int = 0
    settled_virman_total: float = 0.0
    settled_today_total: float = 0.0
    total_receivables: float = 0.0
    total_supplier_payables: float = 0.0
    net_working_position: float = 0.0


class OnparExecutiveStats(BaseModel):
    period_revenue: float = 0.0
    gross_period_revenue: float = 0.0
    internal_virman_revenue: float = 0.0
    internal_virman_sales_count: int = 0
    period_cash_revenue: float = 0.0
    period_credit_revenue: float = 0.0
    period_sales_count: int = 0
    period_items_sold: int = 0
    estimated_gross_profit: float = 0.0
    total_parts_count: int = 0
    critical_stock_count: int = 0
    out_of_stock_count: int = 0
    low_stock_total_count: int = 0
    inventory_cost_value: float = 0.0
    inventory_retail_value: float = 0.0
    customers_receivable: float = 0.0
    suppliers_payable: float = 0.0
    pending_price_approvals_count: int = 0
    active_opportunities_count: int = 0
    payment_breakdown: Dict[str, float] = Field(default_factory=dict)


class TorosExecutiveStats(BaseModel):
    period_revenue: float = 0.0
    period_parts_revenue: float = 0.0
    period_labor_revenue: float = 0.0
    period_discount_amount: float = 0.0
    period_collected_amount: float = 0.0
    closed_orders_count: int = 0
    active_work_orders_count: int = 0
    created_count: int = 0
    diagnostics_count: int = 0
    in_progress_count: int = 0
    awaiting_payment_count: int = 0
    urgent_active_count: int = 0
    awaiting_payment_amount: float = 0.0
    toros_kasa_balance: float = 0.0
    toros_customers_receivable: float = 0.0
    toros_customers_count: int = 0
    toros_vehicles_count: int = 0


class ExecutiveIntercompanyTxItem(BaseModel):
    id: int
    source_company: str
    target_company: str
    transaction_type: str
    customer_id: Optional[int] = None
    customer_name: Optional[str] = None
    work_order_id: Optional[int] = None
    work_order_number: Optional[str] = None
    amount: float = 0.0
    payment_method: str = "Nakit"
    status: str
    description: Optional[str] = None
    created_by_username: Optional[str] = None
    settled_by_username: Optional[str] = None
    settled_at: Optional[datetime] = None
    created_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class ExecutiveIntercompanySummary(BaseModel):
    toros_kasa_balance: float = 0.0
    onpar_kasa_balance: float = 0.0
    total_cash_balance: float = 0.0
    pending_settlement_total: float = 0.0
    pending_settlement_count: int = 0
    pending_toros_to_onpar_total: float = 0.0
    pending_onpar_to_toros_total: float = 0.0
    net_pending_toros_to_onpar: float = 0.0
    settled_today_total: float = 0.0
    settled_total: float = 0.0
    settled_period_total: float = 0.0
    toros_net_cash_after_virman: float = 0.0
    onpar_net_cash_after_virman: float = 0.0
    pending_transactions: List[ExecutiveIntercompanyTxItem] = Field(default_factory=list)
    recent_settled_transactions: List[ExecutiveIntercompanyTxItem] = Field(default_factory=list)


class ExecutiveActivityItem(BaseModel):
    id: int
    username: str
    action: str
    entity: str
    details: Optional[str] = None
    created_at: Optional[datetime] = None


class ExecutiveDashboardSummary(BaseModel):
    period: str = "today"
    generated_at: datetime
    consolidated: ExecutiveConsolidatedKpis
    onpar: OnparExecutiveStats
    toros: TorosExecutiveStats
    intercompany: ExecutiveIntercompanySummary
    recent_activities: List[ExecutiveActivityItem] = Field(default_factory=list)


# ==============================================================================
# GET /api/executive/charts/revenue?days=7|30 ŞEMALARI
# ==============================================================================

class RevenueChartPoint(BaseModel):
    date: str  # YYYY-MM-DD
    label: str  # 7 gün: Pzt..Paz | 30 gün: dd.MM
    toros_total: float = 0.0
    onpar_total: float = 0.0
    combined_total: float = 0.0


class ExecutiveRevenueChartResponse(BaseModel):
    days: int = 7
    toros_period_total: float = 0.0
    onpar_period_total: float = 0.0
    combined_period_total: float = 0.0
    points: List[RevenueChartPoint] = Field(default_factory=list)


# ==============================================================================
# GET /api/executive/alerts ŞEMALARI
# ==============================================================================

class AwaitingPaymentWorkOrderAlert(BaseModel):
    id: int
    order_number: str
    plate_number: Optional[str] = None
    vehicle_info: Optional[str] = None
    customer_name: str = "Misafir Müşteri"
    customer_phone: Optional[str] = None
    priority: str = "NORMAL"
    status: str = "AWAITING_PAYMENT"
    grand_total: float = 0.0
    paid_amount: float = 0.0
    remaining_amount: float = 0.0
    created_at: Optional[datetime] = None


class CriticalStockPartAlert(BaseModel):
    id: int
    name: str
    brand: Optional[str] = None
    oem_code: Optional[str] = None
    barcode: Optional[str] = None
    stock_quantity: int = 0
    min_stock_alert: int = 5
    sell_price: float = 0.0
    buy_price: float = 0.0


class ExecutiveAlertsResponse(BaseModel):
    generated_at: datetime
    pending_virmans_count: int = 0
    pending_virmans_total: float = 0.0
    awaiting_payment_count: int = 0
    awaiting_payment_total: float = 0.0
    critical_stock_count: int = 0
    pending_virmans: List[ExecutiveIntercompanyTxItem] = Field(default_factory=list)
    awaiting_payment_work_orders: List[AwaitingPaymentWorkOrderAlert] = Field(default_factory=list)
    critical_stock_parts: List[CriticalStockPartAlert] = Field(default_factory=list)


# ==============================================================================
# MAHSUPLAŞMA & MANUEL VİRMAN ŞEMALARI
# ==============================================================================

class BulkSettleIntercompanyResponse(BaseModel):
    status: str = "SUCCESS"
    settled_count: int = 0
    settled_total: float = 0.0
    toros_to_onpar_settled: float = 0.0
    onpar_to_toros_settled: float = 0.0
    net_toros_to_onpar: float = 0.0
    toros_kasa_new_balance: float = 0.0
    onpar_kasa_new_balance: float = 0.0
    settled_transaction_ids: List[int] = Field(default_factory=list)
    timestamp: datetime


class ManualVirmanCreate(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    direction: Literal["TOROS_TO_ONPAR", "ONPAR_TO_TOROS"] = Field(
        default="TOROS_TO_ONPAR",
        description="TOROS_TO_ONPAR veya ONPAR_TO_TOROS",
    )
    amount: float = Field(..., gt=0, le=10_000_000, description="Virman / Kasa transfer tutarı (TL)")
    payment_method: str = Field(default="Nakit", description="Nakit, Havale/EFT, Kredi Kartı")
    description: Optional[str] = Field(None, max_length=500, description="Açıklama")


class CashTransactionItem(BaseModel):
    id: int
    register_name: str
    direction: str
    amount: float = 0.0
    balance_after: float = 0.0
    transaction_type: str
    payment_method: str = "Nakit"
    reference_type: Optional[str] = None
    reference_id: Optional[int] = None
    description: Optional[str] = None
    user_id: Optional[int] = None
    created_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class ManualVirmanResponse(BaseModel):
    status: str = "SUCCESS"
    transaction: ExecutiveIntercompanyTxItem
    toros_kasa_new_balance: float = 0.0
    onpar_kasa_new_balance: float = 0.0
    message: str
