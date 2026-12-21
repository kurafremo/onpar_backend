"""On-Par ERP - Satış Fiyatı Güncelleme Merkezi Şemaları (Faz 3)"""

from decimal import Decimal
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, model_validator

BaseCost = Literal["LAST", "AVG"]
SuggestionMode = Literal["KEEP_MARGIN", "FIXED", "CATEGORY"]
MAX_PRICE = Decimal("99999999.99")  # Numeric(10, 2)


class QueueAdd(BaseModel):
    spare_part_id: int


class SuggestRequest(BaseModel):
    ids: List[int] = Field(..., min_length=1, max_length=1000)
    base_cost: BaseCost = "LAST"
    mode: SuggestionMode = "KEEP_MARGIN"
    percent: Optional[Decimal] = Field(None, ge=0, le=1000, description="mode=FIXED: maliyete eklenecek yüzde")
    round_to: Optional[Literal[5, 10]] = None

    @model_validator(mode="after")
    def _percent_required(self):
        if self.mode == "FIXED" and self.percent is None:
            raise ValueError("Sabit oran için yüzde girin.")
        return self


class ApplyPrice(BaseModel):
    """new_sale_price <= 0 serviste satır bazında açıklamayla reddedilir."""
    new_sale_price: Decimal = Field(..., le=MAX_PRICE)
    # Ekranda gösterilen öneri; yalnız geri bildirim günlüğü için. Boşsa varsayılan öneri hesaplanır.
    suggested_sale_price: Optional[Decimal] = Field(None, gt=0, le=MAX_PRICE)
    suggestion_mode: Optional[str] = Field(None, max_length=20)


class ApplyItem(ApplyPrice):
    id: int


class ApplyOptions(BaseModel):
    base_cost: BaseCost = "LAST"
    allow_below_cost: bool = False
    note: Optional[str] = Field(None, max_length=500)


class ApplyRequest(ApplyOptions):
    items: List[ApplyItem] = Field(..., min_length=1, max_length=1000)


class SingleApplyRequest(ApplyOptions, ApplyPrice):
    pass


class DismissRequest(BaseModel):
    ids: List[int] = Field(..., min_length=1, max_length=1000)
