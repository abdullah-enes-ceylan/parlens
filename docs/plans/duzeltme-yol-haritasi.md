# Parlens düzeltme yol haritası

_Hazırlanma: 2026-12-24. Kaynak: Claude ve Neon high'ın ayrı ayrı yaptığı incelemeler (kod: `fb4cdea`, PyPI 2.0.0)._
_Neon sohbeti: `42cdfdd7-ba4b-48e2-b7e0-fd318f04061c`._

İşaretler: **[D]** deneyerek doğrulandı, **[K]** kodda görüldü ama denenmedi, **[?]** önce denenmesi gerekiyor.

## Nasıl ilerleyeceğiz

Her adım tek başına biter ve ayrı commit olur. Adım sırası:

1. Hatayı gösteren testi yaz (önce başarısız olmalı).
2. Düzelt.
3. Bütün testleri çalıştır, gerçek kullanımda dene (geçici port ve log klasörüyle; agy denemelerinde Helium).
4. Enes'e göster. Onaydan sonra `main`'e birleştir, sonraki adıma geç.

Push, canlı kuruluma yükleme ve PyPI sürümü ayrıca onay ister.

## Durum

| Adım | Konu | Büyüklük | Durum |
|---|---|---|---|
| 1 | Kopyala düğmesi ve güvenlik açığı | Küçük | Bitti (24 Aralık) |
| 2 | Ayar dosyası güvenliği ve `parlens allow` | Küçük | Bitti (24 Aralık) |
| 2b | İzin paneli | Orta | Bitti (24 Aralık) |
| 3 | Çağıranın kimliği (Codex sorunları) | Orta | Bitti (24 Aralık), amblemlerle |
| 4 | Kaybolan iş sonucu ve oda hataları | Küçük | Bitti (24 Aralık) |
| 5 | Üç işletim sisteminde otomatik test | Küçük | Bitti (24 Aralık) |
| — | **2.0.1 sürümü** | | Karar 2 |
| 6 | agy'ye uzun istem | Orta | Bitti (24 Aralık) |
| 7 | Log dosyasının bozulması | Orta | Bitti (24 Aralık) |
| 8 | Süreçler ve Linux/macOS | Orta | Bitti (24 Aralık) |
| 9 | Kurulum deneyimi ve belgeler | Küçük | Bitti (24 Aralık) |
| 10 | Viewer rahatlığı | Orta | Bitti (24 Aralık) |
| — | **Sonraki sürüm** | | |
| 11 | Çok ajanlı Parlens | Büyük | Bitti (24 Aralık, 2.2.0-2.4.0); [ayrı plan](cok-ajanli-plan.md) |

---

## Bölüm A: 2.0.1'e girecekler

### Adım 1: Kopyala düğmesi ve güvenlik açığı

- **[D]** Mesajda `'` varsa Kopyala çalışmıyor; özel hazırlanmış bir mesajda düğmeye basınca mesajdaki kod çalışıyor. Yer: `viewer.py` 1869 (akış), 2294 (oda).

**Yapılacak:** Metni `onclick` içine gömmeyi bırak. Düğmeye yalnızca mesaj numarasını koy, metni tıklanınca bellekten oku. Satır içi `onclick` kullanan öbür düğmeleri de (daralt, iptal, kod kopyala, sohbet kimliği) aynı yola geçir.

**Bitti sayılır:** `'`, `"`, `<`, `` ` `` içeren mesajlar akışta ve odada aynen kopyalanıyor; mesajdaki kod çalışmıyor; satır içi `onclick` kalmadı.

### Adım 2: Ayar dosyası güvenliği

- **[D]** Başlatıldığı klasörde `config.json` varsa Parlens kullanıcının ayarları yerine onu okuyor, `agy_path` dahil (`config.py` 92).
- **[D]** Bozuk `config.json` uyarı vermeden varsayılanlara, yani başlatılan klasör + tüm ev dizinine düşüyor (`config.py` 186, 207).
- **[K]** `PARLENS_CONFIG` var olmayan bir dosyayı gösterirse o da sessizce atlanıyor.
- **[K]** `"viewer_port": null` gibi sayısal alanlar programı çökertiyor.

**Yapılacak:**
- Çalışma klasöründeki `config.json` artık kendiliğinden okunmasın. Proje klasöründeki dosyayı kullanmak isteyen `PARLENS_CONFIG` verir. Canlı kurulum ve `.bat`/`.sh` zaten bunu veriyor, etkilenmez.
- Bozuk ya da bulunamayan ayar dosyasında dosyanın yolunu ve nedenini söyleyip dur.
- Boş (`null`) sayısal alanlarda varsayılanı kullan.
- `parlens init -o` ile özel yol verilince kurulum örneğine `PARLENS_CONFIG` ekle.

**Karar 1 (24 Aralık, Enes):** Ayar dosyası yoksa yalnızca başlatılan klasör izinli; o da ev dizini ya da üstüyse hiçbir klasör. Parlens yine açılır, her çağrı izin komutunu gösterir.

**Eklenenler:** `parlens allow <klasör>` / `--remove` / liste; çalışan köprüler değişikliği yeniden başlatmadan görür; `parlens init` eski dosyayı `.bak` olarak saklar. İzin verme bilerek MCP aracı değil: ajan kendi iznini genişletemesin.

**Bitti sayılır:** Alakasız `config.json` bulunan klasörden başlatınca kullanıcının kendi ayarları geçerli; bozuk dosya anlaşılır hata veriyor.

### Adım 2b: İzin paneli (fikir: Enes)

İzinli olmayan klasör istenince kullanıcıya onay paneli çıksın.

1. **İstemcinin kendi paneli:** MCP "elicitation" isteği. SDK destekliyor; Claude Code 2.1.350 bağlanırken desteklediğini bildiriyor (form ve url, **[D]**). Panelin etkileşimli oturumda görünmesi, Codex ve Claude Desktop **[?]**. SDK belgesi, bazı istemcilerin kullanıcıya sormadan cevap verebileceğini söylüyor.
2. **Viewer paneli:** İstemci desteklemiyorsa istek viewer'da görünsün.
3. Hiçbiri yoksa bugünkü gibi komutlu hata.

**Yapılan:** İstemcinin panelinde yalnızca "bu oturum" izni var; "her zaman" viewer'da ve `parlens allow` komutunda. Reddedilen klasör 10 dakika yeniden sorulmaz. Ev dizini, üstü ve sürücü kökleri tıklamayla açılamaz. Claude Code'un panelini etkileşimli oturumda görmek **[?]**.

### Adım 3: Çağıranın kimliği (Codex sorunları)

- **[K]** Gönderen sabit `"claude"` (`runner.py` 755), viewer da sabit "Claude" basıyor (`viewer.py` 1826). `chat.md` (422, 432) ve dışa aktarma (2537) da öyle.
- **[D]** İstemcinin adı MCP bağlantısından okunabiliyor (`ctx.session.client_params.client_info`). Codex'in gerçekte gönderdiği ad **[?]**.
- **[K]** İstek kartında yalnızca hedef model görünüyor (`viewer.py` 1837).
- **[D]** Sayfa dili arayüz Türkçeyken bile `en` (`viewer.py` 556); çeviriye kapalı alan yok.

**Yapılacak:**
- **Kayıt:** İstemcinin adını, başlığını ve sürümünü her isteğe yaz.
- **Gösterim:** Bilinen istemciler kendi adı ve rengiyle, tanınmayanlar gönderdikleri adla, hiç ad gelmezse "MCP istemcisi" diye görünsün. Turuncu yalnızca Claude'un olsun.
- **Eski kayıtlar:** "Claude" olarak kalsın.
- **Rozet:** Hedef modeli "Hedef: …" diye yaz.
- **Çeviri:** Sayfa dilini seçilen dile eşitle; ad, rozet, model ve kod alanlarını çeviriye kapat.
- **Odalar:** `room_post` ile yazan istemci kendi adıyla görünsün.
- **Metinler:** Araç açıklamaları, boş ekran yazısı ve paket açıklamasındaki "Claude" varsayımını düzelt.

**Bitti sayılır:** Codex, Claude Code ve bilinmeyen istemci adıyla yapılan bağlantılar akışta, `chat.md`'de ve dışa aktarmada doğru görünüyor. Son kontrol arkadaşının gerçek Codex kurulumunda.

### Adım 4: Kaybolan iş sonucu ve oda hataları

- **[D]** 1 saatten uzun süren işin sonucu, alınmadan yeni iş başlatılırsa siliniyor (`runner.py` 1067). Süre işin başından sayılıyor, bitişinden sayılmalı.
- **[D]** Oda açarken model adı ve engelli model listesi denetlenmiyor (`room.py` 561).
- **[K]** Odada agy için model ve effort birlikte gönderilirse effort yok sayılıyor (`room.py` 485 ve sonrası).
- **[K]** agy turu tam başlarken Durdur'a basılırsa iptal kaçabiliyor.

**Bitti sayılır:** Dört durumun da testi var ve geçiyor.

### Adım 5: Üç işletim sisteminde otomatik test

- **[K]** Testler yalnızca sürüm yayınlanırken, yalnızca Linux ve Python 3.11'de çalışıyor.
- **[K]** Yayınlanacak paketin kendisi kurulup denenmiyor; etiket ile sürüm numarasının uyuştuğu denetlenmiyor.

**Yapılacak:** Her push'ta Windows, macOS ve Linux'ta test; yayından önce hazırlanan paketi temiz ortama kurup deneme; sürüm numarası denetimi. Depo gizli olduğu için bu testler GitHub Actions kotasından düşer.

**Bitti sayılır:** Üç sistemde de yeşil. Linux ilk kez gerçekten denenmiş olur; çıkan hatalar burada ya da Adım 8'de düzeltilir.

### 2.0.1 sürümü

**Karar 2:** PyPI sayfası gizli GitHub deposuna bağlantı veriyor, ziyaretçi 404 görüyor. Depo açılsın mı, yoksa bağlantılar şimdilik kaldırılsın mı?
Öneri: depo açılana kadar bağlantıları kaldır.

---

## Bölüm B: Sonraki sürüm

### Adım 6: agy'ye uzun istem

- **[D]** Windows'ta komut satırı sınırı (yaklaşık 32 bin karakter) aşılınca süreç başlatılamıyor; agy'ye istem bu yolla gidiyor (`runner.py` 838). Odadaki ilk agy turu bu sınıra ulaşabilir.
- **[K]** Linux/macOS'ta istemin tamamı süreç listesinde görünür.
- **[?]** `-` ile başlayan istem seçenek sanılabilir.
- **[D]** _(24 Aralık'ta denerken bulundu)_ agy, sürdürülen sohbette plan modunu uygulamıyor: `conversation_id` ile ya da odada ikinci turda dosya yazabiliyordu (5 denemede 5). 2.0.1'de de var.
- **[D]** _(24 Aralık'ta denerken bulundu)_ agy 200.000 bayttan uzun mesajın sonunu hata vermeden kesiyor.

**Sonuç:** İstem düz metin olarak stdin'den gidiyor (`--input-format stream-json` gerekmedi). Plan modunda `--settings` ile `write_file(*)` yasak. 180.000 bayttan uzun istem açık bir mesajla reddediliyor. Bu seçenekleri tanımayan eski agy'de `--print` kullanılıyor, plan modunda sohbet sürdürülmüyor.

**Yapılacak:** Önce agy'nin `--input-format stream-json` seçeneğini Helium ile dene: istem stdin'den gidiyor mu, plan modu korunuyor mu, sohbet devam ediyor mu, `/compact` ve `/` koruması çalışıyor mu? Çalışırsa geç. Çalışmazsa uzun istem için açık hata mesajı ver, başka yolu konuşalım.

### Adım 7: Log dosyasının bozulması

- **[D]** Birden çok süreç aynı anda yoğun yazınca `chat.jsonl` satırları karışıyor (zorlama testinde 1600 kaydın yaklaşık 200'ü kayboldu).

**Yapılacak:** Yazarken süreçler arası dosya kilidi. Aynı testte kayıp sıfır olmalı. Kilit alınamazsa agy işi etkilenmemeli.
**Sonuç:** Ortak kilit dosyası (`chat.lock`, `filelock.py`). Dört süreçli testte eski kod 5 turun 5'inde bozdu, yenisi hiç bozmadı. Kilit 2 saniyede alınamazsa kayıt yine yazılır.
`chat.jsonl`'in sınırsız büyümesi (arşivleme) ayrı konuşulacak.

### Adım 8: Süreçler ve Linux/macOS

- **[K]** `service.token` varsayılan izinle oluşuyor; aynı makinedeki başka kullanıcılar okuyabilir. Token ayrıca viewer sayfasının içinde de var, yani dosya izni tek başına yetmez.
- **[K]** Ana süreç erken kapanırsa alt süreçler açık kalabiliyor (`kill_process_tree`).
- **[K]** Ekransız Linux'ta `--open` sorun çıkarabilir; servis erken çökerse nedeni kayboluyor.
- **[K]** npm araçları: aynı adlı iki proje aynı log dosyasına yazıyor, eşzamanlı çağrıda kilit yok, süre dolunca alt süreçler kalabiliyor.

**Sonuç:** Log klasörü (0700) ve token (0600) kullanıcıya özel, grup üzerinden süreç durdurma, npm için ayrı log + kilit + süre dolunca alt süreçleri durdurma, ekransız `--open`, çökme nedeni. 148 test Windows'ta ve Ubuntu'da (WSL) geçti. Windows'ta ana süreci önceden kapanmış alt süreçler hâlâ bulunamıyor.

### Adım 9: Kurulum deneyimi ve belgeler

- `parlens init` ve README'ye Codex ve genel MCP örneği.
- `parlens doctor`: agy çalışıyor mu, `claude` var mı, servis aynı log klasörünü mü kullanıyor.
- README: eski oda düzeni, eksik `agy_compact` aracı, eksik ortam değişkenleri, PyPI'de kırılan göreli bağlantılar.
- "AL" logosu; "npm Logları" sekmesinde görünen `service.log`.
- Linux menü kısayolu (daha önce "sonra" denmişti).

**Sonuç:** Kısayol dışındakiler yapıldı; Linux menü kısayolu sonradan eklendi (`parlens shortcut`). Codex ayarı resmî belgeye göre yazıldı, gerçek Codex'te denenmedi.

### Adım 10: Viewer rahatlığı

- **[K]** 900 pikselden dar ekranda kenar çubuğu ve sekmeler kayboluyor.
- **[K]** Oda açıkken 1,5 saniyede bir bütün mesajlar yeniden indiriliyor; yalnızca yeniler alınmalı.
- **[K]** Akışta her değişiklikte bütün kartlar yeniden çiziliyor, seçili metin kayboluyor.
- **[K]** Satır içi koddaki `*` işaretleri kalın/italik sanılıyor.
- **[K]** Odada 2500 karakterden uzun mesajın gerisi ajanlara gitmiyor; en azından cevaplanan mesaj tam gitmeli.
- Klavyeyle gezinme ve ekran okuyucu etiketleri.

---

## Bölüm C: Çok ajanlı Parlens (Adım 11)

Başlangıçta yön tekti: her MCP istemcisi yalnızca agy'yi çalıştırabiliyordu. 2.3.0'dan beri Claude, Codex ve agy birbirini çağırabiliyor, 2.4.0'dan beri aynı odada çalışabiliyor. Beş maddenin hepsi bitti.

1. Ortak ajan katmanı (agy'ye özel kısımları ayır).
2. Claude'u hedef yap (çalıştırma kodu odalarda var).
3. Codex'i hedef yap (önce CLI'nin çıktı biçimi ve izin modları denenmeli).
4. Döngü koruması (derinlik sınırı).
5. Odalara başka ajan ekleme.

Ayrı plan: [cok-ajanli-plan.md](cok-ajanli-plan.md) (24 Aralık). Adım 3'teki çağıran kaydı ve Adım 6'daki stdin çalışması bunun ilk parçaları.

## Kapsam dışı

- Viewer'ı aynı bilgisayardaki başka kullanıcılara karşı kapatma: Parlens kişisel bilgisayar için, paylaşılan sunucular hedef değil (Enes'in kararı, 24 Aralık).
- Aynı makinedeki kötü niyetli programlara karşı tam koruma: böyle bir program agy'yi zaten doğrudan çalıştırabilir.
- Dosya bölme ya da baştan yazma: `viewer.py` büyük, ama düzeltmelerle karıştırılmayacak.
