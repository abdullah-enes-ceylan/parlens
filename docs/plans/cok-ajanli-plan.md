# Çok ajanlı Parlens planı

_Hazırlanma: 2026-12-24. Claude hazırladı, Neon high görüş verdi (sohbet `b68d6056`). Durum adım tablosunda._

## Hedef

Başlangıçta yön tekti: her MCP istemcisi yalnızca Antigravity'yi (agy) çalıştırabiliyordu. Hedefe 2.3.0 ile ulaşıldı, 2.4.0 ile Codex odalara da girdi; plan bitti:

| Çağıran | Başlangıç | Hedef |
| --- | --- | --- |
| Claude | agy | agy, Codex |
| Codex | agy | agy, Claude |
| agy (Antigravity) | - | Claude, Codex |
| Cursor ve diğerleri | agy | agy, Claude, Codex |

Bir projede konuştuğun ajan ana ajandır; işin parçalarını diğer ikisine, istersen aynı anda, verir ve sonuçları toplar.

Hepsi aynı viewer'da görünür; aynı klasör izni, durdurma, takılma koruması ve kayıt geçerli olur.

## Kurallar

1. **Varsayılan salt okunur.** Çağrılan ajan ancak açıkça `accept-edits` istenirse dosya değiştirir. Bu, her ajanda hem yeni hem sürdürülen sohbette gerçek denemeyle doğrulanır (agy'deki plan modu açığının dersi).
2. **Tek kat.** Çağrılan ajan Parlens üzerinden başka ajan çağıramaz. Sonsuz döngü ve kota yakma riski böyle biter.
3. **`ask_agy` araçları aynı kalır.** Mevcut kurulumlar bozulmaz.
4. **Yalnızca kurulu ajanlar görünür.** Ayardan kapatılabilir (`disabled_agents`).
5. Küçük adımlar: her adım ayrı dal, önce test, sonra gerçek deneme, sonra onay.

## Bildiklerimiz

| Konu | Durum |
| --- | --- |
| Claude'un plan modu dosya aracını engelliyor ama kabuk komutuyla yazmayı engellemiyor (`echo x > b.txt` çalıştı) | Denendi (24 Aralık) |
| Salt okunur Claude: `--permission-mode dontAsk` + `--setting-sources ""` + sınırlı `--tools`. Yeni, sürdürülen ve oda sohbetinde yazmalar reddediliyor, `git log` çalışıyor | Denendi (24 Aralık) |
| Claude sohbeti başka klasörden de sürdürülebiliyor | Denendi (24 Aralık) |
| Claude'u çalıştırma, çıktısını okuma, durdurma kodu | Odalarda var ve çalışıyor |
| Claude `--strict-mcp-config` ile kullanıcının MCP sunucularını yüklemiyor | Denendi |
| Codex: `codex exec --json -` istemi stdin'den alıyor, olayları satır satır yazıyor | Denendi (24 Aralık) |
| Codex'in salt okunur sandbox'ı yeni ve sürdürülen sohbette tutuyor; izin her çağrıda `resume`'dan önce açıkça veriliyor | Denendi (24 Aralık) |
| Codex'te `.rules` dosyasındaki izin kuralı komutu sandbox dışında çalıştırıyor, salt okunurda bile yazıyor; `--ignore-rules` bunu kapatıyor | Denendi (24 Aralık) |
| `--ignore-user-config` Codex'in MCP sunucularını kapatıyor, `AGENTS.md` yine okunuyor. Windows'ta sandbox türü ayrıca verilmezse Codex hiçbir komutu çalıştırmıyor | Denendi (24 Aralık) |
| Codex ilk kullanımda eklenti listesini arka planda indiriyor ve çıktıyı açık tutuyor; `--disable plugins` bunu önlüyor | Denendi (24 Aralık) |
| Aynı Codex sohbetini iki çağrı aynı anda sürdüremiyor | Denendi (24 Aralık) |
| Codex'in Linux ve macOS sandbox'ı, gerçek kota dolması hatası | Denenmedi |
| Codex, MCP sunucularına ortam değişkenlerinin çoğunu geçirmiyor; süreç zinciri kontrolü ise agy, Claude ve Codex'te çalışıyor | Denendi (24 Aralık) |
| Codex ana ajan olarak Parlens üzerinden agy'yi çağırabiliyor | Denendi (24 Aralık) |
| `codex exec` onay soramadığı için MCP araçlarını varsayılanda reddediyor (`default_tools_approval_mode = "approve"` gerekir); ekransız agy de `mcp(...)` izni istiyor | Denendi (24 Aralık) |
| agy, Parlens üzerinden Claude'u çağırabiliyor; kendini `antigravity-client` diye tanıtıyor. `agy mcp add` geçici bir ev klasöründe denendi | Denendi (24 Aralık) |
| Codex, Parlens üzerinden Claude'u çağırabiliyor | Denendi (24 Aralık) |
| Bu bilgisayarda Codex CLI 0.180.0 kurulu ve ChatGPT hesabıyla giriş yapılmış | Bakıldı (24 Aralık) |
| `codex mcp-server` kaldırıldı, `app-server` deneysel; yol `codex exec` | Resmî belge |

## Tasarım

**Araçlar.** İki yeni araç: `ask_agent(agent, ...)` ve `ask_agent_start(agent, ...)`. Sonuç alma, durdurma ve listeleme için mevcut `ask_agy_result / cancel / list` bütün işlerde çalışır. `analyze_files`, `adversarial_review` ve `deep_search` isteğe bağlı `agent` alır (varsayılan agy). Ajan başına ayrı araç eklemiyoruz: araç listesi her sohbette token harcıyor.

**Kod.** Yeni `backends.py`: her ajan için küçük bir parça (programı bul, komutu kur, çıktıyı oku, sonucu yorumla). İş takibi, canlı durum, kilit ve kayıt `AgyRunner`'da ortak kalır; model yedekleme ve `agy_compact` agy'ye özel kalır. Her kayda `agent` alanı eklenir; alanı olmayan eski kayıtlar agy sayılır.

**Döngü koruması, iki katman:**
1. Parlens'in başlattığı ajanın ortamına işaret konur (`PARLENS_NESTED`); içinde açılan Parlens bunu görür. Odalardaki Claude ayrıca kullanıcının MCP sunucularını hiç yüklemez.
2. İşaret kaybolduysa (Codex'te öyle) açılan Parlens, üst süreçlerinden birinin Parlens'in başlattığı bir ajan olup olmadığına bakar (`live/` klasöründeki süreç numaraları) ve ajan çağırmayı reddeder. Ortam değişkeni kaybolsa da çalışır.

Bu, bugün de mümkün olan bir döngüyü kapatır: kullanıcı Parlens'i agy'ye de eklediyse Claude → agy → Parlens → agy.

**Aynı klasöre iki ajanın yazması.** MCP'den gelen ikinci yazma işi beklemez, hemen reddedilir ve mesajda hangi işin yazdığı söylenir. Salt okunur işler hiç engellenmez. Odaların bugünkü sıralama kuralı değişmez.

**Ücret.** Ortamda `CODEX_API_KEY` ya da `ANTHROPIC_API_KEY` varsa ajan abonelik yerine API hesabından harcayabilir. `parlens doctor` bunu söyler.

## Adımlar

| # | Adım | Boy | Sürüm |
| --- | --- | --- | --- |
| 1 | Döngü koruması (agy için bugün de gerekli). _Bitti (24 Aralık)_ | Küçük | 2.2.0 |
| 2 | `backends.py` ve kayıtlara `agent` alanı; davranış değişmez. _Bitti (24 Aralık)_ | Orta | 2.2.0 |
| 3 | **Claude'u hedef yap:** `ask_agent`, yazma kilidi, viewer'da ad ve logo, `doctor`; agy'nin çağıran olması (`parlens init` çıktısına `agy mcp add`, çağıran adı ve logosu). _Bitti (24 Aralık)_ | Orta | 2.2.0 |
| 4 | Codex denemesi: gerçek çıktı, salt okunur (yeni ve sürdürülen), MCP kapatma, Windows sandbox'ı. _Bitti (24 Aralık)_ | Küçük | - |
| 5 | **Codex'i hedef yap.** _Bitti (24 Aralık)_ | Orta | 2.3.0 |
| 6 | Codex'i odalara üçüncü üye olarak ekle (`@codex`). _Bitti (24 Aralık)_ | Büyük | 2.4.0 |

**Neden önce Claude?** Çalıştırma kodu hazır. 2.2.0 çıkınca Codex kullanan biri Claude'u çağırabilir; istenen iki yönden biri biter.

**Neon'dan ayrıldığımız yer:** Neon odaların Claude kodunu da 2. adımda ortak yola taşımayı önerdi. Çalışan bir şeyi bozma riski yüzünden 6. adıma bırakıldı; ayrıştırıcı ve komut kurma kodu 2. adımda ortaklaşır.

## Kararlar

| # | Karar | Öneri |
| --- | --- | --- |
| 1 | Codex nerede denenecek? | Karar verildi: bu bilgisayarda (Enes kurdu) |
| 2 | Kurulu ajanlar kendiliğinden açık mı olsun? | Evet; varsayılan salt okunur, ayardan kapatılabilir |
| 3 | Aynı klasöre ikinci yazma işi | Reddet, bekletme |

## Adım 6: Codex odalarda

`room.py` ve viewer iki ajan varsayıyordu. Yapılan (2.4.0'da yayınlandı):

- `room.py` artık odanın üye listesine göre çalışıyor (6-0, 6a, 6b). Bir ajanın odalara girmesi için `ROOM_AGENTS` tablosuna bir satır yeter: programı, mesajlardaki adı, `@` kısaltması ve sohbet alanları.
- Eski odalarda üye listesi yok; agy + Claude sayılıyorlar. Ayarı olmayan üye varsayılanı alıyor, diğerlerininki değişmiyor.
- Oda ekranı da üye listesinden çiziliyor (6d). Yeni ajan için viewer'da `AGENTS` tablosuna bir satır, bir renk ve bir logo gerekir.
- MCP istemcisi olarak bağlanan Codex odaya "konuk" olarak yazar (`CODEX (MCP client)`); odanın kendi Codex'i ayrı bir üyedir (`CODEX`).
- Codex'in model listesi `codex debug models` komutundan gelir (kota harcamaz); komut değişirse liste boş kalır, Codex kendi varsayılanıyla çalışır.

Alt adımlar (her biri ayrı dal):

| # | İş | Davranış değişir mi? |
| --- | --- | --- |
| 6-0 | Odadaki sıra ve Durdur hatalarını düzelt; sıra mantığını ikiden fazla ajana uygun yaz (`SharedMessage`, `first_blocked_seq`). _Bitti (24 Aralık)_ | Evet |
| 6a | Odadaki Claude çalıştırmasını ortak yola (`Backend`) taşı: tek `_run_turn`, agy'nin ve Claude'un turu aynı kod. _Bitti (24 Aralık)_ | Çok az |
| 6b | Kalan "iki ajan" varsayımlarını "odanın üyeleri"ne çevir (sunucu tarafı). _Bitti (24 Aralık)_ | Hayır |
| 6c | Codex'i ekle: `@codex`, ayarlar, oda kurarken üye seçimi, sonradan ekleme ve çıkarma (sunucu tarafı, HTTP API). _Bitti (24 Aralık)_ | Evet |
| 6d | Viewer: üye seçimi, üyelerin gösterimi ("Claude: CLI" yazısının yerine), ayar çubuğu, düğme, renk, canlı satır. _Bitti (24 Aralık)_ | Evet |

Kararlar (24 Aralık; sıra konusunda Neon high görüş verdi, sohbet `ed42e8c3`):

1. **Üyeler oda kurulurken seçilir:** agy, Claude ve Codex'ten en az ikisi; yalnızca kurulu olanlar (`disabled_agents` odaları etkilemez, bugünkü gibi). `@all` odanın üyelerine gider. Odada olmayan birine yazılırsa oda bunu söyler.
2. **Üyeler sonradan değişebilir.** Ajan yalnızca boştayken ve sırada mesajı yokken çıkarılır; en az iki üye kalır; sohbeti ve ayarları saklanır; değişiklik odaya not düşer. Eski odalar agy + Claude olarak kalır, Codex aynı yolla eklenir.
3. **`@all` sırası hiç değişmez:** önce `room_all_first`, sonra agy, Claude, Codex. Yazabilenler tek tek çalışır ve her biri önündekilerin hepsini bekler; salt okunur olan hemen başlar. Biri hata verirse sıradaki devam eder ve bunu bilir; Durdur bütün zinciri bitirir. (Sıra, ajan meşgul diye değişirse ajanlar birbirini sonsuza kadar bekleyebiliyor; denendi.)

Aynı anda en çok 16 tur çalışır (eskiden 4; üç ajanlı iki oda onu doldururdu). Servis yeniden başlarsa bekleyen turlar kaybolur (eskiden de öyleydi).

## Kapsam dışı

- Ajanların birbirini zincirleme çağırması (tek kattan derin).
- Ayrı git worktree'de çalıştırma.
- Ajanın işi hangi ajana vereceğine Parlens'in karar vermesi; çağıran seçer.
