# OnPar Fiyat Ajanı - Hedef Kaynaklar ve Tarama Kuralları (V2.0 - Enterprise)

## 1. YETKİLİ B2B TEDARİKÇİ AĞI (Birincil Referans - Maliyet ve Fırsat Çıkarma)
Bu siteler, bizim toptan alış fiyatlarımızı (buy_price) denetlemek veya fırsat ürünü yakalamak için taranacaktır. Ajan, buralardaki en düşük fiyatları baz almalıdır.

*   **Dinamik Otomotiv B2B:** `https://b2b.dinamikotomotiv.com.tr/arama?q={oem_kodu}`
*   **Motor Aşin B2B:** `https://b2b.motorasin.com/search?keyword={oem_kodu}`
*   **Martaş Otomotiv:** `https://b2b.martas.com.tr/urun-arama?ref={oem_kodu}`
*   **Başbuğ Oto (Egemot vb.):** `https://b2b.basbug.com.tr/katalog?q={oem_kodu}`

## 2. B2C RAKİP SİTELER (İkincil Referans - Piyasa Satış Fiyatı Konsensüsü)
Bu siteler, piyasadaki son kullanıcı (perakende) satış fiyatlarını analiz edip, bizim `sell_price` (satış fiyatı) rekabetimizi belirlememiz için taranacaktır. Birden fazla rakip varsa "Ortanca (Median)" fiyat kullanılacaktır.

*   **ParçaFilosu:** `https://www.parcafilosu.com/arama?q={oem_kodu}`
*   **AloParça:** `https://www.aloparca.com/arama?q={oem_kodu}`
*   **Otoparcasan:** `https://www.otoparcasan.com/arama?q={oem_kodu}`
*   **ParçaTreni:** `https://www.parcatreni.com/arama?q={oem_kodu}`
*   **Google Shopping (Agregator):** `https://www.google.com/search?q={brand}+{oem_kodu}+fiyat&tbm=shop`

## 3. TARAMA VE FİLTRELEME KURALLARI (Kesin Kısıtlamalar)
*   **Marka Kesinliği (Strict Matching):** Arama sonuçlarında listelenen ürünün markası, bizim veritabanımızdaki marka ile BİREBİR uyuşmalıdır. Örn: Bosch aranırken, uyumlu yan sanayi 'BSG' veya 'Mais' çıkarsa bu veri KESİNLİKLE reddedilecektir (BRAND_MISMATCH).
*   **Boşluk Temizliği:** `{oem_kodu}` parametresi URL'e enjekte edilirken aradaki tüm boşluklar silinmelidir (Örn: `11 42 8 507 683` yerine `11428507683` olarak sorgulanmalıdır).
*   **Fiyat Formatı:** KDV dahil fiyatlar baz alınacaktır. Kargo ücretleri fiyata dahil edilmeyecektir.
