"""Fiyat değişiklik defteri (price_history) yazımı. Commit ETMEZ; çağıranın transaction'ına katılır."""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

import models
from models import to_decimal


def record_price_change(
    db: Session,
    part: models.SparePart,
    field: str,
    new_value: Optional[Decimal],
    *,
    source: str,
    user_id: Optional[int],
    approval_id: Optional[int] = None,
    batch_id: Optional[str] = None,
    note: Optional[str] = None,
) -> Optional[models.PriceHistory]:
    """Parça fiyat alanını değiştirir ve price_history satırı yazar (değer aynıysa yazmaz)."""
    old_raw = getattr(part, field)
    old_value = to_decimal(old_raw) if old_raw is not None else None
    new_q = to_decimal(new_value) if new_value is not None else None
    if old_value == new_q:
        return None
    setattr(part, field, new_q)
    row = models.PriceHistory(
        spare_part_id=part.id,
        field=field,
        old_price=old_value,
        new_price=new_q,
        source=source,
        approval_id=approval_id,
        batch_id=batch_id,
        user_id=user_id,
        note=(note or None),
        created_at=datetime.now(timezone.utc),
    )
    db.add(row)
    return row
