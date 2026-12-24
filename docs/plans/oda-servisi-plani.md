# Parlens: Oda modunu Claude Desktop'tan bağımsız yapma planı

_Hazırlanma: 2026-12-17. Durum: **Bitti (19 Aralık 2026); odalar ve viewer kendi servisinde çalışıyor.**_
_Aşağısı planın o günkü hâlidir, geçmiş olarak duruyor. Güncel bilgi README'de._

## 1. Bugünkü durum (2026-12-17 itibarıyla)

**Repo:** `C:\Users\enesc\Desktop\agy-bridge`, `main` = `origin/main` = `946d613`.
GitHub: `abdullah-enes-ceylan/parlens` (PRIVATE).

Son commitler:
- `946d613` Süreçler arası ortak canlı durum + Windows'ta viewer portunu tek sürece ver (`live.py`)
- `d527d0d` `effort` parametresi + `agy_compact` (`/compact`)
- `9234d8a` agy inaktivite watchdog'u (20 dk sessizlik) + viewer'da canlı adım

**Canlı kurulum:** `C:\Users\enesc\mcp\parlens`
- `.venv` (repo'dan non-editable `pip install`), `config.json`, `logs\` (eski köprünün geçmişi kopyalandı).
- Güncellemek için: `C:\Users\enesc\mcp\parlens\.venv\Scripts\python.exe -m pip install --force-reinstall --no-deps C:\Users\enesc\Desktop\agy-bridge`, ardından Claude Desktop'tan **Quit** → yeniden aç.
- Claude Desktop'ın **gerçek** ayar dosyası: `C:\Users\enesc\AppData\Local\Claude-Data\claude_pzs8sxrjxfjjc\claude_desktop_config.json`. `agy` kaydı → `...\mcp\parlens\.venv\Scripts\python.exe -m parlens serve`, env `PARLENS_CONFIG`. Yanında `.yedek-eski-kopru` yedeği var (geri dönüş).
- Paket klasöründeki `...\Packages\Claude_pzs8sxrjxfjjc\LocalCache\Roaming\Claude\claude_desktop_config.json` artık kullanılmıyor.
- Eski köprü `C:\Users\enesc\mcp\agy-bridge` yedek olarak duruyor; dokunulmadı.
- Yeniden başlatmadan sonra doğrulandı: 8765'i tek süreç dinliyor, `logs\live\*.json` yazılıyor, `claude_mode=cli`.

**Claude CLI:** Claude Code 2.1.350, `C:\Users\enesc\.local\bin\claude.exe`.
- Kullanıcı PATH'inde **yok** (köprü kendi aday listesinden buluyor).
- Oturum açık (claude.ai, Pro, 2027-01-13'e kadar).

**Açık kalan küçük doğrulamalar:**
- Enes ortak sohbeti kendisi deneyecekti; sonucu henüz konuşulmadı.
- Çoklu köprü düzeltmesinin (946d613) Claude Desktop içinde canlı adım gösterimi gerçek kullanımda izlenmedi.
  Ayrı iki süreçle (port 8777) test edildi ve çalıştı.

## 2. Sorun

Oda modu (Ortak Sohbet) MCP köprüsünün içinde yaşıyor. Claude Desktop kapanınca köprü, viewer ve odalar da kapanıyor.
Odanın gerçekte ihtiyacı olanlar: arayüz (viewer), agy çalıştırıcı, `claude -p`. Hiçbiri Claude Desktop'a bağlı değil.

## 3. Neon incelemesi (gemini-4-neon-high)

agy sohbet kimliği: `2422957f-0594-4e77-99c7-b4e969e68f09` (devam etmek için `conversation_id` olarak verilebilir).
Bir önceki çoklu-süreç incelemesi: `0a12deb8-cf70-48fb-bf55-05698d5bdc8a`.

Önem sırasına göre bulguları:

1. **Kendini çağırma döngüsü.** `room_claude_strict_mcp=False` iken `claude -p` kullanıcının MCP sunucularını (Parlens dahil) yeniden başlatır.
   Sonuç: gecikme, ve odadaki Claude `ask_agy`/`room_post` çağırırsa döngü riski. Öneri: odalarda strict varsayılan açık.
2. **Port sahipliği.** Köprüler 8765'i almaya devam ederse servis "port dolu" deyip kapanır. Tek sahip servis olmalı.
3. **Windows komut satırı sınırı.** `room.py` istemi argüman olarak geçiyor (`[claude, "-p", prompt, ...]`).
   İlk tur 14×2500 ≈ 35.000+ karakter olabilir. `CreateProcess` sınırı ~32 KB; `.cmd` üzerinden 8191 karakter ve `%`, `&`, `|`, `^` yorumlanır.
   Çözüm: istemi **stdin** ile ver.
4. **`CLAUDECODE` ortam değişkeni.** Servis Claude Code içinden başlarsa `claude -p` "başka oturumun içinde açılamaz" der. Alt süreç ortamından temizle.
5. **Farklı config/log_dir okuma.** `find_config_file` önce `cwd`'ye bakıyor. Servis ve köprüler tek sabit yol kullanmalı (`PARLENS_CONFIG`).
   `/api/health` `log_dir` döndürsün ki köprü doğrulayabilsin.
6. **Çoklu süreç yazma.** Odalar servise taşınınca `rooms/` yarışı biter, ama `chat.jsonl`/`chat.md`'ye köprüler ve servis birlikte yazar.
   `room.py` `_save_index` doğrudan `write_text` kullanıyor; `live.py`'deki `.tmp` + `_replace_with_retry` kalıbı uygulanmalı.
7. **Mevcut oda hataları:**
   - Aynı odada ajan zaten çalışırken yeni mesaj ikinci bir paralel tur başlatabiliyor (`_busy[room_id][agent]` tek bool).
   - Odanın `mode` alanı `claude -p`'ye **iletilmiyor**: plan odasında Claude dosya düzenleyebilir.
     `--permission-mode` eşlemesi gerekli (`plan`→`plan`, `accept-edits`→`acceptEdits`, ...).
8. **Yetim süreçler.** Windows'ta `atexit`/SIGTERM her zaman çalışmaz.
   Öneri: Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) + token korumalı `/api/shutdown`.

Sorularımıza cevapları:
- **Servis kapalıyken oda araçları:** Köprü kendi içinde oda çalıştırmasın; net hata dönsün ("Parlens servisi çalışmıyor..."). Tek sahiplik korunur.
- **Başlatma:** Görev Zamanlayıcı, kullanıcı oturum açınca, `pythonw.exe`.
  Tuzak: varsayılan "pildeyken başlatma/durdur" ve "3 günden uzun sürerse durdur" kapatılmalı
  (`DisallowStartIfOnBatteries=false`, `StopIfGoingOnBatteries=false`, `ExecutionTimeLimit=PT0S`).
  Alternatif: Başlangıç klasörü (basit, ama çökünce yeniden başlamaz). Windows servisi önerilmez (Session 0'da claude/agy kimlik bilgileri çalışmaz).
- **Köprü → servis yerel HTTP:** Doğru seçim; mevcut Host/Origin/Content-Type korumalarıyla uyumlu. Eklenecekler:
  - `ProxyHandler({})` ile sistem proxy'sini atla; `127.0.0.1` kullan.
  - 3–5 sn timeout.
  - Yeni uçlar: `POST /api/rooms/<id>/agent-messages` (sender, model, trigger_agy) ve `GET .../messages?since_seq=N`.
  - İsteğe bağlı: `~/.parlens/service.token` ile yazma uçlarına `X-Parlens-Token`.
- **Claude turunda stream-json + watchdog:**
  - `--output-format stream-json --verbose` (verbose zorunlu; `--include-partial-messages` gereksiz).
  - Olaylar `type` alanıyla gelir: `system`/init (`session_id` en başta), `assistant` (`message.content[]`: thinking/tool_use/text), `user` (tool_result), `result`.
  - `result` içinde `is_error: true` veya `subtype != "success"` (ör. `error_max_turns`) kontrol edilmeli.
  - stdin'e yazmadan önce stdout/stderr okuyucuları başlatılmalı (deadlock), sonra `stdin.close()`.
  - Watchdog/iptalde yarım `text` korunmalı.
  - `room.py`'deki "60 sn'den kısa her hatada `claude_session_id` sıfırla" kuralı sadece oturum/resume hatalarına daraltılmalı.
  - `_exec_stream` ortak yardımcıya çıkarılmalı; `room.py`'deki iptal liste-pop hilesi yerine `threading.Event`.
  - Oda mesaj cevabına `room.live = {agy, claude}` eklenip canlı adım gösterilmeli.

Claude'un (bu sohbetteki) değerlendirmesi:
- En değerli bulgular: kendini çağırma döngüsü, modun Claude'a iletilmemesi (güvenlik), komut satırı sınırı.
- Eşzamanlı tur hatası servisten bağımsız, şimdiden düzeltilmeli.
- Token koruması isteğe bağlı: yerelde kötü niyetli bir süreç zaten agy'yi doğrudan çalıştırabilir, ama ucuz bir katman.
- Köprüler portu hiç almazsa servis kapalıyken viewer da olmaz; Claude Desktop'tan verilen agy görevlerinin canlı görünümü de kaybolur.

## 4. Plan

### Faz 1: Mevcut oda hataları (karar gerektirmez)
1. Oda+ajan başına tek aktif tur; yeni mesaj gelirse kuyruğa al. **(YAPILACAK)**
2. ✅ Oda modunu `claude -p`'ye `--permission-mode` ile ilet (`CLAUDE_PERMISSION_MODES` in room.py: plan→plan, accept-edits→acceptEdits, auto→auto).
3. ✅ Claude istemini stdin ile ver (`communicate(input=prompt)`).
4. ✅ `claude` alt sürecinin ortamından `CLAUDECODE`'u temizle (`claude_turn_env()`).
5. Odalarda `room_claude_strict_mcp` varsayılan `true` (gerekirse `PARLENS_IN_ROOM_TURN=1` ile alt köprünün viewer/oda açmasını engelle). **(YAPILACAK)**
6. ✅ Oda `index.json`'u atomik yaz (`.tmp` + `live._replace_with_retry`).
7. Oturum sıfırlamayı yalnızca oturum/resume hatalarına daralt. **(YAPILACAK)**

2/3/4/6 yapıldı (2026-12-17), commit `357890c` ile GitHub'a gönderildi ve canlı kuruluma yüklendi (etkin olması için Claude Desktop yeniden başlatılmalı) (`src/parlens/room.py`, `tests/test_parlens.py`).
- Testler: 54/54 geçiyor (3 yeni: `TestRoomClaudeTurn`).
- Gerçek doğrulama (Haiku, `CLAUDECODE=1` olan bir kabuktan):
  - Plan odasında Claude "Plan mode is on" dedi, istenen dosyayı oluşturmadı.
  - 33.125 karakterlik istem (Windows 32.767 sınırının üstü) stdin ile geçti, Claude 13 mesajın hepsini doğru saydı.
- Not: oda bağlamı mesaj başına 2500 karakterde kesiyor (`...[truncated]`); 14 mesaj × 2500 ≈ 35K tavan.

Testler + gerçek doğrulama.

### Faz 2: Claude turunda akış + watchdog (karar gerektirmez)
- `claude -p --output-format stream-json --verbose`, 20 dk sessizlik watchdog'u, yarım cevabı koru, iptal için `threading.Event`.
- Ortak `_exec_stream`.
- Oda ekranında agy ve Claude için canlı adım.
- Önce gerçek CLI çıktısını doğrula: birkaç kısa çağrı, en ucuz Claude modeli.

### Faz 3: Parlens servisi (kararlara bağlı)
- `parlens service` (standalone viewer genişletilir): viewer + odalar tek süreçte.
- Sabit `PARLENS_CONFIG`, `logs/service.log` (rotating), `/api/health` → `service`, `version`, `log_dir`, `pid`.
- Köprülerin oda araçları servise HTTP ile iletsin; proxy bypass, timeout, yeni API uçları.
- **KARAR 2:** Servis kapalıyken köprüler yedek viewer açsın mı?
- **KARAR 3:** Servis kapalıyken oda araçları reddetsin mi? (Neon + Claude: evet, reddetsin.)
- **KARAR 4:** Token koruması eklensin mi?

### Faz 4: Başlatma (karara bağlı)
- **KARAR 1:** Görev Zamanlayıcı ile otomatik (Neon'un önerisi) mi, kısayolla elle mi?
- Otomatikse `parlens service install/uninstall/status`: XML görev, pil ve 3 gün sınırları kapalı, `pythonw.exe`.
- Job Object ile çocuk süreç temizliği.

### Faz 5: Sonraya
- `chat.jsonl`/`chat.md` çok süreçli yazma: dosya kilidi ya da olayları servise HTTP ile gönderme.
- Oda iptalinin süreçler arası çalışması (servis tek sahip olunca büyük ölçüde çözülür).

## 5. Kalan diğer işler (bu plandan bağımsız)
- `agy usage` ile kotayı önceden görme.
- Log arşivleme (`chat.jsonl` sınırsız büyüyor).
- Ajan adaptör katmanı (kurulumda ajan seçimi; açık kaynak için).
- `--settings` koruması.
- `NpmManager` kilidi.
- `-` ile başlayan istemler (`--print=`).
- Lint/CI.
- PyPI'ye gerçek sürüm (şu an placeholder 0.0.1; PEP 541 riski).
- İsteğe bağlı: `C:\Users\enesc\.local\bin`'i kullanıcı PATH'ine ekleme (sorulacak).

## 6. Çalışma kuralları (Enes'in tercihleri)
- Türkçe yanıt.
- Değişiklik yalnızca açık onayla. "Konuşuyoruz" denince sadece cevap ver. Sistem dosyalarını kendi kendine arama, önce sor.
- Commit/push yalnızca istenince; önce dal, onayla `main`'e birleştir ve gönder.
- Testlerde **Carbon değil Hydrogen** (`gemini-4-hydrogen-low`). Görüş almak için Neon (`gemini-4-neon-high`), yeni konu için yeni sohbet.
- Neon plan modunda shell çalıştırmaya çalışıp boş cevap verebilir. İstemde "shell çalıştırma, plan dosyası oluşturma, cevabı metin olarak yaz" de.
- GitHub repo PRIVATE kalır; token'lara dokunma; PyPI yüklemelerini Enes yapar.

## 7. Son notlar (2026-12-17 gece)

- Faz 1 maddeleri 2/3/4/6 `357890c` ile gönderildi ve canlı kuruluma yüklendi (Claude Desktop yeniden başlatılınca etkin).
- **Oda modunda `@all` nasıl çalışıyor:**
  - `@all`/`@herkes`/`@both`/`@ikisi` yazılınca agy ve Claude **aynı anda, bağımsız** çalışır. İkisi de sadece kullanıcının mesajına kadarki sohbeti görür; o turda birbirinin cevabını görmez.
  - Bir sonraki turda her biri, kendi son cevabından sonra gelen mesajları (öbürünün cevabı dahil) alır. Yani bir tur gecikmeli görürler.
  - Ajanlar birbirini tetiklemez; her tur kullanıcının mesajıyla başlar.
  - Etiket ya da arayüzde hedef yoksa kimse cevap vermez.
- **Yeni fikir (karar verilmedi): "sıralı mod".** Önce bir ajan cevap verir, ikincisi onun cevabını görerek yazar; tur süresi uzar. Faz 2 veya Faz 3 sırasında konuşulacak.
- **Devam:** Claude'un kotası bittiği için Enes işe Neon ile devam ediyor.
  - Neon plan modunda sadece okuyabilir; kod değiştirmesi için `accept-edits` modu gerekir.
  - Önerilen sıra: Faz 1'in kalan maddeleri (1, 5, 7) → testler (`.venv\Scripts\python.exe -m unittest discover -s tests`) → commit için önce dal, sonra `main`.
