"""
On-Par Enterprise ERP - Toros (Tamirhane / Bağımsız Servis CRM) Pydantic Schemas
Faz 5.5: TorosCustomer (toros_customers), TorosVehicle (toros_vehicles),
Akıllı Plaka Lookup, Plaka Servis Geçmişi & Profesyonel Araç Kabul Şemaları.
"""

from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Optional, List
from datetime import datetime
from decimal import Decimal
from enum import Enum


class WorkOrderStatus(str, Enum):
    CREATED = "CREATED"                     # İş Emri Açıldı / Araç Kabul
    DIAGNOSTICS = "DIAGNOSTICS"             # Ekspertiz / Arıza Tespiti
    IN_PROGRESS = "IN_PROGRESS"             # Tamirde / Usta Çalışıyor
    AWAITING_PAYMENT = "AWAITING_PAYMENT"   # İş Bitti / Ödeme & Onay Bekliyor
    CLOSED = "CLOSED"                       # Teslim Edildi / Fatura Kesildi
    CANCELLED = "CANCELLED"                 # İptal Edildi


class WorkOrderItemType(str, Enum):
    PART = "PART"                           # On-Par Yedek Parça (Stoktan İç Talep ile düşer)
    LABOR = "LABOR"                         # Usta İşçiliği


class WorkOrderPriority(str, Enum):
    NORMAL = "NORMAL"
    URGENT = "URGENT"


class TorosCustomerType(str, Enum):
    INDIVIDUAL = "INDIVIDUAL"               # Bireysel Araç Sahibi
    COMPANY = "COMPANY"                     # Şirket / Kurumsal / Filo


# ==============================================================================
# 0. TOROS MÜŞTERİSİ (toros_customers - BAĞIMSIZ SERVİS CRM) ŞEMALARI
# ==============================================================================

class TorosCustomerBase(BaseModel):
    customer_type: str = Field(default="INDIVIDUAL", description="INDIVIDUAL (Bireysel) veya COMPANY (Şirket)")
    full_name: str = Field(..., min_length=1, description="Ad Soyad veya Şirket Unvanı")
    phone: Optional[str] = Field(None, description="Birincil Telefon Numarası")
    secondary_phone: Optional[str] = Field(None, description="İkincil Telefon Numarası")
    tax_number: Optional[str] = Field(None, description="TCKN / VKN (Opsiyonel)")
    tax_office: Optional[str] = Field(None, description="Vergi Dairesi (Opsiyonel)")
    email: Optional[str] = Field(None, description="E-posta (Opsiyonel)")
    company_name: Optional[str] = Field(None, description="Ek Şirket / Filo Bilgisi (Opsiyonel)")
    address: Optional[str] = Field(None, description="Adres (Opsiyonel)")
    notes: Optional[str] = Field(None, description="Müşteri Özel Notları")
    linked_onpar_customer_id: Optional[int] = Field(
        None,
        description="Opsiyonel OnPar Yedek Parça Cari ID köprüsü (Çift Kasa Virman uyumluluğu)"
    )

    @model_validator(mode="after")
    def normalize_customer_type(self):
        raw = (self.customer_type or "INDIVIDUAL").strip().upper()
        if raw == "CORPORATE":
            raw = "COMPANY"
        if raw not in ("INDIVIDUAL", "COMPANY"):
            raw = "INDIVIDUAL"
        self.customer_type = raw
        return self


class TorosCustomerCreate(TorosCustomerBase):
    pass


class TorosCustomerUpdate(BaseModel):
    customer_type: Optional[str] = None
    full_name: Optional[str] = None
    phone: Optional[str] = None
    secondary_phone: Optional[str] = None
    tax_number: Optional[str] = None
    tax_office: Optional[str] = None
    email: Optional[str] = None
    company_name: Optional[str] = None
    address: Optional[str] = None
    notes: Optional[str] = None
    linked_onpar_customer_id: Optional[int] = None
    unlink_onpar_customer: Optional[bool] = False


class TorosCustomerTransactionCreate(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    transaction_type: str = Field(..., description="TAHSILAT, BORCLANDIRMA veya IADE")
    amount: float = Field(..., gt=0, le=10_000_000, description="Tutar (TL)")
    payment_method: str = Field(default="Nakit", description="Nakit, Kredi Kartı, Havale/EFT")
    target_register: str = Field(default="TOROS_KASA", description="Tahsilat kasası: TOROS_KASA veya ONPAR_KASA")
    work_order_id: Optional[int] = Field(None, description="Varsa ilişkili İş Emri ID")
    description: Optional[str] = Field(None, max_length=500, description="Açıklama")
    discount_amount: Optional[float] = Field(
        None, ge=0, le=10_000_000,
        description="TAHSILAT'ta İskonto / Yuvarlama (₺): kasaya girmez, cari bakiyeden düşer",
    )


class BalanceAdjustRequest(BaseModel):
    """Patron: Cari Bakiye Düzelt (Borç/Alacak Ayarla). new_balance VEYA delta verilir; not zorunlu."""
    model_config = ConfigDict(allow_inf_nan=False)
    new_balance: Optional[float] = Field(None, ge=-10_000_000, le=10_000_000)
    delta: Optional[float] = Field(None, ge=-10_000_000, le=10_000_000)
    note: str = Field(..., min_length=3, max_length=500, description="Zorunlu açıklama")
    ledger_type: Optional[str] = Field(None, description="OnPar carisi için ONPAR veya TOROS")


class TorosCustomerTransactionResponse(BaseModel):
    id: int
    toros_customer_id: int
    work_order_id: Optional[int] = None
    work_order_number: Optional[str] = None
    transaction_type: str
    amount: float = 0.0
    payment_method: str = "Nakit"
    target_register: Optional[str] = "TOROS_KASA"
    toros_kasa_new_balance: Optional[float] = None
    onpar_kasa_new_balance: Optional[float] = None
    intercompany_transaction_id: Optional[int] = None
    description: Optional[str] = None
    user_id: Optional[int] = None
    created_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class TorosCustomerResponse(TorosCustomerBase):
    id: int
    balance: float = 0.0
    is_deleted: bool = False
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    # Zenginleştirilmiş CRM özet alanları
    vehicle_count: int = 0
    work_order_count: int = 0
    plates: List[str] = Field(default_factory=list)
    linked_onpar_customer_name: Optional[str] = None
    linked_onpar_balance: float = 0.0

    model_config = ConfigDict(from_attributes=True)


class TorosMechanicResponse(BaseModel):
    id: int
    username: str
    role: str

    model_config = ConfigDict(from_attributes=True)


# ==============================================================================
# 1. TOROS ARAÇ (toros_vehicles) & PLAKA LOOKUP / GEÇMİŞ ŞEMALARI
# ==============================================================================

class TorosVehicleCreate(BaseModel):
    plate: Optional[str] = Field(None, description="Araç Plakası (Örn: 34 ABC 123)")
    plate_number: Optional[str] = Field(None, description="Araç Plakası (Alternatif alan)")
    toros_customer_id: Optional[int] = Field(None, description="Bağlı Toros Müşteri ID (Opsiyonel)")
    brand: str = Field(..., description="Araç Markası")
    model: str = Field(..., description="Araç Modeli")
    year: Optional[int] = Field(None, description="Model Yılı")
    model_year: Optional[int] = Field(None, description="Model Yılı (Alternatif alan)")
    vin: Optional[str] = Field(None, description="Şasi No (VIN - Opsiyonel)")
    vin_number: Optional[str] = Field(None, description="Şasi No (Alternatif alan)")
    engine_code: Optional[str] = Field(None, description="Motor Kodu (Opsiyonel)")
    fuel_type: Optional[str] = Field(None, description="Benzin/Dizel/LPG/Hibrit/Elektrik")
    color: Optional[str] = Field(None, description="Renk (Opsiyonel)")
    last_km: Optional[int] = Field(default=0, description="Son Bilinen KM")
    mileage: Optional[int] = Field(None, description="Son Bilinen KM (Alternatif alan)")
    notes: Optional[str] = Field(None, description="Araç Notları")

    @model_validator(mode="after")
    def sync_fields(self):
        p = (self.plate or self.plate_number or "").strip()
        if not p:
            raise ValueError("Plaka (plate) zorunludur.")
        self.plate = p
        self.plate_number = p
        if self.year is None and self.model_year is not None:
            self.year = self.model_year
        if self.vin is None and self.vin_number is not None:
            self.vin = self.vin_number
        if (self.last_km is None or self.last_km == 0) and self.mileage is not None:
            self.last_km = self.mileage
        return self


class TorosVehicleUpdate(BaseModel):
    plate: Optional[str] = Field(None, description="Yeni plaka (otomatik büyük harf/boşluksuz)")
    plate_number: Optional[str] = None
    toros_customer_id: Optional[int] = None
    unlink_customer: Optional[bool] = Field(None, description="True ise araç sahibinden ayrılır")
    transfer_note: Optional[str] = Field(None, max_length=500, description="Sahip devri notu")
    brand: Optional[str] = None
    model: Optional[str] = None
    year: Optional[int] = None
    model_year: Optional[int] = None
    vin: Optional[str] = None
    vin_number: Optional[str] = None
    engine_code: Optional[str] = None
    fuel_type: Optional[str] = None
    color: Optional[str] = None
    last_km: Optional[int] = None
    mileage: Optional[int] = None
    notes: Optional[str] = None


class VehicleWorkOrderBrief(BaseModel):
    id: int
    order_number: str
    status: str
    priority: str = "NORMAL"
    service_type: Optional[str] = None
    complaints: Optional[str] = None
    diagnosis: Optional[str] = None
    mileage_in: Optional[int] = None
    grand_total: float = 0.0
    payment_status: str = "UNPAID"
    created_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    next_service_km: Optional[int] = None

    model_config = ConfigDict(from_attributes=True)


class TorosVehicleResponse(BaseModel):
    id: int
    plate: str
    plate_number: Optional[str] = None
    toros_customer_id: Optional[int] = None
    brand: str
    model: str
    year: Optional[int] = None
    model_year: Optional[int] = None
    vin: Optional[str] = None
    vin_number: Optional[str] = None
    engine_code: Optional[str] = None
    fuel_type: Optional[str] = None
    color: Optional[str] = None
    last_km: int = 0
    mileage: int = 0
    notes: Optional[str] = None
    is_deleted: bool = False
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    # Zenginleştirilmiş bilgiler
    toros_customer_name: Optional[str] = None
    toros_customer_phone: Optional[str] = None
    toros_customer_type: Optional[str] = None
    work_order_count: int = 0
    last_service_date: Optional[datetime] = None
    recent_work_orders: List[VehicleWorkOrderBrief] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class VehicleLookupResponse(BaseModel):
    """GET /api/toros/vehicles/lookup/{plate} yanıt modeli."""
    found: bool = False
    plate: str
    vehicle: Optional[TorosVehicleResponse] = None
    toros_customer: Optional[TorosCustomerResponse] = None
    last_work_order: Optional[VehicleWorkOrderBrief] = None
    total_visits: int = 0
    last_km: Optional[int] = None
    last_visit_at: Optional[datetime] = None


# ==============================================================================
# 2. İŞ EMRİ KALEMLERİ (WORK ORDER ITEMS) ŞEMALARI
# ==============================================================================

class WorkOrderItemCreate(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    item_type: WorkOrderItemType = Field(..., description="'PART' (Yedek Parça) veya 'LABOR' (İşçilik)")
    spare_part_id: Optional[int] = Field(None, description="Sadece PART ise On-Par yedek parça ID'si")
    product_id: Optional[int] = Field(None, description="Sadece PART ise On-Par yedek parça ID'si")
    description: str = Field(..., min_length=1, max_length=255, description="İşçilik veya Parça adı/açıklaması")
    quantity: float = Field(default=1.0, gt=0, le=100_000, description="Adet veya Çalışılan Saat")
    unit_price: float = Field(default=0.0, ge=0, le=10_000_000, description="Birim Fiyat")

    @model_validator(mode="after")
    def sync_part_ids(self):
        if self.spare_part_id is not None and self.product_id is None:
            self.product_id = self.spare_part_id
        elif self.product_id is not None and self.spare_part_id is None:
            self.spare_part_id = self.product_id
        return self


class WorkOrderItemResponse(BaseModel):
    id: int
    work_order_id: int
    item_type: str
    spare_part_id: Optional[int] = None
    product_id: Optional[int] = None
    description: str
    quantity: float
    unit_price: float
    total_price: float
    unit_cost: Optional[float] = None
    stock_deducted: bool
    created_at: Optional[datetime] = None
    oem_code: Optional[str] = None
    barcode: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="after")
    def sync_response_part_ids(self):
        if self.spare_part_id is not None and self.product_id is None:
            self.product_id = self.spare_part_id
        elif self.product_id is not None and self.spare_part_id is None:
            self.spare_part_id = self.product_id
        return self


class WorkOrderItemUpdate(BaseModel):
    """Kalem bazlı fiyat/adet/indirim düzenleme (sadece bu iş emri için; katalog fiyatı değişmez)."""
    model_config = ConfigDict(allow_inf_nan=False)
    description: Optional[str] = Field(None, min_length=1, max_length=255)
    quantity: Optional[float] = Field(None, gt=0, le=100_000)
    unit_price: Optional[float] = Field(None, ge=0, le=10_000_000)
    discount_mode: Optional[str] = Field(None, description="PERCENT veya AMOUNT (satır indirimi)")
    discount_value: Optional[float] = Field(None, ge=0, le=10_000_000)
    allow_below_cost: Optional[bool] = False


class WorkOrderPricingUpdate(BaseModel):
    """3 Modlu Genel İndirim & Bakiye Düzeltme: PERCENT (%), AMOUNT (₺), FINAL_TOTAL (anlaşılan son tutar)."""
    model_config = ConfigDict(allow_inf_nan=False)
    mode: str = Field(..., description="PERCENT, AMOUNT veya FINAL_TOTAL")
    value: float = Field(..., ge=0, le=10_000_000)
    note: Optional[str] = Field(None, max_length=500, description="Düzeltme açıklaması (Audit Log)")
    allow_below_cost: Optional[bool] = False


class PaymentSplit(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    payment_method: str = Field(default="Nakit")
    amount: float = Field(..., ge=0, le=10_000_000)
    target_register: Optional[str] = None


# ==============================================================================
# 3. İŞ EMİRLERİ (WORK ORDERS) ŞEMALARI
# ==============================================================================

class WorkOrderCreate(BaseModel):
    # Plaka zorunlu (plate / plate_number / vehicle_plate hepsini kabul eder)
    plate: Optional[str] = Field(None, description="Araç Plakası (Zorunlu)")
    plate_number: Optional[str] = Field(None, description="Araç Plakası (Alternatif)")
    vehicle_plate: Optional[str] = Field(None, description="Araç Plakası (Alternatif)")

    # Müşteri seçimi TAMAMEN OPSİYONEL!
    toros_customer_id: Optional[int] = Field(None, description="Bağımsız Toros Müşteri ID (Opsiyonel)")
    service_customer_id: Optional[int] = Field(None, description="Alternatif Toros Müşteri ID")
    customer_id: Optional[int] = Field(None, description="Eski/Opsiyonel OnPar Müşteri ID")

    # Satır içi hızlı yeni müşteri oluşturma (opsiyonel)
    new_customer_name: Optional[str] = None
    new_customer_phone: Optional[str] = None
    new_customer_type: Optional[str] = "INDIVIDUAL"
    new_customer_tax_number: Optional[str] = None
    new_customer_email: Optional[str] = None
    save_as_customer: bool = True

    # Misafir / Hızlı Kabul
    guest_customer_name: Optional[str] = None
    guest_customer_phone: Optional[str] = None

    assigned_mechanic_id: Optional[int] = Field(None, description="Atanan Usta (User ID)")
    complaint: Optional[str] = Field(None, description="Müşteri Şikayeti / Arıza Bildirimi")
    complaints: Optional[str] = Field(None, description="Müşteri Şikayetleri")
    mileage_in: Optional[int] = Field(None, description="Giriş Kilometresi")
    next_service_km: Optional[int] = Field(None, ge=0, le=5_000_000, description="Sonraki Bakım KM")

    # Profesyonel Araç Kabul Alanları (Faz 5.5)
    service_type: Optional[str] = Field(default="ARIZA_ONARIM")
    priority: Optional[str] = Field(default="NORMAL", description="NORMAL veya URGENT")
    fuel_level: Optional[str] = Field(None, description="EMPTY, QUARTER, HALF, THREE_QUARTER, FULL")
    delivered_by_name: Optional[str] = Field(None, description="Aracı teslim eden kişi")
    delivered_by: Optional[str] = Field(None, description="Aracı teslim eden kişi (Alternatif)")
    delivered_by_phone: Optional[str] = Field(None, description="Teslim eden telefon")
    estimated_delivery_at: Optional[datetime] = Field(None, description="Tahmini teslim tarihi/saati")
    estimated_delivery_date: Optional[datetime] = Field(None, description="Tahmini teslim tarihi (Alternatif)")
    estimated_cost: Optional[float] = Field(None, ge=0)
    intake_notes: Optional[str] = None

    # Araç bilgileri (yoksa toros_vehicles'a otomatik oluşturur, varsa günceller)
    vehicle_brand: Optional[str] = None
    vehicle_model: Optional[str] = None
    vehicle_year: Optional[int] = None
    vehicle_vin: Optional[str] = None
    vehicle_engine_code: Optional[str] = None
    vehicle_fuel_type: Optional[str] = None
    vehicle_color: Optional[str] = None

    @model_validator(mode="after")
    def sync_work_order_fields(self):
        p = (self.plate or self.vehicle_plate or self.plate_number or "").strip()
        if not p:
            raise ValueError("Araç plakası (plate) zorunludur.")
        self.plate = p
        self.plate_number = p
        self.vehicle_plate = p

        if self.toros_customer_id is None and self.service_customer_id is not None:
            self.toros_customer_id = self.service_customer_id

        comp = self.complaints if self.complaints is not None else self.complaint
        self.complaint = comp
        self.complaints = comp

        if self.delivered_by_name is None and self.delivered_by is not None:
            self.delivered_by_name = self.delivered_by
        if self.estimated_delivery_at is None and self.estimated_delivery_date is not None:
            self.estimated_delivery_at = self.estimated_delivery_date

        prio = (self.priority or "NORMAL").strip().upper()
        self.priority = prio if prio in ("NORMAL", "URGENT") else "NORMAL"
        return self


class WorkOrderUpdate(BaseModel):
    """İş emri / servis geçmişi kaydı düzenleme (finansal olmayan alanlar). Tüm alanlar opsiyonel."""
    complaint: Optional[str] = Field(None, max_length=4000)
    diagnosis: Optional[str] = Field(None, max_length=4000)
    intake_notes: Optional[str] = Field(None, max_length=4000)
    mileage_in: Optional[int] = Field(None, ge=0, le=5_000_000)
    service_type: Optional[str] = Field(None, max_length=50)
    priority: Optional[str] = Field(None, description="NORMAL veya URGENT")
    fuel_level: Optional[str] = Field(None, max_length=30)
    delivered_by_name: Optional[str] = Field(None, max_length=150)
    delivered_by_phone: Optional[str] = Field(None, max_length=30)
    estimated_delivery_at: Optional[datetime] = None
    estimated_cost: Optional[float] = Field(None, ge=0, le=10_000_000)
    assigned_mechanic_id: Optional[int] = None
    guest_customer_name: Optional[str] = Field(None, max_length=150)
    guest_customer_phone: Optional[str] = Field(None, max_length=30)
    created_at: Optional[datetime] = Field(
        None, description="Servis giriş tarihi düzeltmesi (yalnız Yönetici/Patron)"
    )
    next_service_km: Optional[int] = Field(None, ge=0, le=5_000_000)
    toros_customer_id: Optional[int] = Field(None, description="Müşteri değiştir (Toros müşteri ID)")
    clear_customer: Optional[bool] = Field(None, description="True ise müşteri bağı kaldırılır (misafir)")
    plate: Optional[str] = Field(None, max_length=20, description="Araç/plaka değiştir")


class WorkOrderStatusUpdate(BaseModel):
    status: WorkOrderStatus = Field(..., description="Yeni Durum")
    diagnosis: Optional[str] = Field(None, description="Usta Teşhisi / Tamir Raporu")
    discount_amount: Optional[float] = Field(None, ge=0, description="İskonto Tutarı")
    assigned_mechanic_id: Optional[int] = Field(None, description="Atanan Usta ID")
    priority: Optional[str] = Field(None, description="NORMAL veya URGENT")


class WorkOrderPaymentCreate(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    amount: Optional[float] = Field(None, gt=0, le=10_000_000, description="Tahsilat veya açık hesap tutarı (TL)")
    payment_method: str = Field(default="Nakit", description="Nakit, Kredi Kartı, Havale/EFT, Açık Hesap")
    target_register: str = Field(default="TOROS_KASA", description="Tahsilat kasası: TOROS_KASA veya ONPAR_KASA")
    close_order: bool = Field(default=True, description="İşlem sonrası iş emrini CLOSED durumuna geçir")
    description: Optional[str] = Field(None, max_length=500, description="Tahsilat notu")
    # Karma ödeme (Nakit + Kart + Havale) ve kısmi tahsilat (kalanı cariye yaz)
    payments: Optional[List[PaymentSplit]] = Field(None, description="Karma ödeme satırları")
    remainder_to_account: Optional[bool] = Field(
        False, description="True ise ödenmeyen kalan Toros müşteri carisine (Açık Hesap) yazılır"
    )

    @model_validator(mode="after")
    def _require_amount_or_payments(self):
        if self.amount is None and not self.payments and not self.remainder_to_account:
            raise ValueError("Tahsilat tutarı (amount) veya ödeme satırları (payments) zorunludur.")
        return self


class WorkOrderPaymentResponse(BaseModel):
    status: str
    work_order_id: int
    order_number: str
    payment_method: str
    target_register: Optional[str] = "TOROS_KASA"
    processed_amount: float
    paid_amount: float
    remaining_amount: float
    payment_status: str
    work_order_status: str
    toros_kasa_new_balance: Optional[float] = None
    onpar_kasa_new_balance: Optional[float] = None
    toros_customer_new_balance: Optional[float] = None
    intercompany_transaction_id: Optional[int] = None
    on_account_amount: Optional[float] = None


class WorkOrderResponse(BaseModel):
    id: int
    order_number: str
    vehicle_id: Optional[int] = None
    vehicle_plate: Optional[str] = None
    toros_customer_id: Optional[int] = None
    service_customer_id: Optional[int] = None
    customer_id: Optional[int] = None
    linked_onpar_customer_id: Optional[int] = None
    guest_customer_name: Optional[str] = None
    guest_customer_phone: Optional[str] = None
    is_guest_customer: bool = False

    assigned_mechanic_id: Optional[int] = None
    status: str
    priority: str = "NORMAL"

    service_type: Optional[str] = "ARIZA_ONARIM"
    fuel_level: Optional[str] = None
    delivered_by_name: Optional[str] = None
    delivered_by: Optional[str] = None
    delivered_by_phone: Optional[str] = None
    estimated_delivery_at: Optional[datetime] = None
    estimated_delivery_date: Optional[datetime] = None
    estimated_cost: Optional[float] = None
    intake_notes: Optional[str] = None

    complaints: Optional[str] = None
    complaint: Optional[str] = None
    diagnosis: Optional[str] = None
    mileage_in: Optional[int] = None
    next_service_km: Optional[int] = None

    subtotal_amount: float = 0.0
    parts_cost_amount: float = 0.0
    is_deleted: bool = False
    total_parts_amount: float = 0.0
    total_labor_amount: float = 0.0
    discount_amount: float = 0.0
    total_cost: float = 0.0
    grand_total: float = 0.0

    payment_status: str = "UNPAID"
    paid_amount: float = 0.0
    remaining_amount: float = 0.0
    last_payment_method: Optional[str] = None
    last_payment_register: Optional[str] = None

    invoice_pdf_path: Optional[str] = None
    closed_at: Optional[datetime] = None
    closed_by_user_id: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    # Düzleştirilmiş / Zenginleştirilmiş Bilgiler
    plate_number: Optional[str] = None
    vehicle_info: Optional[str] = None
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    customer_toros_balance: float = 0.0
    customer_onpar_balance: float = 0.0
    mechanic_name: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="after")
    def sync_response_fields(self):
        if self.vehicle_plate and not self.plate_number:
            self.plate_number = self.vehicle_plate
        elif self.plate_number and not self.vehicle_plate:
            self.vehicle_plate = self.plate_number

        if self.toros_customer_id is not None and self.service_customer_id is None:
            self.service_customer_id = self.toros_customer_id

        if self.delivered_by_name and not self.delivered_by:
            self.delivered_by = self.delivered_by_name
        if self.estimated_delivery_at and not self.estimated_delivery_date:
            self.estimated_delivery_date = self.estimated_delivery_at

        if self.complaints and not self.complaint:
            self.complaint = self.complaints
        elif self.complaint and not self.complaints:
            self.complaints = self.complaint

        if self.total_cost and not self.grand_total:
            self.grand_total = self.total_cost
        elif self.grand_total and not self.total_cost:
            self.total_cost = self.grand_total
        return self


class WorkOrderDetailResponse(WorkOrderResponse):
    items: List[WorkOrderItemResponse] = Field(default_factory=list)


class TorosCustomerDetailResponse(TorosCustomerResponse):
    vehicles: List[TorosVehicleResponse] = Field(default_factory=list)
    work_orders: List[WorkOrderResponse] = Field(default_factory=list)
    transactions: List[TorosCustomerTransactionResponse] = Field(default_factory=list)


class VehicleHistoryResponse(BaseModel):
    """GET /api/toros/vehicles/{plate}/history ve Plaka Servis Karnesi yanıt modeli."""
    vehicle: TorosVehicleResponse
    toros_customer: Optional[TorosCustomerResponse] = None
    total_visits: int = 0
    total_spent: float = 0.0
    work_orders: List[WorkOrderDetailResponse] = Field(default_factory=list)


# ==============================================================================
# 4. TOROS DASHBOARD ÖZET ŞEMASI
# ==============================================================================

class TorosDashboardSummary(BaseModel):
    active_work_orders_count: int = 0
    in_diagnostics_count: int = 0
    in_progress_count: int = 0
    awaiting_payment_count: int = 0
    closed_today_count: int = 0
    today_revenue: float = 0.0
    critical_stock_parts_count: int = 0
    toros_kasa_balance: float = 0.0
    pending_intercompany_debt_to_onpar: float = 0.0
    pending_intercompany_receivable_from_onpar: float = 0.0
    net_pending_intercompany_to_onpar: float = 0.0
    toros_customers_count: int = 0
    toros_vehicles_count: int = 0


# ==============================================================================
# 5. ÇİFT KASA (TOROS_KASA) & INTERCOMPANY VİRMAN ŞEMALARI
# ==============================================================================

class CrossCompanyPaymentCreate(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    customer_id: int = Field(..., description="On-Par cari borcu tahsil edilen müşteri ID'si")
    amount: float = Field(..., gt=0, le=10_000_000, description="Tahsil edilen tutar (TL)")
    payment_method: str = Field(default="Nakit", description="Ödeme Yöntemi: Nakit, Kredi Kartı, Havale/EFT")
    work_order_id: Optional[int] = Field(None, description="Varsa ilişkili Toros İş Emri ID'si")
    description: Optional[str] = Field(None, max_length=500, description="Tahsilat / Virman Açıklaması")


class CrossCompanyPaymentResponse(BaseModel):
    status: str
    customer_id: int
    collected_amount: float
    previous_onpar_balance: float = 0.0
    new_onpar_balance: float = 0.0
    toros_balance: float = 0.0
    previous_customer_balance: float
    new_customer_balance: float
    toros_kasa_new_balance: Optional[float] = None
    intercompany_transaction_id: Optional[int] = None
    virman_direction: str = "TOROS_KASA -> ONPAR_KASA"
    timestamp: str


class TorosKasaResponse(BaseModel):
    id: int
    name: str
    balance: float = 0.0
    currency: str = "TRY"
    description: Optional[str] = None
    pending_intercompany_debt_to_onpar: float = 0.0
    pending_intercompany_receivable_from_onpar: float = 0.0
    net_pending_intercompany_to_onpar: float = 0.0
    settled_intercompany_total: float = 0.0
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class IntercompanyTransactionResponse(BaseModel):
    id: int
    source_company: str
    target_company: str
    transaction_type: str
    customer_id: Optional[int] = None
    customer_name: Optional[str] = None
    work_order_id: Optional[int] = None
    work_order_number: Optional[str] = None
    amount: float
    payment_method: str
    status: str
    description: Optional[str] = None
    created_by_user_id: Optional[int] = None
    settled_at: Optional[datetime] = None
    settled_by_user_id: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


# Geriye dönük isim uyumluluğu
ServiceCustomerCreate = TorosCustomerCreate
ServiceCustomerUpdate = TorosCustomerUpdate
ServiceCustomerResponse = TorosCustomerResponse
ServiceCustomerDetailResponse = TorosCustomerDetailResponse
VehicleCreate = TorosVehicleCreate
VehicleUpdate = TorosVehicleUpdate
VehicleResponse = TorosVehicleResponse


# ==============================================================================
# OnPar <-> Toros Plaka Bazlı Çapraz İşlem Şemaları (Açık İş Emri Sorgusu & İç Transfer)
# ==============================================================================

class ActiveByPlateResponse(BaseModel):
    """GET /api/toros/active-by-plate/{plate}: Plakanın Toros'ta açık iş emri olup olmadığı."""
    plate: str
    display_plate: str
    vehicle_registered: bool = False
    has_active_work_order: bool = False
    vehicle: Optional[TorosVehicleResponse] = None
    active_work_orders: List[WorkOrderResponse] = Field(default_factory=list)


class WorkOrderPartTransferItem(BaseModel):
    spare_part_id: int = Field(..., gt=0)
    quantity: int = Field(..., gt=0, le=100_000)
    # Verilmezse parçanın güncel satış fiyatı kullanılır
    unit_price: Optional[float] = Field(None, ge=0.0, le=10_000_000.0)
    description: Optional[str] = Field(None, max_length=255)


class WorkOrderPartTransferRequest(BaseModel):
    """POST /api/toros/work-orders/{id}/transfer-parts: OnPar sepetini iş emrine atomik iç transfer."""
    items: List[WorkOrderPartTransferItem] = Field(..., min_length=1, max_length=200)
    source: str = Field("ONPAR_POS", max_length=30)
    note: Optional[str] = Field(None, max_length=500)


class WorkOrderPartTransferResponse(BaseModel):
    work_order_id: int
    order_number: str
    vehicle_plate: Optional[str] = None
    transferred_count: int
    transferred_parts_total: float
    transferred_cost_total: float
    grand_total: float
    items: List[WorkOrderItemResponse]


# ==============================================================================
# SERVİS FORMU PDF VERİSİ
# Müşteri nüshası TorosCustomerForm'dan üretilir. Bu şemada bilerek hiçbir tutar, maliyet veya
# ödeme alanı yoktur (extra="forbid"); fiyat bilgisi PDF katmanına hiç ulaşamaz.
# ==============================================================================

class TorosFormBase(BaseModel):
    """İki nüshada ortak, basılmaya hazır metinler. Boş değer = satır basılmaz."""
    model_config = ConfigDict(extra="forbid")

    order_number: str
    status: str
    opened_at: str
    closed_at: str = ""
    customer_name: str
    customer_type: str = ""
    phone: str = ""
    tax_info: str = ""
    delivered_by: str = ""
    plate: str
    is_urgent: bool = False
    vehicle: str = ""
    vin: str = ""
    km: str = "-"
    fuel_type: str = ""
    color: str = ""
    fuel_level: str = ""
    service_type: str = ""
    mechanic: str = ""
    next_service_km: str = ""
    complaints: str = ""
    intake_notes: str = ""
    diagnosis: str = ""


class TorosCustomerFormItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str
    description: str
    quantity: str
    note: str


class TorosCustomerForm(TorosFormBase):
    items: List[TorosCustomerFormItem] = []


class TorosOwnerFormItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_part: bool
    kind: str
    description: str
    quantity: str
    unit_cost: Optional[Decimal] = None      # None: alış maliyeti kayıtlı değil
    unit_price: Decimal
    total_price: Decimal
    total_cost: Optional[Decimal] = None


class TorosOwnerForm(TorosFormBase):
    items: List[TorosOwnerFormItem] = []
    parts_total: Decimal
    labor_total: Decimal
    discount_amount: Decimal                 # negatif = ek ücret
    grand_total: Decimal
    parts_cost: Decimal
    missing_cost_count: int = 0
    gross_profit: Decimal
    margin_percent: Optional[Decimal] = None
    payment_status: str
    payment_method: str = ""
    paid_amount: Decimal
    toros_kasa_paid_amount: Decimal
    onpar_kasa_paid_amount: Decimal
    remaining_amount: Decimal
    credit_amount: Decimal                   # cariye yazılı kalan (veresiye)
    virman_lines: List[str] = []
    uses_onpar_stock: bool = False
    created_by: str = ""
    updated_by: str = ""
    closed_by: str = ""
