import logging
import os
import requests
import urllib3

# Yerel Windows ortamı için SSL uyarılarını gizle
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger("onpar_notifications")

# OneSignal Anahtarları
ONESIGNAL_APP_ID = os.environ.get("ONESIGNAL_APP_ID", "")
ONESIGNAL_REST_KEY = os.environ.get("ONESIGNAL_REST_KEY", "")

def send_b2b_push_notification(title: str, body: str, data: dict = None):
    """Mevcut OneSignal Mobil Push Bildirim Motoru."""
    if not ONESIGNAL_APP_ID or not ONESIGNAL_REST_KEY:
        return

    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": f"Basic {ONESIGNAL_REST_KEY}"
    }
    payload = {
        "app_id": ONESIGNAL_APP_ID,
        "included_segments": ["Subscribed Users"],
        "headings": {"en": title, "tr": title},
        "contents": {"en": body, "tr": body},
        "data": data or {}
    }
    try:
        requests.post("https://onesignal.com/api/v1/notifications", headers=headers, json=payload, timeout=5)
    except Exception as e:
        logger.error(f"Push bildirim iletim hatası: {e}")

def send_telegram_message(message: str):
    """Ajanın raporlarını yöneticiye HTML formatında Telegram mesajı olarak gönderir."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    
    if not token or not chat_id:
        logger.warning("Telegram ayarları eksik. Mesaj gönderilmedi.")
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id, 
        "text": message, 
        "parse_mode": "HTML"
    }
    
    try:
        # verify=False parametresi Windows'taki SSL kısıtlamalarını aşar
        requests.post(url, data=payload, timeout=5, verify=False)
    except Exception as e:
        logger.error(f"Telegram mesajı gönderilemedi: {e}")