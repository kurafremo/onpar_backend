"""On-Par ERP - Alış Faturası İçe Aktarma Şemaları (Faz 2)"""

from datetime import date
from decimal import Decimal
from typing import List, Literal, Optional

from pydantic import BaseModel, Field


class InvoiceItemUpdate(BaseModel):
    """id boşsa satır eklenir (okumada atlanan satır). Gönderilmeyen alan değişmez."""
    id: Optional[int] = None
    supplier_code: Optional[str] = Field(None, max_length=100)
    raw_name: Optional[str] = Field(None, max_length=300)
    brand: Optional[str] = Field(None, max_length=100)
    barcode: Optional[str] = Field(None, max_length=50)
    oem_code: Optional[str] = Field(None, max_length=100)
    quantity: Optional[Decimal] = Field(None, ge=0, le=1_000_000)
    unit: Optional[str] = Field(None, max_length=20)
    pack_multiplier: Optional[int] = Field(None, ge=1, le=10_000)
    unit_price: Optional[Decimal] = Field(None, ge=0, le=10_000_000)
    discount_rates: Optional[str] = Field(None, max_length=60, description='Kademeli iskonto, ör. "10+5"')
    vat_rate: Optional[Decimal] = Field(None, ge=0, le=100)
    line_total: Optional[Decimal] = Field(None, ge=0, le=100_000_000)
    action: Optional[Literal["LINK", "NEW", "SKIP"]] = None
    spare_part_id: Optional[int] = None
    new_part_name: Optional[str] = Field(None, max_length=200)
    new_part_category: Optional[str] = Field(None, max_length=100)


class InvoiceUpdate(BaseModel):
    supplier_id: Optional[int] = None
    create_supplier: bool = False  # Faturadaki ünvan/VKN ile yeni tedarikçi aç
    invoice_no: Optional[str] = Field(None, max_length=50)
    invoice_date: Optional[date] = None
    due_date: Optional[date] = None
    subtotal: Optional[Decimal] = Field(None, ge=0, le=100_000_000)
    payable_total: Optional[Decimal] = Field(None, ge=0, le=99_999_999)
    items: List[InvoiceItemUpdate] = Field(default_factory=list, max_length=500)


class InvoiceApprove(BaseModel):
    confirm_warnings: bool = False
    register_debt: bool = False
    due_date: Optional[date] = None
    # Boşsa son seçim (app_settings: invoice_cost_includes_vat), o da yoksa KDV dahil
    cost_includes_vat: Optional[bool] = None


class InvoiceReject(BaseModel):
    note: Optional[str] = Field(None, max_length=500)


class InvoiceRevert(BaseModel):
    note: Optional[str] = Field(None, max_length=500)
    force: bool = False  # Ürün satılmışsa stok eksiye düşse de geri al
