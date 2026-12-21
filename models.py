"""
On-Par Otomotiv ERP & POS - Database Models
Version: 4.1.0 (Faz 3 Enterprise B2B, Numeric/Decimal Finansal Hassasiyet, Toros İş Emri & Çift Kasa Virman Mimarisi)
"""

from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from sqlalchemy import Column, Integer, String, Float, Numeric, Date, DateTime, ForeignKey, Boolean, Text, Index, JSON, UniqueConstraint, text
from sqlalchemy import event, or_
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship, Session as _OrmSession, with_loader_criteria
from sqlalchemy.sql import func
from database import Base
from datetime import datetime, timezone


def get_utc_now():
    return datetime.now(timezone.utc)


def to_decimal(val: Any, default: str = "0.00") -> Decimal:
    """
    Finansal (parasal) değerleri yuvarlama hatası (IEEE-754 float hatası) olmadan
    2 ondalık basamaklı Decimal (Numeric(10, 2)) tipine dönüştürür.
    """
    if val is None:
        return Decimal(default)
    if isinstance(val, Decimal):
        return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    try:
        return Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except Exception:
        return Decimal(default)

class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(50), unique=True, index=True, nullable=False)
    email = Column(String(100), unique=True, index=True, nullable=True)
    hashed_password = Column(String(255), nullable=False)
    role = Column(String(20), default="çalışan", nullable=False)  # 'patron', 'çalışan', 'depocu'
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), default=get_utc_now)

    # İlişkiler
    sales = relationship("SaleRecord", back_populates="user")
    device_tokens = relationship("DeviceToken", back_populates="user", cascade="all, delete-orphan")
    audit_logs = relationship("AuditLog", back_populates="user")
    assigned_work_orders = relationship("WorkOrder", foreign_keys="WorkOrder.assigned_mechanic_id", back_populates="assigned_mechanic")
    closed_work_orders = relationship("WorkOrder", foreign_keys="WorkOrder.closed_by_user_id", back_populates="closed_by")


class Supplier(Base):
    __tablename__ = "suppliers"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(150), unique=True, index=True, nullable=False)
    contact_info = Column(String(255), nullable=True) # İletişim bilgisi
    b2b_website = Column(String(255), nullable=True)  # B2B Tedarikçi Web Sitesi
    contact_person = Column(String(100), nullable=True)
    phone = Column(String(30), nullable=True)
    email = Column(String(100), nullable=True)
    address = Column(Text, nullable=True)
    tax_number = Column(String(20), nullable=True)  # VKN / TCKN
    tax_office = Column(String(100), nullable=True)
    iban = Column(String(50), nullable=True)        # Banka IBAN bilgisi
    bank_name = Column(String(100), nullable=True)   # Banka Adı
    balance = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)  # Tedarikçiye olan toplam borcumuz (Cari Bakiye)
    note = Column(Text, nullable=True)
    notes = Column(Text, nullable=True)

    # Soft Delete Koruması
    is_deleted = Column(Boolean, default=False, index=True)
    deleted_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), default=get_utc_now)
    updated_at = Column(DateTime(timezone=True), default=get_utc_now, onupdate=get_utc_now)

    # Tedarikçinin parçaları ve cari hareketleri
    parts = relationship("SparePart", back_populates="supplier")
    transactions = relationship("SupplierTransaction", back_populates="supplier", cascade="all, delete-orphan", order_by="desc(SupplierTransaction.created_at)")


class SparePart(Base):
    __tablename__ = "spare_parts"

    id = Column(Integer, primary_key=True, index=True)
    barcode = Column(String(50), unique=True, index=True, nullable=True)
    name = Column(String(200), index=True, nullable=False)
    brand = Column(String(100), index=True, nullable=True)       # Örn: Bosch, Valeo, Renault
    category = Column(String(100), index=True, nullable=True)    # Örn: Motor, Fren, Filtre, Debriyaj
    model = Column(String(100), nullable=True)                   # Araç modeli / Motor kodu
    compatible_vehicles = Column(Text, nullable=True)            # Uyumlu Araçlar (örn: Fiat Egea, Renault Megane)
    oem_code = Column(String(100), index=True, nullable=True)    # Orijinal parça numarası
    stock_quantity = Column(Integer, default=0, nullable=False)
    buy_price = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    sell_price = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    location = Column(String(50), index=True, nullable=True)     # Raf / Kutu no (Örn: A-12-3)
    min_stock_alert = Column(Integer, default=5, nullable=False) # Kritik stok eşiği
        
    # Tedarikçi bağlantısı (One-to-Many: One Supplier -> Many Spare Parts)
    supplier_id = Column(Integer, ForeignKey("suppliers.id", ondelete="SET NULL"), nullable=True, index=True)
    supplier = relationship("Supplier", back_populates="parts")

    @property
    def supplier_name(self):
        """Tedarikçinin adını frontend ve Pydantic SparePartResponse için döner"""
        return self.supplier.name if self.supplier else None

    # Enterprise Soft Delete Koruması
    is_deleted = Column(Boolean, default=False, index=True)
    deleted_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), default=get_utc_now)
    updated_at = Column(DateTime(timezone=True), default=get_utc_now, onupdate=get_utc_now)

    # Fırsat Ürünü Durumu
    is_opportunity = Column(Boolean, default=False, index=True)

    # Zero-Touch Onay Politikası & Önerilen Fiyat (Manuel İnceleme)
    needs_manual_review = Column(Boolean, default=False, index=True)
    proposed_buy_price = Column(Numeric(10, 2), nullable=True)

    # Perakende piyasa referansı (fiyat ajanı onayından). Alış maliyetinden AYRI tutulur;
    # buy_price yalnız kullanıcı açıkça isterse değişir.
    market_reference_price = Column(Numeric(10, 2), nullable=True)
    market_reference_at = Column(DateTime(timezone=True), nullable=True)

    # Faz 2: fatura onayından gelen maliyetler (stok birimi başına). İkisi de KDV esası
    # `invoice_cost_includes_vat` ayarına göre yazılır; buy_price son alışı izler.
    last_purchase_price = Column(Numeric(10, 2), nullable=True)
    avg_purchase_cost = Column(Numeric(10, 2), nullable=True)        # Ağırlıklı ortalama

    # Satış kayıtları bağlantısı
    sales = relationship("SaleRecord", back_populates="spare_part")

    # Fiyat Onay ve Fırsat Bağlantıları
    pending_approvals = relationship("PendingPriceApproval", back_populates="spare_part", cascade="all, delete-orphan")
    opportunities = relationship("OpportunityProduct", back_populates="spare_part")
    work_order_items = relationship(
        "WorkOrderItem",
        foreign_keys="WorkOrderItem.spare_part_id",
        back_populates="spare_part"
    )


class SaleRecord(Base):
    __tablename__ = "sale_records"

    id = Column(Integer, primary_key=True, index=True)
    spare_part_id = Column(Integer, ForeignKey("spare_parts.id", ondelete="SET NULL"), nullable=True)
    part_name = Column(String(200), nullable=False)
    quantity = Column(Integer, nullable=False)
    unit_price = Column(Numeric(10, 2), nullable=False)
    unit_buy_price = Column(Numeric(10, 2), nullable=True)  # Satış anındaki maliyet anlık görüntüsü (COGS)
    total_price = Column(Numeric(10, 2), nullable=False)
    sale_date = Column(DateTime(timezone=True), default=get_utc_now, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    payment_method = Column(String(50), default="Nakit")  # Nakit, Kredi Kartı, Havale/EFT, Açık Hesap, TOROS_VIRMAN
    sale_type = Column(String(30), default="RETAIL", nullable=False, index=True)  # 'RETAIL' veya 'TOROS_VIRMAN'
    work_order_id = Column(Integer, ForeignKey("work_orders.id", ondelete="SET NULL"), nullable=True, index=True)
    work_order_item_id = Column(Integer, ForeignKey("work_order_items.id", ondelete="SET NULL"), nullable=True, index=True)
    intercompany_tx_id = Column(Integer, ForeignKey("intercompany_transactions.id", ondelete="SET NULL"), nullable=True, index=True)
    vehicle_plate = Column(String(20), nullable=True, index=True)
    buyer_name = Column(String(150), nullable=True)
    note = Column(Text, nullable=True)
    customer_id = Column(Integer, ForeignKey("customers.id"), nullable=True)

    # Esnek indirim & kısmi tahsilat (opsiyonel; eski kayıtlarda NULL)
    list_unit_price = Column(Numeric(10, 2), nullable=True)   # Katalog birim fiyatı (indirim öncesi)
    discount_amount = Column(Numeric(10, 2), nullable=True)   # Satır + dağıtılmış sepet iskontosu (negatif = ek ücret)
    credit_amount = Column(Numeric(10, 2), nullable=True)     # Tutarın cariye (Açık Hesap) yazılan kısmı

    # Soft Delete
    is_deleted = Column(Boolean, default=False)
    deleted_at = Column(DateTime(timezone=True), nullable=True)

    # İlişkiler
    spare_part = relationship("SparePart", back_populates="sales")
    user = relationship("User", back_populates="sales")
    customer = relationship("Customer", back_populates="sales")
    work_order = relationship("WorkOrder")

    @property
    def work_order_number(self) -> Any:
        return self.work_order.order_number if self.work_order else None


class DeviceToken(Base):
    __tablename__ = "device_tokens"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token = Column(String(500), unique=True, index=True, nullable=False)
    platform = Column(String(20), default="android")  # android, ios, web
    created_at = Column(DateTime(timezone=True), default=get_utc_now)
    updated_at = Column(DateTime(timezone=True), default=get_utc_now, onupdate=get_utc_now)

    user = relationship("User", back_populates="device_tokens")


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    action = Column(String(50), nullable=False, index=True)   # CREATE, UPDATE, DELETE, SALE, DUPLICATE_CLEANUP
    entity_name = Column(String(50), nullable=False)          # spare_parts, sales, suppliers, auth
    entity_id = Column(Integer, nullable=True)
    details = Column(Text, nullable=True)                     # Değişiklik özeti veya JSON verisi
    ip_address = Column(String(50), nullable=True)
    created_at = Column(DateTime(timezone=True), default=get_utc_now, index=True)

    user = relationship("User", back_populates="audit_logs")

    # --- MÜŞTERİ (CARİ) VE HESAP HAREKETLERİ TABLOLARI ---

class Customer(Base):
    __tablename__ = "customers"
        
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, index=True, nullable=False)  # Usta veya Müşteri Adı
    company_name = Column(String, nullable=True)
    phone = Column(String, nullable=True)
    tax_number = Column(String, nullable=True)
    tax_office = Column(String, nullable=True)
    address = Column(String, nullable=True)
        
    # GÖREV 3: Ayrıştırılmış Cari Bakiyeler (Tamirhane vs Yedek Parça)
    toros_balance = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)  # Müşterinin Toros Tamirhanesine olan borcu
    onpar_balance = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)  # Müşterinin On-Par Yedek Parçaya olan borcu
        
    notes = Column(String, nullable=True)
    is_deleted = Column(Boolean, default=False)
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    # İLİŞKİLER (Sihirli kısım)
    sales = relationship("SaleRecord", back_populates="customer")
    transactions = relationship("CustomerTransaction", back_populates="customer", cascade="all, delete-orphan")
    vehicles = relationship("Vehicle", back_populates="customer")
    work_orders = relationship("WorkOrder", back_populates="customer")

    def __init__(self, **kwargs):
        legacy_balance = kwargs.pop("balance", None)
        if legacy_balance is not None and "onpar_balance" not in kwargs:
            kwargs["onpar_balance"] = to_decimal(legacy_balance)
        if "toros_balance" not in kwargs or kwargs["toros_balance"] is None:
            kwargs["toros_balance"] = Decimal("0.00")
        else:
            kwargs["toros_balance"] = to_decimal(kwargs["toros_balance"])
        if "onpar_balance" not in kwargs or kwargs["onpar_balance"] is None:
            kwargs["onpar_balance"] = Decimal("0.00")
        else:
            kwargs["onpar_balance"] = to_decimal(kwargs["onpar_balance"])
        super().__init__(**kwargs)

    @property
    def balance(self) -> Decimal:
        """Toplam cari bakiye (onpar_balance + toros_balance) - Geriye dönük uyumluluk için."""
        return to_decimal(to_decimal(self.onpar_balance) + to_decimal(self.toros_balance))

    @balance.setter
    def balance(self, value: Any):
        """Varsayılan cari bakiye atamalarını On-Par yedek parça bakiyesine yönlendirir."""
        self.onpar_balance = to_decimal(value)

class CustomerTransaction(Base):
    __tablename__ = "customer_transactions"
        
    id = Column(Integer, primary_key=True, index=True)
    customer_id = Column(Integer, ForeignKey("customers.id"))
        
    # 'BORCLANDIRMA' (Veresiye satış yapıldığında) 
    # 'TAHSILAT' (Usta gelip borcunu ödediğinde)
    # 'IADE' (Ürün iade edilip borçtan düşüldüğünde)
    transaction_type = Column(String, nullable=False)
    ledger_type = Column(String(20), default="ONPAR", nullable=True)  # 'ONPAR' veya 'TOROS'
        
    amount = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    description = Column(String, nullable=True) # Örn: "Nakit tahsilat yapıldı" veya "Fiş No: 1234 Satış"
        
    # Eğer bu hareket bir satıştan geliyorsa satış ID'sini tutalım
    sale_id = Column(Integer, ForeignKey("sale_records.id", ondelete="SET NULL"), nullable=True)
        
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # İLİŞKİLER
    customer = relationship("Customer", back_populates="transactions")
    sale_record = relationship("SaleRecord")

class SupplierTransaction(Base):
    __tablename__ = "supplier_transactions"

    id = Column(Integer, primary_key=True, index=True)
    supplier_id = Column(Integer, ForeignKey("suppliers.id", ondelete="CASCADE"), nullable=False, index=True)

    # 'MAL_ALIMI' (Tedarikçiden mal/fatura girişi - borcumuz artar +)
    # 'ODEME' (Tedarikçiye tediye/ödeme yapıldı - borcumuz azalır -)
    # 'IADE' (Parça iade edildi - borçtan düşüldü -)
    # 'DEVIR' (Açılış/Devir bakiyesi)
    transaction_type = Column(String(50), nullable=False, index=True)

    amount = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    payment_method = Column(String(50), default="Nakit") # Nakit, Havale/EFT, Kredi Kartı, Çek/Senet
    document_no = Column(String(100), nullable=True)      # Fatura/İrsaliye/Dekont No
    due_date = Column(Date, nullable=True)                # Vade (fatura onayından)
    description = Column(Text, nullable=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    created_at = Column(DateTime(timezone=True), default=get_utc_now, index=True)

    # İlişkiler
    supplier = relationship("Supplier", back_populates="transactions")
    user = relationship("User")



# --- AI OTOMATİK FİYATLANDIRMA & GÜVENLİK DUVARI TABLOLARI ---

class PendingPriceApproval(Base):
    __tablename__ = "pending_price_approvals"

    id = Column(Integer, primary_key=True, index=True)
    spare_part_id = Column(Integer, ForeignKey("spare_parts.id", ondelete="CASCADE"), nullable=False, index=True)
    oem_code = Column(String(100), index=True, nullable=True)
    part_name = Column(String(200), nullable=False)
    current_price = Column(Numeric(10, 2), nullable=False)           # Sistemdeki mevcut fiyat
    market_price = Column(Numeric(10, 2), nullable=False)            # LLM/Scraper'ın tespit ettiği yeni fiyat
    price_type = Column(String(20), default="buy")                   # 'buy' (alış) veya 'sell' (satış)
    change_percentage = Column(Numeric(10, 2), nullable=False)       # % Değişim oranı (örn: +28.5)
    source_site = Column(String(200), nullable=True)                 # Verinin çekildiği site veya kaynak
    source_url = Column(Text, nullable=True)                         # Kaynak URL
    status = Column(String(20), default="PENDING", index=True)       # 'PENDING', 'APPROVED', 'REJECTED'
    note = Column(Text, nullable=True)                               # AI veya sistem notu
    raw_extracted_data = Column(Text, nullable=True)                 # JSON string dökümü
    created_at = Column(DateTime(timezone=True), default=get_utc_now, index=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    reviewed_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # Kanıt alanları (Faz 1). status: PENDING | NOT_FOUND | ERROR | APPROVED | REJECTED
    confidence_score = Column(Integer, nullable=True)                # 0-100
    source_name = Column(String(200), nullable=True)
    raw_matched_title = Column(Text, nullable=True)
    vat_included = Column(Boolean, nullable=True)
    fetched_at = Column(DateTime(timezone=True), nullable=True)
    is_outlier = Column(Boolean, default=False, nullable=True)      # |sapma| > %50
    match_type = Column(String(30), nullable=True)                   # EXACT | EQUIVALENT | NOT_FOUND

    spare_part = relationship("SparePart", back_populates="pending_approvals")
    reviewer = relationship("User")


class PriceHistory(Base):
    """Fiyat değişiklik defteri: her onay/geri alma bir satır; `revert` eski değeri geri yükler."""
    __tablename__ = "price_history"

    id = Column(Integer, primary_key=True, index=True)
    spare_part_id = Column(Integer, ForeignKey("spare_parts.id", ondelete="CASCADE"), nullable=False, index=True)
    field = Column(String(40), nullable=False)                       # buy_price | sell_price | market_reference_price
    old_price = Column(Numeric(10, 2), nullable=True)
    new_price = Column(Numeric(10, 2), nullable=True)
    source = Column(String(30), nullable=False, default="PRICE_AGENT")  # PRICE_AGENT | MANUAL | INVOICE | SALE_QUEUE | REVERT
    approval_id = Column(Integer, ForeignKey("pending_price_approvals.id", ondelete="SET NULL"), nullable=True, index=True)
    batch_id = Column(String(40), nullable=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    note = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=get_utc_now, index=True)
    reverted_at = Column(DateTime(timezone=True), nullable=True)
    reverted_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


class AgentFeedbackLog(Base):
    """Tüm ajanların ortak geri bildirim günlüğü: yalnız kullanıcı kararları yazılır."""
    __tablename__ = "agent_feedback_logs"
    __table_args__ = (
        Index("idx_agent_feedback_agent_created", "agent_name", "created_at"),
        Index("idx_agent_feedback_agent_supplier", "agent_name", "supplier_id"),
        Index("idx_agent_feedback_agent_domain", "agent_name", "source_domain"),
    )

    id = Column(Integer, primary_key=True, index=True)
    agent_name = Column(String(40), nullable=False)                  # PRICING | BARCODE_OEM | INVOICE_PARSER | SALE_PRICE_SUGGESTION
    input_ref = Column(String(100), nullable=True)                   # ürün ID, barkod, fatura ID veya tedarikçi ID
    supplier_id = Column(Integer, ForeignKey("suppliers.id", ondelete="SET NULL"), nullable=True)
    category = Column(String(100), nullable=True)
    source_domain = Column(String(200), nullable=True)
    raw_ai_output = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    user_final_output = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    selected_rank = Column(Integer, nullable=True)
    was_corrected = Column(Boolean, nullable=False, default=False)
    decision = Column(String(20), nullable=False)                    # APPROVED | CORRECTED | REJECTED | NOT_FOUND
    error_type = Column(String(40), nullable=True)                   # ZERO_PRICE | WRONG_MATCH | OUTLIER | BOT_BLOCK ...
    created_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=get_utc_now)


class DomainReliability(Base):
    """Kaynak sitenin tarama sayaçları ve güvenilirlik skoru (bkz. services/agent_learning.py)."""
    __tablename__ = "domain_reliability"

    id = Column(Integer, primary_key=True, index=True)
    domain = Column(String(200), unique=True, index=True, nullable=False)
    total_attempts = Column(Integer, nullable=False, default=0)
    valid_price_count = Column(Integer, nullable=False, default=0)
    zero_or_empty_count = Column(Integer, nullable=False, default=0)
    bot_block_count = Column(Integer, nullable=False, default=0)
    approved_count = Column(Integer, nullable=False, default=0)
    rejected_count = Column(Integer, nullable=False, default=0)
    reliability_score = Column(Numeric(5, 2), nullable=False, default=Decimal("50.00"))  # 0-100
    cooldown_until = Column(DateTime(timezone=True), nullable=True)
    last_checked_at = Column(DateTime(timezone=True), nullable=True)


class VerifiedBarcodeCache(Base):
    """Kullanıcının ürün kaydederken onayladığı barkod eşleşmeleri. Onaylanmamış aday buraya YAZILMAZ."""
    __tablename__ = "verified_barcode_cache"

    id = Column(Integer, primary_key=True, index=True)
    barcode = Column(String(50), unique=True, index=True, nullable=False)
    part_name = Column(String(200), nullable=False)
    brand = Column(String(100), nullable=True)
    manufacturer_code = Column(String(100), nullable=True)
    oem_codes = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)            # ["7701208265", ...]
    category = Column(String(100), nullable=True)
    compatible_vehicles = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)  # ["Renault Clio 4", ...]
    source_label = Column(String(200), nullable=True)
    source_url = Column(Text, nullable=True)
    verified_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    hit_count = Column(Integer, nullable=False, default=0)
    verified_at = Column(DateTime(timezone=True), nullable=False, default=get_utc_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=get_utc_now)


class OpportunityProduct(Base):
    __tablename__ = "opportunity_products"

    id = Column(Integer, primary_key=True, index=True)
    spare_part_id = Column(Integer, ForeignKey("spare_parts.id", ondelete="SET NULL"), nullable=True, index=True)
    oem_code = Column(String(100), index=True, nullable=True)
    part_name = Column(String(200), index=True, nullable=False)
    brand = Column(String(100), nullable=True)
    market_price = Column(Numeric(10, 2), nullable=False)             # Fırsat fiyatı (piyasa/tedarikçi)
    reference_price = Column(Numeric(10, 2), nullable=False)          # Bizim normal maliyetimiz veya referans fiyat
    discount_percentage = Column(Numeric(10, 2), nullable=False)      # % İndirim / Fırsat oranı
    source_site = Column(String(200), nullable=True)                  # Hangi sitede/tedarikçide bulundu
    source_url = Column(Text, nullable=True)                          # Doğrudan sipariş linki
    stock_status = Column(String(50), default="Stokta Var")           # Stok durumu
    status = Column(String(50), default="Sipariş Verilebilir", index=True) # 'Sipariş Verilebilir', 'Sipariş Edildi', 'Kapatıldı'
    is_active = Column(Boolean, default=True, index=True)
    details = Column(Text, nullable=True)                             # AI analiz özeti
    created_at = Column(DateTime(timezone=True), default=get_utc_now, index=True)
    updated_at = Column(DateTime(timezone=True), default=get_utc_now, onupdate=get_utc_now)

    spare_part = relationship("SparePart", back_populates="opportunities")


# ==============================================================================
# 5. TOROS (TAMİRHANE / SERVİS ERP & BAĞIMSIZ SERVİS CRM - FAZ 5.5) TABLOLARI
# ==============================================================================

class TorosCustomer(Base):
    """
    Toros Tamirhane'ye özel, OnPar Customer tablosundan tamamen bağımsız Servis CRM Müşteri tablosu.
    customer_type: 'INDIVIDUAL' (Bireysel) veya 'COMPANY' (Şirket / Kurumsal)
    Opsiyonel linked_onpar_customer_id üzerinden OnPar Çift Kasa Virman köprüsünü destekler.
    """
    __tablename__ = "toros_customers"

    id = Column(Integer, primary_key=True, index=True)
    customer_type = Column(String(20), default="INDIVIDUAL", nullable=False, index=True)  # INDIVIDUAL, COMPANY
    full_name = Column(String(150), index=True, nullable=False)                           # Ad Soyad / Şirket Unvanı
    phone = Column(String(30), index=True, nullable=True)
    secondary_phone = Column(String(30), nullable=True)
    tax_number = Column(String(30), nullable=True)                                        # TCKN / VKN (opsiyonel)
    tax_office = Column(String(100), nullable=True)
    email = Column(String(100), nullable=True)
    company_name = Column(String(150), nullable=True, index=True)
    address = Column(Text, nullable=True)
    notes = Column(Text, nullable=True)
    balance = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)             # Toros servis cari bakiyesi

    # Opsiyonel OnPar Cari Köprüsü (Çift Kasa Virman uyumluluğu)
    linked_onpar_customer_id = Column(Integer, ForeignKey("customers.id", ondelete="SET NULL"), nullable=True, index=True)

    # Soft Delete
    is_deleted = Column(Boolean, default=False, index=True)
    deleted_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), default=get_utc_now, index=True)
    updated_at = Column(DateTime(timezone=True), default=get_utc_now, onupdate=get_utc_now)

    # İlişkiler
    linked_onpar_customer = relationship("Customer", foreign_keys=[linked_onpar_customer_id])
    vehicles = relationship("TorosVehicle", back_populates="toros_customer")
    work_orders = relationship("WorkOrder", back_populates="toros_customer", order_by="desc(WorkOrder.created_at)")
    transactions = relationship(
        "TorosCustomerTransaction",
        back_populates="toros_customer",
        cascade="all, delete-orphan",
        order_by="desc(TorosCustomerTransaction.created_at)"
    )


class TorosCustomerTransaction(Base):
    """Toros Servis Müşterisi Cari Hareketleri (BORCLANDIRMA, TAHSILAT, IADE)."""
    __tablename__ = "toros_customer_transactions"

    id = Column(Integer, primary_key=True, index=True)
    toros_customer_id = Column(Integer, ForeignKey("toros_customers.id", ondelete="CASCADE"), nullable=False, index=True)
    work_order_id = Column(Integer, ForeignKey("work_orders.id", ondelete="SET NULL"), nullable=True, index=True)
    transaction_type = Column(String(30), nullable=False, index=True)  # BORCLANDIRMA, TAHSILAT, IADE
    amount = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    payment_method = Column(String(50), default="Nakit", nullable=False)
    target_register = Column(String(50), default="TOROS_KASA", nullable=True)  # 'TOROS_KASA' veya 'ONPAR_KASA'
    description = Column(Text, nullable=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), default=get_utc_now, index=True)

    # İlişkiler
    toros_customer = relationship("TorosCustomer", back_populates="transactions")
    work_order = relationship("WorkOrder")
    user = relationship("User")


class TorosVehicle(Base):
    """
    Toros Tamirhane'ye özel bağımsız Araç ve Servis Karnesi tablosu.
    Plaka (plate) büyük harf ve boşluksuz olarak normalize edilip unique/indexli tutulur.
    """
    __tablename__ = "toros_vehicles"

    id = Column(Integer, primary_key=True, index=True)
    plate = Column(String(20), unique=True, index=True, nullable=False)                   # Örn: "34ABC123"
    toros_customer_id = Column(Integer, ForeignKey("toros_customers.id", ondelete="SET NULL"), nullable=True, index=True)
    brand = Column(String(100), nullable=False, index=True)                               # Örn: Renault, Fiat
    model = Column(String(100), nullable=False)                                           # Örn: Megane IV, Egea
    year = Column(Integer, nullable=True)                                                 # Örn: 2021
    vin = Column(String(50), nullable=True, index=True)                                   # Şasi No (opsiyonel)
    engine_code = Column(String(50), nullable=True)                                       # Motor Kodu (opsiyonel)
    fuel_type = Column(String(30), nullable=True)                                         # Benzin/Dizel/LPG/Hibrit/Elektrik
    color = Column(String(50), nullable=True)                                             # Renk (opsiyonel)
    last_km = Column(Integer, default=0, nullable=False)                                  # Son bilinen KM
    notes = Column(Text, nullable=True)
    is_deleted = Column(Boolean, default=False, nullable=False, index=True)              # Arşiv (soft delete)
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=get_utc_now, index=True)
    updated_at = Column(DateTime(timezone=True), default=get_utc_now, onupdate=get_utc_now)

    # İlişkiler
    toros_customer = relationship("TorosCustomer", back_populates="vehicles")
    work_orders = relationship("WorkOrder", back_populates="vehicle", order_by="desc(WorkOrder.created_at)")

    # Geriye dönük özellik uyumluluğu
    @property
    def plate_number(self):
        return self.plate

    @property
    def model_year(self):
        return self.year

    @property
    def vin_number(self):
        return self.vin

    @property
    def mileage(self):
        return self.last_km


class Vehicle(Base):
    """Eski/Legacy araç tablosu (geriye dönük uyumluluk için korunur)."""
    __tablename__ = "vehicles"

    id = Column(Integer, primary_key=True, index=True)
    plate_number = Column(String(20), unique=True, index=True, nullable=False)
    brand = Column(String(100), nullable=False, index=True)
    model = Column(String(100), nullable=False)
    model_year = Column(Integer, nullable=True)
    vin_number = Column(String(50), nullable=True)
    engine_code = Column(String(50), nullable=True)
    fuel_type = Column(String(30), nullable=True)
    color = Column(String(50), nullable=True)
    mileage = Column(Integer, default=0, nullable=False)
    customer_id = Column(Integer, ForeignKey("customers.id", ondelete="SET NULL"), nullable=True, index=True)
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=get_utc_now)
    updated_at = Column(DateTime(timezone=True), default=get_utc_now, onupdate=get_utc_now)

    customer = relationship("Customer", back_populates="vehicles")


class WorkOrder(Base):
    __tablename__ = "work_orders"

    id = Column(Integer, primary_key=True, index=True)
    order_number = Column(String(50), unique=True, index=True, nullable=False)  # Örn: "TOROS-2026-0001"
    vehicle_id = Column(Integer, ForeignKey("toros_vehicles.id", ondelete="SET NULL"), nullable=True, index=True)
    vehicle_plate = Column(String(20), index=True, nullable=True)               # Doğrudan Plaka Sütunu (Örn: "34ABC123")

    # Faz 5.5: Bağımsız Toros Servis Müşterisi & Opsiyonel OnPar Referansı / Misafir Kabul
    toros_customer_id = Column(Integer, ForeignKey("toros_customers.id", ondelete="SET NULL"), nullable=True, index=True)
    customer_id = Column(Integer, ForeignKey("customers.id", ondelete="SET NULL"), nullable=True, index=True)
    guest_customer_name = Column(String(150), nullable=True)
    guest_customer_phone = Column(String(30), nullable=True)

    assigned_mechanic_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)

    # Durumlar: CREATED, DIAGNOSTICS, IN_PROGRESS, AWAITING_PAYMENT, CLOSED, CANCELLED
    status = Column(String(30), default="CREATED", nullable=False, index=True)

    # Profesyonel Oto Servis Kabul Alanları (Faz 5.5)
    service_type = Column(String(50), default="ARIZA_ONARIM", nullable=True, index=True)
    priority = Column(String(20), default="NORMAL", nullable=False, index=True)           # NORMAL, URGENT
    fuel_level = Column(String(30), nullable=True)                                        # EMPTY, QUARTER, HALF, THREE_QUARTER, FULL
    delivered_by_name = Column(String(150), nullable=True)                                # Aracı teslim eden kişi
    delivered_by_phone = Column(String(30), nullable=True)
    estimated_delivery_at = Column(DateTime(timezone=True), nullable=True)                # Tahmini teslim zamanı
    estimated_cost = Column(Numeric(10, 2), nullable=True)
    intake_notes = Column(Text, nullable=True)                                            # Araç içi emanetler & kabul notu

    complaints = Column(Text, nullable=True)                                    # Müşteri Şikayetleri (Faz 3 ERP)
    complaint = Column(Text, nullable=True)                                     # Müşteri Şikayeti / Giriş Notu
    diagnosis = Column(Text, nullable=True)                                     # Usta Teşhisi / Ekspertiz
    mileage_in = Column(Integer, nullable=True)                                 # Giriş Kilometresi
    next_service_km = Column(Integer, nullable=True)                            # Sonraki bakım KM önerisi

    # Tutar Kalemleri (Finansal Numeric(10, 2))
    total_parts_amount = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    total_labor_amount = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    discount_amount = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    total_cost = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    grand_total = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)

    # Ödeme / Tahsilat Takibi (Faz 5.5 & Faz 8 Çift Kasa Tahsilat)
    payment_status = Column(String(30), default="UNPAID", nullable=False, index=True)     # UNPAID, PARTIAL, PAID, ON_ACCOUNT
    paid_amount = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    toros_kasa_paid_amount = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    onpar_kasa_paid_amount = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    last_payment_method = Column(String(50), nullable=True)
    last_payment_register = Column(String(50), nullable=True)

    invoice_pdf_path = Column(String(255), nullable=True)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    closed_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    # Arşiv (soft delete): silinen iş emri aktif listelerden kalkar, Patron Arşiv'den geri yükleyebilir
    is_deleted = Column(Boolean, default=False, nullable=False, index=True)
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    deleted_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    created_at = Column(DateTime(timezone=True), default=get_utc_now, index=True)
    updated_at = Column(DateTime(timezone=True), default=get_utc_now, onupdate=get_utc_now)

    # İlişkiler
    vehicle = relationship("TorosVehicle", back_populates="work_orders")
    toros_customer = relationship("TorosCustomer", back_populates="work_orders")
    customer = relationship("Customer", back_populates="work_orders")
    assigned_mechanic = relationship("User", foreign_keys=[assigned_mechanic_id], back_populates="assigned_work_orders")
    closed_by = relationship("User", foreign_keys=[closed_by_user_id], back_populates="closed_work_orders")
    items = relationship("WorkOrderItem", back_populates="work_order", cascade="all, delete-orphan", order_by="WorkOrderItem.id")

    def __init__(self, **kwargs):
        if "complaints" in kwargs and "complaint" not in kwargs:
            kwargs["complaint"] = kwargs["complaints"]
        elif "complaint" in kwargs and "complaints" not in kwargs:
            kwargs["complaints"] = kwargs["complaint"]

        if "total_cost" in kwargs and "grand_total" not in kwargs:
            kwargs["grand_total"] = kwargs["total_cost"]
        elif "grand_total" in kwargs and "total_cost" not in kwargs:
            kwargs["total_cost"] = kwargs["grand_total"]

        super().__init__(**kwargs)

    @property
    def service_customer(self):
        return self.toros_customer

    @property
    def delivered_by(self):
        return self.delivered_by_name


# Geriye dönük isim uyumluluğu
ServiceCustomer = TorosCustomer
ServiceCustomerTransaction = TorosCustomerTransaction


class WorkOrderItem(Base):
    __tablename__ = "work_order_items"

    id = Column(Integer, primary_key=True, index=True)
    work_order_id = Column(Integer, ForeignKey("work_orders.id", ondelete="CASCADE"), nullable=False, index=True)

    # ItemType: 'PART' (Yedek Parça) veya 'LABOR' (İşçilik)
    item_type = Column(String(20), nullable=False, index=True)

    # SADECE PART ise On-Par stok tablosuna FK (spare_part_id / product_id), LABOR ise NULL
    spare_part_id = Column(Integer, ForeignKey("spare_parts.id", ondelete="SET NULL"), nullable=True, index=True)
    product_id = Column(Integer, ForeignKey("spare_parts.id", ondelete="SET NULL"), nullable=True, index=True)

    description = Column(String(255), nullable=False)                                           # Kalem Açıklaması
    quantity = Column(Numeric(10, 2), default=Decimal("1.00"), nullable=False)                  # Adet veya Saat
    unit_price = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    unit_cost = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=True)                  # İç kullanım anındaki OnPar alış maliyeti
    total_price = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)

    stock_deducted = Column(Boolean, default=False, nullable=False)                             # Stoktan İç Talep olarak düşüldü mü?
    created_at = Column(DateTime(timezone=True), default=get_utc_now)

    # İlişkiler
    work_order = relationship("WorkOrder", back_populates="items")
    spare_part = relationship("SparePart", foreign_keys=[spare_part_id], back_populates="work_order_items")

    def __init__(self, **kwargs):
        if "spare_part_id" in kwargs and "product_id" not in kwargs:
            kwargs["product_id"] = kwargs["spare_part_id"]
        elif "product_id" in kwargs and "spare_part_id" not in kwargs:
            kwargs["spare_part_id"] = kwargs["product_id"]
        super().__init__(**kwargs)


# ==============================================================================
# 6. ÇİFT KASA (TOROS & ON-PAR) VE ŞİRKETLER ARASI (INTERCOMPANY) VİRMAN TABLOLARI
# ==============================================================================

class Toros_Kasa(Base):
    __tablename__ = "toros_kasa"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), unique=True, index=True, default="TOROS_KASA", nullable=False)
    balance = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    currency = Column(String(10), default="TRY", nullable=False)
    description = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=get_utc_now)
    updated_at = Column(DateTime(timezone=True), default=get_utc_now, onupdate=get_utc_now)


class Intercompany_Transaction(Base):
    __tablename__ = "intercompany_transactions"

    id = Column(Integer, primary_key=True, index=True)
    source_company = Column(String(50), default="TOROS", nullable=False, index=True)   # Parayı fiilen kasasına alan birim (Borçlu Kasa)
    target_company = Column(String(50), default="ONPAR", nullable=False, index=True)   # Alacağı tahsil edilen stok/parça birimi (Alacaklı Kasa)
    transaction_type = Column(String(60), default="CROSS_COMPANY_COLLECTION_VIRMAN", nullable=False, index=True)

    customer_id = Column(Integer, ForeignKey("customers.id", ondelete="SET NULL"), nullable=True, index=True)
    work_order_id = Column(Integer, ForeignKey("work_orders.id", ondelete="SET NULL"), nullable=True, index=True)

    amount = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    payment_method = Column(String(50), default="Nakit", nullable=False)               # Nakit, Kredi Kartı, Havale/EFT
    status = Column(String(40), default="PENDING_SETTLEMENT", nullable=False, index=True)  # PENDING_SETTLEMENT, SETTLED, CANCELLED
    description = Column(Text, nullable=True)

    created_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    settled_at = Column(DateTime(timezone=True), nullable=True)
    settled_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    created_at = Column(DateTime(timezone=True), default=get_utc_now, index=True)
    updated_at = Column(DateTime(timezone=True), default=get_utc_now, onupdate=get_utc_now)

    # İlişkiler
    customer = relationship("Customer")
    work_order = relationship("WorkOrder")
    created_by = relationship("User", foreign_keys=[created_by_user_id])
    settled_by = relationship("User", foreign_keys=[settled_by_user_id])


class CashTransaction(Base):
    """
    Çift Kasa (TOROS_KASA & ONPAR_KASA) Kurumsal Kasa Hareket Defteri.
    Her tahsilat, ödeme ve şirketler arası virman mahsuplaşması ilgili kasaya
    giriş (IN) / çıkış (OUT) satırı ve işlem sonrası bakiye ile kaydedilir.
    """
    __tablename__ = "cash_transactions"

    id = Column(Integer, primary_key=True, index=True)
    register_name = Column(String(50), nullable=False, index=True)  # 'TOROS_KASA' veya 'ONPAR_KASA'
    direction = Column(String(10), nullable=False, index=True)      # 'IN' veya 'OUT'
    amount = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    balance_after = Column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    transaction_type = Column(String(60), nullable=False, index=True)  # WORK_ORDER_PAYMENT, INTERCOMPANY_VIRMAN_OUT, INTERCOMPANY_VIRMAN_IN, SALE, vb.
    payment_method = Column(String(50), default="Nakit", nullable=False)
    reference_type = Column(String(50), nullable=True, index=True)  # 'work_order', 'intercompany_tx', 'sale', 'customer_tx'
    reference_id = Column(Integer, nullable=True, index=True)
    description = Column(Text, nullable=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), default=get_utc_now, index=True)

    user = relationship("User")


# Geriye dönük / alternatif isimlendirme uyumluluğu
SpareParts = SparePart
WorkOrders = WorkOrder
WorkOrderItems = WorkOrderItem
CashRegister = Toros_Kasa
IntercompanyTransaction = Intercompany_Transaction



class SupplierPriceListItem(Base):
    """Toptancı Excel/CSV fiyat listesinden içe aktarılan satır (Fiyat Ajanı Katman 3 — sıfır riskli kaynak)."""
    __tablename__ = "supplier_price_list_items"

    id = Column(Integer, primary_key=True, index=True)
    supplier_id = Column(Integer, ForeignKey("suppliers.id", ondelete="SET NULL"), nullable=True, index=True)
    supplier_name = Column(String(150), nullable=True)
    oem_code = Column(String(100), nullable=True)
    oem_canonical = Column(String(100), nullable=False, index=True)   # Boşluk/tire/noktasız büyük harf
    brand = Column(String(100), nullable=True)
    description = Column(String(255), nullable=True)
    list_price = Column(Numeric(10, 2), nullable=True)                # Dosyadaki ham fiyat
    buy_price = Column(Numeric(10, 2), nullable=False)                # İskonto sonrası alış referansı
    matched_part_id = Column(Integer, ForeignKey("spare_parts.id", ondelete="SET NULL"), nullable=True, index=True)
    import_batch = Column(String(40), nullable=False, index=True)
    imported_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    imported_at = Column(DateTime(timezone=True), default=get_utc_now, index=True)


# --- FAZ 2: FATURA İÇE AKTARMA ---
_ACTIVE_INVOICE = "status IN ('DRAFT', 'APPROVED')"


class PurchaseInvoice(Base):
    """Tedarikçi alış faturası. status: DRAFT -> APPROVED -> REVERTED, DRAFT -> REJECTED.

    Onaya kadar stok/maliyet/cari değişmez. Mükerrer engeli yalnız DRAFT/APPROVED kayıtlarda geçerlidir;
    reddedilen veya geri alınan fatura yeniden yüklenebilir.
    """
    __tablename__ = "purchase_invoices"
    __table_args__ = (
        Index("uq_purchase_invoice_ettn", "ettn", unique=True,
              postgresql_where=text(_ACTIVE_INVOICE), sqlite_where=text(_ACTIVE_INVOICE)),
        Index("uq_purchase_invoice_supplier_no_date", "supplier_id", "invoice_no", "invoice_date", unique=True,
              postgresql_where=text(_ACTIVE_INVOICE), sqlite_where=text(_ACTIVE_INVOICE)),
    )

    id = Column(Integer, primary_key=True, index=True)
    status = Column(String(20), nullable=False, default="DRAFT", index=True)
    source_type = Column(String(10), nullable=False)                 # XML | PDF | IMAGE
    parser = Column(String(20), nullable=False)                      # UBL | PDF_TEXT | GEMINI
    supplier_id = Column(Integer, ForeignKey("suppliers.id", ondelete="SET NULL"), nullable=True, index=True)
    supplier_name = Column(String(200), nullable=True)               # Faturada yazan ünvan
    supplier_tax_number = Column(String(20), nullable=True)
    ettn = Column(String(36), nullable=True)
    invoice_no = Column(String(50), nullable=True)
    invoice_date = Column(Date, nullable=True)
    due_date = Column(Date, nullable=True)
    currency = Column(String(3), nullable=False, default="TRY")
    subtotal = Column(Numeric(12, 2), nullable=True)                 # Mal/hizmet toplamı (KDV hariç)
    vat_total = Column(Numeric(12, 2), nullable=True)
    payable_total = Column(Numeric(12, 2), nullable=True)            # Ödenecek tutar
    confidence = Column(Integer, nullable=True)                      # 0-100 (yalnız GEMINI)
    parse_warnings = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)

    file_name = Column(String(255), nullable=True)                   # İstemcinin gönderdiği ad (yalnız gösterim)
    file_path = Column(String(255), nullable=True)                   # Korumalı klasördeki ad
    file_sha256 = Column(String(64), nullable=True, index=True)

    cost_includes_vat = Column(Boolean, nullable=True)               # Onay anındaki maliyet esası
    supplier_transaction_id = Column(Integer, ForeignKey("supplier_transactions.id", ondelete="SET NULL"), nullable=True)
    debt_amount = Column(Numeric(10, 2), nullable=True)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=get_utc_now, index=True)
    approved_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_at = Column(DateTime(timezone=True), nullable=True)
    closed_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)   # Red / geri alma
    closed_at = Column(DateTime(timezone=True), nullable=True)
    close_note = Column(Text, nullable=True)

    supplier = relationship("Supplier")
    items = relationship("PurchaseInvoiceItem", back_populates="invoice", cascade="all, delete-orphan",
                         order_by="PurchaseInvoiceItem.line_no")


class PurchaseInvoiceItem(Base):
    __tablename__ = "purchase_invoice_items"

    id = Column(Integer, primary_key=True, index=True)
    invoice_id = Column(Integer, ForeignKey("purchase_invoices.id", ondelete="CASCADE"), nullable=False, index=True)
    line_no = Column(Integer, nullable=False)
    supplier_code = Column(String(100), nullable=True)
    raw_name = Column(String(300), nullable=False)
    brand = Column(String(100), nullable=True)
    barcode = Column(String(50), nullable=True)
    oem_code = Column(String(100), nullable=True)
    quantity = Column(Numeric(12, 3), nullable=False)                # Faturadaki miktar
    unit = Column(String(20), nullable=True)                         # ADET, KOLI, KUTU ...
    pack_multiplier = Column(Integer, nullable=False, default=1)     # 1 fatura birimi = kaç stok adedi
    unit_price = Column(Numeric(14, 4), nullable=False)              # İskontosuz, KDV hariç
    discount_rates = Column(String(60), nullable=True)               # Kademeli: "10+5"
    vat_rate = Column(Numeric(5, 2), nullable=False, default=Decimal("20.00"))
    net_unit_cost = Column(Numeric(14, 4), nullable=True)            # Stok adedi başına, KDV hariç
    gross_unit_cost = Column(Numeric(14, 4), nullable=True)          # Stok adedi başına, KDV dahil
    line_total = Column(Numeric(12, 2), nullable=True)               # Faturada yazan satır toplamı (KDV hariç)
    warnings = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    ai_output = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)  # İlk okuma (düzeltme kıyası için)

    action = Column(String(10), nullable=True)                       # LINK | NEW | SKIP | None (karar bekliyor)
    spare_part_id = Column(Integer, ForeignKey("spare_parts.id", ondelete="SET NULL"), nullable=True, index=True)
    match_method = Column(String(10), nullable=True)                 # ALIAS | BARCODE | OEM | NAME | MANUAL
    candidates = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    new_part_name = Column(String(200), nullable=True)               # action=NEW: boşsa raw_name
    new_part_category = Column(String(100), nullable=True)

    # Onay anı görüntüsü; "Faturayı Geri Al" bunları kullanır.
    stock_added = Column(Integer, nullable=True)
    applied_cost = Column(Numeric(10, 2), nullable=True)
    created_part = Column(Boolean, nullable=False, default=False)
    prev_buy_price = Column(Numeric(10, 2), nullable=True)
    prev_last_purchase_price = Column(Numeric(10, 2), nullable=True)
    prev_avg_purchase_cost = Column(Numeric(10, 2), nullable=True)
    new_avg_purchase_cost = Column(Numeric(10, 2), nullable=True)

    invoice = relationship("PurchaseInvoice", back_populates="items")
    spare_part = relationship("SparePart")


class SupplierProductAlias(Base):
    """Tedarikçinin ürün kodu/adı -> stok kartı. Yalnız onaylanan faturadan öğrenilir."""
    __tablename__ = "supplier_product_aliases"
    __table_args__ = (UniqueConstraint("supplier_id", "alias_key", name="uq_supplier_alias_key"),)

    id = Column(Integer, primary_key=True, index=True)
    supplier_id = Column(Integer, ForeignKey("suppliers.id", ondelete="CASCADE"), nullable=False, index=True)
    alias_key = Column(String(310), nullable=False)                  # "C:<kod>" veya kod yoksa "N:<ad>"
    supplier_code = Column(String(100), nullable=True)
    raw_name = Column(String(300), nullable=True)
    spare_part_id = Column(Integer, ForeignKey("spare_parts.id", ondelete="CASCADE"), nullable=False, index=True)
    unit = Column(String(20), nullable=True)
    pack_multiplier = Column(Integer, nullable=False, default=1)
    confirm_count = Column(Integer, nullable=False, default=1)
    last_invoice_id = Column(Integer, ForeignKey("purchase_invoices.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=get_utc_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=get_utc_now, onupdate=get_utc_now)

    spare_part = relationship("SparePart")


class SalePriceUpdateQueue(Base):
    """Alışı değişen ürünlerin satış fiyatı inceleme kuyruğu (Faz 3 sayfası bunu yönetir).

    status: PENDING | APPLIED | DISMISSED | CANCELLED (kaynak fatura geri alındı)
    """
    __tablename__ = "sale_price_update_queue"
    __table_args__ = (Index("idx_sale_price_queue_status_created", "status", "created_at"),)

    id = Column(Integer, primary_key=True, index=True)
    spare_part_id = Column(Integer, ForeignKey("spare_parts.id", ondelete="CASCADE"), nullable=False, index=True)
    source = Column(String(20), nullable=False, default="INVOICE")   # INVOICE | MANUAL
    reason = Column(String(20), nullable=False, default="COST_CHANGE")  # COST_CHANGE | NEW_PRODUCT | MANUAL
    invoice_id = Column(Integer, ForeignKey("purchase_invoices.id", ondelete="SET NULL"), nullable=True, index=True)
    old_buy_price = Column(Numeric(10, 2), nullable=True)
    new_buy_price = Column(Numeric(10, 2), nullable=True)
    avg_purchase_cost = Column(Numeric(10, 2), nullable=True)
    current_sell_price = Column(Numeric(10, 2), nullable=True)
    suggested_sell_price = Column(Numeric(10, 2), nullable=True)     # Onay anındaki öneri
    applied_sell_price = Column(Numeric(10, 2), nullable=True)       # Kullanıcının onayladığı fiyat
    status = Column(String(20), nullable=False, default="PENDING")
    created_at = Column(DateTime(timezone=True), nullable=False, default=get_utc_now)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    reviewed_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    spare_part = relationship("SparePart")


class AppSetting(Base):
    """Anahtar/değer ERP ayarları (örn. staff_max_discount_percent)."""
    __tablename__ = "app_settings"

    id = Column(Integer, primary_key=True, index=True)
    key = Column(String(100), unique=True, index=True, nullable=False)
    value = Column(Text, nullable=True)
    updated_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_at = Column(DateTime(timezone=True), default=get_utc_now, onupdate=get_utc_now)


# ==============================================================================
# 7. GLOBAL SOFT-DELETE FİLTRESİ (İş Emri & Araç Arşivi)
# ==============================================================================
# Arşivlenen (is_deleted=True) iş emirleri ve araçlar tüm ORM sorgularından ve ilişki
# yüklemelerinden otomatik gizlenir. Arşiv ekranı/geri yükleme gibi yerler sorguya
# `.execution_options(include_deleted=True)` vererek arşivi de görebilir.
SOFT_DELETE_FILTERED_MODELS = (WorkOrder, TorosVehicle)


@event.listens_for(_OrmSession, "do_orm_execute")
def _apply_soft_delete_filter(execute_state):
    if (
        execute_state.is_select
        and not execute_state.is_column_load
        and not execute_state.execution_options.get("include_deleted", False)
    ):
        opts = [
            with_loader_criteria(
                mdl,
                lambda cls: or_(cls.is_deleted == False, cls.is_deleted.is_(None)),  # noqa: E712
                include_aliases=True,
            )
            for mdl in SOFT_DELETE_FILTERED_MODELS
        ]
        execute_state.statement = execute_state.statement.options(*opts)
