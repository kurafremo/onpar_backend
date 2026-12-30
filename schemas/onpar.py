"""
On-Par Enterprise ERP - Core Auth, Spare Parts, Sales, Customers, Suppliers & System Schemas
"""

from datetime import datetime
from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator


class UserCreate(BaseModel):
    username: str = Field(..., min_length=3, max_length=50)
    password: str = Field(..., min_length=6, max_length=128)
    email: Optional[str] = None
    role: str = "parts_sales"
    master_key: Optional[str] = None


class UserResponse(BaseModel):
    id: int
    username: str
    email: Optional[str] = None
    role: str
    is_active: bool
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


class UserStatusUpdate(BaseModel):
    is_active: bool


class Token(BaseModel):
    access_token: str
    refresh_token: Optional[str] = None
    token_type: str
    user_info: UserResponse


class RefreshTokenRequest(BaseModel):
    refresh_token: str = Field(..., min_length=10)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=6, max_length=128)


class BrandRenameRequest(BaseModel):
    old_brand: str = Field(..., min_length=1, max_length=100)
    new_brand: str = Field(..., min_length=1, max_length=100)


class BarcodeSelection(BaseModel):
    """Yeni parça kaydında çözümleyici adayı hakkındaki karar.

    selected_rank None: adaylar gösterildi ama hiçbiri kullanılmadı (önbelleğe yazılmaz).
    """
    selected_rank: Optional[int] = Field(None, ge=1, le=5)
    resolved_code: Optional[str] = Field(None, max_length=100)  # adayların üretildiği barkod / kod
    candidate: Optional[Dict[str, Any]] = None                  # seçilen (veya 1. sıradaki) ham aday
    was_corrected: Optional[bool] = None                        # aday gönderildiyse sunucu kendisi hesaplar


class SparePartCreate(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    barcode: Optional[str] = None
    name: str = Field(..., min_length=2, max_length=200)
    brand: Optional[str] = None
    category: Optional[str] = None
    model: Optional[str] = None
    compatible_vehicles: Optional[Union[List[str], str]] = None
    oem_code: Optional[str] = None
    stock_quantity: int = Field(0, ge=0, le=1_000_000)
    buy_price: float = Field(0.0, ge=0.0, le=10_000_000.0)
    sell_price: float = Field(0.0, ge=0.0, le=10_000_000.0)
    location: Optional[str] = None
    min_stock_alert: int = Field(5, ge=0, le=100_000)
    supplier_id: Optional[int] = None
    supplier_name: Optional[str] = None
    barcode_selection: Optional[BarcodeSelection] = None


class SparePartResponse(BaseModel):
    id: int
    barcode: Optional[str] = None
    name: str
    brand: Optional[str] = None
    category: Optional[str] = None
    model: Optional[str] = None
    compatible_vehicles: Optional[Union[List[str], str]] = None
    oem_code: Optional[str] = None
    stock_quantity: int = 0
    buy_price: float = 0.0
    sell_price: float = 0.0
    location: Optional[str] = None
    min_stock_alert: int = 5
    critical_stock_level: Optional[int] = None
    supplier_id: Optional[int] = None
    supplier_name: Optional[str] = None
    is_opportunity: bool = False
    needs_manual_review: bool = False
    proposed_buy_price: Optional[float] = None
    is_deleted: bool = False
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="after")
    def sync_fields(self):
        if not self.compatible_vehicles and self.model:
            self.compatible_vehicles = self.model
        if not self.model and self.compatible_vehicles:
            if isinstance(self.compatible_vehicles, list):
                self.model = ", ".join(self.compatible_vehicles)
            else:
                self.model = str(self.compatible_vehicles)
        if self.critical_stock_level is None and self.min_stock_alert is not None:
            self.critical_stock_level = self.min_stock_alert
        elif self.min_stock_alert is None and self.critical_stock_level is not None:
            self.min_stock_alert = self.critical_stock_level
        return self


class SaleCreate(BaseModel):
    spare_part_id: int
    quantity: int = Field(..., gt=0)
    # Sadece bu satış için özel birim fiyat (katalog fiyatı değişmez). None -> katalog satış fiyatı
    unit_price: Optional[float] = Field(None, ge=0, le=10_000_000)
    customer_id: Optional[int] = None
    payment_method: str = "Nakit"
    note: Optional[str] = None
    vehicle_plate: Optional[str] = Field(None, max_length=20)
    buyer_name: Optional[str] = Field(None, max_length=150)
    # Satır indirimi: PERCENT (%) veya AMOUNT (₺)
    line_discount_mode: Optional[str] = None
    line_discount_value: Optional[float] = Field(None, ge=0, le=10_000_000)
    allow_below_cost: Optional[bool] = False


class SaleUpdate(SaleCreate):
    """Satış düzenleme. `reason` personelde zorunludur; eski yönetici istemcileri göndermeyebilir."""
    reason: Optional[str] = Field(None, max_length=500)


class SalePaymentSplit(BaseModel):
    payment_method: str = "Nakit"
    amount: float = Field(..., ge=0, le=10_000_000)


class SaleBulkCreate(BaseModel):
    items: List[SaleCreate]
    # Sepet geneli plaka/alıcı: kalemde ayrıca verilmemişse tüm kalemlere uygulanır
    vehicle_plate: Optional[str] = Field(None, max_length=20)
    buyer_name: Optional[str] = Field(None, max_length=150)
    # 3 Modlu Genel İndirim / Anlaşılan Son Tutar: PERCENT, AMOUNT, FINAL_TOTAL
    discount_mode: Optional[str] = None
    discount_value: Optional[float] = Field(None, ge=0, le=10_000_000)
    # Karma ödeme (Nakit + Kart + Havale) ve kısmi tahsilat (kalan cariye)
    payments: Optional[List[SalePaymentSplit]] = None
    customer_id: Optional[int] = None
    allow_below_cost: Optional[bool] = False


class SaleAdjustRequest(BaseModel):
    """Patron: Tamamlanmış satışın tutarını/iskontosunu sonradan düzelt."""
    new_total: float = Field(..., ge=0, le=10_000_000)
    note: str = Field(..., min_length=3, max_length=500)


class PlateSuggestion(BaseModel):
    plate: str
    display_plate: str
    source: str  # "ONPAR_SALE" | "TOROS_VEHICLE"
    vehicle_info: Optional[str] = None
    customer_name: Optional[str] = None
    last_sale_at: Optional[datetime] = None
    sale_count: int = 0
    has_active_work_order: bool = False
    active_work_order_id: Optional[int] = None
    active_work_order_number: Optional[str] = None


class SaleResponse(BaseModel):
    id: int
    spare_part_id: Optional[int]
    part_name: str
    quantity: int
    unit_price: float
    total_price: float
    sale_date: datetime
    payment_method: str
    sale_type: str = "RETAIL"
    work_order_id: Optional[int] = None
    work_order_number: Optional[str] = None
    vehicle_plate: Optional[str] = None
    buyer_name: Optional[str] = None
    customer_id: Optional[int] = None
    note: Optional[str] = None
    list_unit_price: Optional[float] = None
    discount_amount: Optional[float] = None
    credit_amount: Optional[float] = None
    unit_buy_price: Optional[float] = None
    model_config = ConfigDict(from_attributes=True)


class SaleHistorySummary(BaseModel):
    """Filtreye uyan bütün satışların toplamı (sayfa sınırından bağımsız)."""
    sale_count: int = 0
    total_amount: float = 0.0
    total_discount: float = 0.0  # net: satırdaki negatif iskonto (ek ücret) düşülmüştür


class SaleHistoryPage(BaseModel):
    items: List[SaleResponse]
    total: int
    limit: int
    offset: int
    has_more: bool
    summary: SaleHistorySummary


class SupplierCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=150)
    contact_info: Optional[str] = None
    b2b_website: Optional[str] = None
    contact_person: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    address: Optional[str] = None
    tax_number: Optional[str] = None
    tax_office: Optional[str] = None
    iban: Optional[str] = None
    bank_name: Optional[str] = None
    balance: Optional[float] = 0.0
    note: Optional[str] = None
    notes: Optional[str] = None


class SupplierResponse(SupplierCreate):
    id: int
    name: str
    contact_info: Optional[str] = None
    b2b_website: Optional[str] = None
    balance: float = 0.0
    iban: Optional[str] = None
    bank_name: Optional[str] = None
    is_deleted: bool = False
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    model_config = ConfigDict(from_attributes=True)


class SupplierTransactionCreate(BaseModel):
    transaction_type: str = Field(..., description="ODEME, MAL_ALIMI, IADE, DEVIR")
    amount: float = Field(..., gt=0)
    payment_method: Optional[str] = "Nakit"
    document_no: Optional[str] = None
    description: Optional[str] = None


class SupplierStockInItem(BaseModel):
    part_id: Optional[int] = None
    name: Optional[str] = None
    barcode: Optional[str] = None
    oem_code: Optional[str] = None
    brand: Optional[str] = None
    quantity: int = Field(..., gt=0)
    buy_price: float = Field(..., ge=0)
    sell_price: Optional[float] = None


class SupplierStockInRequest(BaseModel):
    items: List[SupplierStockInItem]
    document_no: Optional[str] = None
    payment_method: Optional[str] = "Açık Hesap"
    description: Optional[str] = None


class DeviceTokenCreate(BaseModel):
    token: str = Field(..., min_length=10)
    platform: str = "android"


class SmartBarcodeRequest(BaseModel):
    barcode: str
    prompt_hint: Optional[str] = None
    # True: yerel katalog / onaylı önbellekte sonuç olsa da web araması yapılır
    web_search: Optional[bool] = None


class CustomerBase(BaseModel):
    name: str
    company_name: Optional[str] = None
    phone: Optional[str] = None
    tax_number: Optional[str] = None
    tax_office: Optional[str] = None
    address: Optional[str] = None
    notes: Optional[str] = None
    toros_balance: Optional[float] = 0.0
    onpar_balance: Optional[float] = 0.0


class CustomerCreate(CustomerBase):
    pass


class CustomerResponse(CustomerBase):
    id: int
    toros_balance: float = 0.0
    onpar_balance: float = 0.0
    balance: float = 0.0
    is_deleted: bool
    created_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class BalanceAdjustRequest(BaseModel):
    new_balance: Optional[float] = Field(None, ge=-10_000_000, le=10_000_000)
    delta: Optional[float] = Field(None, ge=-10_000_000, le=10_000_000)
    note: str = Field(..., min_length=3, max_length=500)
    ledger_type: Optional[str] = "ONPAR"


class DiscountPolicy(BaseModel):
    staff_max_discount_percent: Optional[float] = Field(None, ge=0, le=100)
    show_discount_on_documents: Optional[bool] = True


class TransactionCreate(BaseModel):
    discount_amount: Optional[float] = Field(None, ge=0, le=10_000_000)
    amount: float
    description: Optional[str] = None
    transaction_type: str = "TAHSILAT"
    ledger_type: str = "ONPAR"
    payment_method: str = "Nakit"
    target_register: Optional[str] = None
