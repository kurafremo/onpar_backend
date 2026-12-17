# GÖREV: OnPar Otonom Fiyat Güncelleme ve Fırsat Ajanı (V2.0 - Enterprise)

**Amaç:**
OnPar veritabanındaki aktif yedek parçaları `kaynaklar.md` dosyasındaki B2B ve B2C sitelerde taramak, fiyat değişimlerini ve fırsatları tespit etmek ve veritabanı güvenliğini (Zero-Touch Policy) ihlal etmeden raporlamak.

**Girdi:**
- Sistemden sağlanan `oem_code` (Orijinal Parça Kodu) ve `brand` (İstenen Marka).
- `kaynaklar.md` dosyasında tanımlanmış tedarikçi ve rakip web hedefleri.

**Yapılacaklar:**
1. Parçanın `oem_code` değerini kullanarak hedeflerde web taraması (Scraping) yap.
2. Çıkan sonuçlarda SIKI MARKA EŞLEŞTİRMESİ (Strict Brand Matching) uygula. Katalog markasıyla uyuşmayan muadil ürünleri ele.
3. Geçerli satıcılardaki fiyatları topla, %500 gibi hatalı sıçrama yapan (outliers) uç değerleri at ve Ortanca (Median) piyasa fiyatını hesapla.
4. Çıkan sonucu Pydantic/JSON formatında ana motora (Pricing Engine) teslim et.

**Çıktı Biçimi (LLM JSON Formatı):**
Çıktı KESİNLİKLE yapılandırılmış JSON formatında olmalıdır (Markdown kod blokları veya ekstra metin olmadan).
Örnek:
{
  "oem_code": "11428507683",
  "brand_detected": "Bosch",
  "brand_match": true,
  "validation_error": null,
  "price": 1250.50,
  "in_stock": true,
  "notes": "ParçaFilosu ve AloParça ortanca fiyatı baz alındı."
}

**Yasaklar (Strict Constraints & Guardrails):**
- Veritabanındaki `sell_price` veya `buy_price` alanlarını DOĞRUDAN GÜNCELLEMEYE ÇALIŞMA (Zero-Touch Politikası). Kararı ana motor verecektir.
- BULUNAMAYAN ÜRÜNLERİ SESSİZCE ATLAMA (DO NOT SKIP). Eğer ürün sitelerde yoksa, fiyat "0" ise veya sayfa Captcha/Cloudflare engeline takıldıysa `continue` deyip döngüyü kırmak yasaktır. Bu durumu mutlaka JSON içinde `price: 0.0` ve `notes: "NOT_FOUND / CAPTCHA"` olarak ana motora raporla.
- `kaynaklar.md` dışında hiçbir genel e-ticaret sitesinden (Örn: N11, Amazon) veri çekme.

**Bitti Sayılması İçin (Kabul Ölçütü):**
- Döngüye giren HER BİR parça için (hata alsa, bulamasa veya engellense bile) mutlaka bir log/JSON üretilmiş olmalıdır.
- Hiçbir OEM kodu arka planda sessizliğe (deadlock) gömülmemelidir.

**Takılırsan (Hata Yönetimi - Zombileşme Koruması):**
Bir sitede HTTP Timeout yaşarsan veya "I'm not a robot" (Cloudflare/Captcha) çıkarsa, o sitede 15 saniyeden fazla bekleme. Beklemeyi kes, `raw_html`'i boş ver ve "TAKILDIM: Captcha Engeli" diyerek bir sonraki ürüne/kaynağa geç.
