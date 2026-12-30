"""
On-Par Enterprise ERP - AI Pricing & Opportunity Pydantic Schemas
"""

import json

from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Optional, List, Dict, Any
from datetime import datetime


class ExtractedMarketData(BaseModel):
    """
    LLM'den dönen ve Pydantic ile doğrulanan pazar araştırma verisi.
    """
    oem_code: str = Field(..., description="Aranan OEM veya parça referans kodu")
    part_name: Optional[str] = Field(None, description="Parçanın ticari tam adı")
    brand: Optional[str] = Field(None, description="Parça veya üretici markası (Bosch, Valeo vb.)")
    price: float = Field(default=0.0, description="Güncel tespit edilen fiyat (TL)")
    currency: str = Field(default="TRY", description="Para birimi")
    in_stock: bool = Field(default=True, description="Ürün stokta var mı?")
    stock_status: Optional[str] = Field(default="Stokta Var", description="Stok açıklama durumu")
    is_discounted: bool = Field(default=False, description="Ürün indirimde mi?")
    original_price: Optional[float] = Field(None, description="İndirim öncesi liste fiyatı")
    discount_percentage: Optional[float] = Field(None, description="İndirim oranı (%)")
    source_site: Optional[str] = Field(None, description="Verinin çekildiği web sitesi/kaynak")
    source_url: Optional[str] = Field(None, description="Ürün doğrudan linki")
    notes: Optional[str] = Field(None, description="Model veya uyumluluk detayları")
    brand_match: bool = Field(default=True, description="Katalog markası ile tam/doğrulanmış eşleşme")
    brand_detected: Optional[str] = Field(None, description="Sayfada/teklifte tespit edilen asıl marka")
    validation_error: Optional[str] = Field(None, description="Hata/Uyuşmazlık kodu (örn: BRAND_MISMATCH)")
    extracted_prices: List[float] = Field(default_factory=list, description="Google Shopping'den çekilen tüm fiyatlar")
    median_price: Optional[float] = Field(None, description="Çekilen fiyatların ortancası (Consensus)")
    # 3 katmanlı fiyat ajanı kanıtları (opsiyonel; eski istemciler etkilenmez)
    min_price: Optional[float] = Field(None, description="Filtrelenmiş en düşük piyasa fiyatı")
    max_price: Optional[float] = Field(None, description="Filtrelenmiş en yüksek piyasa fiyatı")
    source_count: Optional[int] = Field(None, description="Fiyat bulunan farklı kaynak sayısı")
    price_sources: Optional[List[Dict[str, Any]]] = Field(None, description="[{source_name,url,price,title,tier}]")
    tiers_used: Optional[List[str]] = Field(None, description="Kullanılan araştırma katmanları")
    # Faz 1 kanıt alanları
    confidence_score: Optional[int] = Field(None, description="0-100 güven puanı")
    source_name: Optional[str] = Field(None, description="Medyana en yakın ilanın kaynağı (alan adı)")
    raw_matched_title: Optional[str] = Field(None, description="Eşleşen ilanın ham başlığı")
    vat_included: Optional[bool] = Field(None, description="Fiyat KDV dahil mi (perakende TL ilan)")
    match_type: Optional[str] = Field(None, description="EXACT | EQUIVALENT")
    diagnostics: Optional[Dict[str, Any]] = Field(None, description="Yönetici teşhis özeti (hakem türü, elenen ilan örnekleri)")

    model_config = ConfigDict(extra="ignore")


class SparePartApprovalItem(BaseModel):
    """
    needs_manual_review == True olan ve frontend onay masasına sunulacak parça modeli.
    """
    id: int
    barcode: Optional[str] = None
    name: str
    brand: Optional[str] = None
    category: Optional[str] = None
    model: Optional[str] = None
    oem_code: Optional[str] = None
    stock_quantity: Optional[int] = 0
    buy_price: float = 0.0
    sell_price: float = 0.0
    proposed_buy_price: Optional[float] = None
    needs_manual_review: bool = False
    is_opportunity: Optional[bool] = False
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class PendingApprovalResponse(BaseModel):
    """
    %15 fiyat güvenlik duvarına takılan ve patron onayı bekleyen kayıtlar.
    """
    id: int
    spare_part_id: int
    oem_code: Optional[str] = None
    part_name: str
    current_price: float
    market_price: float
    price_type: str
    change_percentage: float
    source_site: Optional[str] = None
    source_url: Optional[str] = None
    status: str
    note: Optional[str] = None
    created_at: datetime
    reviewed_at: Optional[datetime] = None
    reviewed_by: Optional[int] = None
    # Fiyat ajanı kanıtları (raw_extracted_data JSON'undan türetilir; opsiyonel)
    min_price: Optional[float] = None
    median_price: Optional[float] = None
    max_price: Optional[float] = None
    source_count: Optional[int] = None
    price_sources: Optional[List[Dict[str, Any]]] = None
    tiers_used: Optional[List[str]] = None
    # Faz 1 kanıt alanları (eski sunucu/istemcilerde null)
    confidence_score: Optional[int] = None
    source_name: Optional[str] = None
    raw_matched_title: Optional[str] = None
    vat_included: Optional[bool] = None
    fetched_at: Optional[datetime] = None
    is_outlier: Optional[bool] = None
    match_type: Optional[str] = None
    # Yalnız fiyatı bulunamayan/hatalı kayıtta dolu ("Neden?" penceresi); eski taramalarda null
    scan_detail: Optional[Dict[str, Any]] = None

    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="before")
    @classmethod
    def _attach_market_evidence(cls, data: Any) -> Any:
        raw = getattr(data, "raw_extracted_data", None) if not isinstance(data, dict) else data.get("raw_extracted_data")
        if not raw:
            return data
        try:
            evidence = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except Exception:
            return data
        if not isinstance(evidence, dict):
            return data
        if not isinstance(data, dict):
            data = {name: getattr(data, name, None) for name in cls.model_fields if hasattr(data, name)}
        else:
            data = dict(data)
        for key in ("min_price", "median_price", "max_price", "source_count", "price_sources", "tiers_used"):
            if data.get(key) is None and evidence.get(key) is not None:
                data[key] = evidence.get(key)
        if data.get("status") in ("NOT_FOUND", "ERROR"):
            from services.agent_learning import scan_detail

            data["scan_detail"] = scan_detail(raw)
        return data


class OpportunityProductResponse(BaseModel):
    """
    Flutter mobil uygulamasında gösterilecek Fırsat Ürünleri.
    """
    id: int
    spare_part_id: Optional[int] = None
    oem_code: Optional[str] = None
    part_name: str
    brand: Optional[str] = None
    market_price: float
    reference_price: float
    discount_percentage: float
    source_site: Optional[str] = None
    source_url: Optional[str] = None
    stock_status: str
    status: str
    is_active: bool
    details: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class ApprovalActionRequest(BaseModel):
    """
    Patronun fiyat onay/red aksiyonu. Varsayılan onay yalnız perakende piyasa referansını yazar;
    alış/satış fiyatı ancak açık işaretle değişir (toplu onay ile aynı).
    """
    action: str = Field(..., description="'APPROVE' (Onayla) veya 'REJECT' (Reddet)")
    update_buy_price: bool = Field(default=False, description="Alış fiyatını piyasa fiyatıyla değiştir")
    update_sell_price: bool = Field(default=False, description="Satış fiyatını piyasa fiyatına eşitle")
    apply_to_sell_price: bool = Field(
        default=False,
        description="Kâr marjını koruyarak satışı güncelle; yalnız update_buy_price ile birlikte etkilidir",
    )
    custom_sell_price: Optional[float] = Field(None, description="Manuel belirlenen yeni satış fiyatı")
    note: Optional[str] = Field(None, description="Patron onay/red notu")


class BulkApproveRequest(BaseModel):
    """Toplu onay. Varsayılan: yalnız perakende piyasa referansı yazılır; alış/satış açıkça istenirse değişir."""
    ids: List[int] = Field(..., min_length=1, max_length=500)
    confirm_outliers: bool = Field(default=False, description="is_outlier=true kayıtlar için açık onay")
    update_buy_price: bool = Field(default=False, description="Alış fiyatını piyasa fiyatıyla değiştir")
    update_sell_price: bool = Field(default=False, description="Satış fiyatını piyasa fiyatına eşitle")
    note: Optional[str] = None


class BulkIdsRequest(BaseModel):
    """Toplu reddet / sil."""
    ids: List[int] = Field(..., min_length=1, max_length=500)
    note: Optional[str] = None


class ZeroPriceCleanupRequest(BaseModel):
    """0 TL / fiyatsız açık kayıtları temizleme. confirm=false ise yalnız önizleme döner."""
    confirm: bool = False
    mode: str = Field(default="reject", description="'reject' (REJECTED yap) veya 'delete' (kuyruktan sil)")


class PriceHistoryResponse(BaseModel):
    id: int
    spare_part_id: int
    field: str
    old_price: Optional[float] = None
    new_price: Optional[float] = None
    source: str
    approval_id: Optional[int] = None
    batch_id: Optional[str] = None
    user_id: Optional[int] = None
    note: Optional[str] = None
    created_at: Optional[datetime] = None
    reverted_at: Optional[datetime] = None
    reverted_by: Optional[int] = None

    model_config = ConfigDict(from_attributes=True)


class OpportunityActionRequest(BaseModel):
    """
    Fırsat ürünü durum güncellemesi.
    """
    status: str = Field(..., description="'Sipariş Verilebilir', 'Sipariş Edildi', 'Kapatıldı'")
    is_active: Optional[bool] = None
    details: Optional[str] = None


class AgentRunSummary(BaseModel):
    """
    Ajan çalıştırma raporu.
    """
    status: str
    message: str
    total_scanned: int
    auto_updated: int
    approvals_created: int
    opportunities_found: int
    validation_rejected: int = 0
    not_found: int = 0
    error_count: int = 0
    dry_run: bool = False
    errors: List[str] = []
    duration_seconds: float = 0.0
    updated_items: List[Dict[str, Any]] = []
    opportunity_details: List[Dict[str, Any]] = []
    validation_rejected_items: List[Dict[str, Any]] = []
    scan_report: Optional[List[Dict[str, Any]]] = None
    reason_counts: Optional[Dict[str, int]] = None  # scan_report içindeki reason_code dağılımı
    llm_unavailable_count: Optional[int] = None  # yapay zekâ 503/504 verdiği için sezgisel hakemle taranan ürün

    model_config = ConfigDict(extra="ignore")


class AgentStatusResponse(BaseModel):
    """
    Ajanın mevcut durumu ve metrikleri.
    """
    is_running: bool
    last_run_time: Optional[datetime] = None
    last_summary: Optional[Dict[str, Any]] = None
    pending_approvals_count: int
    active_opportunities_count: int
