"""Bellek içi kayan pencere hız sınırı (tek Uvicorn süreci için; süreç yeniden başlayınca sıfırlanır)."""

import math
import threading
import time
from collections import deque
from typing import Deque, Dict

from fastapi import HTTPException, status

MAX_KEYS = 5000


class SlidingWindowLimiter:
    """Anahtar (IP / kullanıcı) başına `window_seconds` içinde en fazla `max_calls` çağrı."""

    def __init__(self, max_calls: int, window_seconds: int, action: str):
        self.max_calls = max_calls
        self.window_seconds = window_seconds
        self.action = action
        self._calls: Dict[str, Deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str) -> None:
        """Çağrıyı sayar; sınır aşıldıysa Türkçe mesajla 429 yükseltir (reddedilen çağrı sayılmaz)."""
        now = time.monotonic()
        with self._lock:
            if len(self._calls) > MAX_KEYS:
                self._calls = {
                    k: v for k, v in self._calls.items() if v and now - v[-1] < self.window_seconds
                }
            calls = self._calls.setdefault(key, deque())
            while calls and now - calls[0] >= self.window_seconds:
                calls.popleft()
            if len(calls) < self.max_calls:
                calls.append(now)
                return
            wait = max(1, math.ceil(self.window_seconds - (now - calls[0])))
        wait_text = f"{wait} saniye" if wait < 120 else f"{math.ceil(wait / 60)} dakika"
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Çok fazla {self.action} yapıldı. Lütfen {wait_text} sonra tekrar deneyin.",
            headers={"Retry-After": str(wait)},
        )

    def release(self, key: str) -> None:
        """Son sayılan çağrıyı geri alır (ör. başarılı giriş, başarısız deneme sayılmasın)."""
        with self._lock:
            calls = self._calls.get(key)
            if calls:
                calls.pop()

    def reset(self) -> None:
        with self._lock:
            self._calls.clear()


# Yalnız başarısız denemeler sayılır; dükkândaki cihazlar aynı modem IP'sini paylaştığı için IP sınırı
# hesap başına sınırdan (auth_router: 5 hatalı deneme / 5 dk) yüksektir.
login_limiter = SlidingWindowLimiter(10, 60, "hatalı giriş denemesi")
password_limiter = SlidingWindowLimiter(5, 60, "şifre değiştirme denemesi")
ai_limiter = SlidingWindowLimiter(20, 60, "yapay zeka sorgusu")
bulk_scan_limiter = SlidingWindowLimiter(5, 3600, "toplu fiyat taraması")
