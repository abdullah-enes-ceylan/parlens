# Parlens: ne nasıl çalışıyor

Her özelliğin arkasında ne olduğunu anlatan dosya. Neden böyle yapıldığı burada değil, [neden-boyle.md](neden-boyle.md) dosyasında.

Son güncelleme: 4.3.0 (2 Ocak 2027)

**İçindekiler**

1. [Büyük resim](#1-büyük-resim)
2. [Bir görev baştan sona nasıl çalışır](#2-bir-görev-baştan-sona-nasıl-çalışır)
3. [Modlar: ajan ne yapabilir](#3-modlar-ajan-ne-yapabilir)
4. [MCP araçları](#4-mcp-araçları)
5. [Compact](#5-compact)
6. [Değişiklik inceleme](#6-değişiklik-inceleme)
7. [Hazır komutlar (/parlens:...)](#7-hazır-komutlar-parlens)
8. [Odalar](#8-odalar)
9. [Terminal komutları](#9-terminal-komutları)
10. [Servis ve izleme sayfası](#10-servis-ve-izleme-sayfası)
11. [İzinler ve güven](#11-izinler-ve-güven)
12. [Salt okunur ajan git'e nasıl bakıyor](#12-salt-okunur-ajan-gite-nasıl-bakıyor)
13. [Kota](#13-kota)
14. [Güncelleme](#14-güncelleme)
15. [Hangi dosya nerede](#15-hangi-dosya-nerede)
16. [Bir şey çalışmıyorsa](#16-bir-şey-çalışmıyorsa)

---

## 1. Büyük resim

```
Claude / Codex / Grok Build ...      Tarayıcı
        |                                |
        | MCP                            | http://127.0.0.1:8765
        v                                v
  Parlens köprüsü                  Parlens servisi
  (parlens serve)                  (parlens service start)
        |                                |
        |  araçlar                       |  odalar + izleme sayfası
        |                                |
        +---------> ajanlar <------------+
             agy, claude, codex, opencode

  İkisi de aynı kayıt klasörünü kullanır (log_dir).
```

İki ayrı parça var:

- **Köprü:** Uygulaman (örneğin Claude) açılınca kendisi başlatır. Araçları uygulamaya sunar, ajanları çalıştırır.
- **Servis:** Sen başlatırsın. Odalar ve izleme sayfası buradadır. Uygulaman kapansa da çalışır.

Araçlar servis kapalıyken de çalışır. Odalar servis olmadan çalışmaz.

Aralarındaki bağ ortak **kayıt klasörü**: köprünün yaptığı iş oraya yazılır, servis oradan okuyup sayfada gösterir.

## 2. Bir görev baştan sona nasıl çalışır

Diyelim Claude'a "Codex'e sor, bu fonksiyon doğru mu?" dedin:

1. Claude, Parlens'in `ask_agent` aracını çağırır.
2. **Kontroller:** Klasöre izin var mı, mod geçerli mi, ajan kurulu mu, istek çok uzun mu (en fazla 180.000 bayt), projede program başlatan yabancı dosya var mı? Bizi başlatan bir ajansa istek reddedilir.
3. Dosya değiştirebilen bir görevse klasör ayrılır. Orada başka bir yazan varsa istek reddedilir. Klasörün o anki hâli de not edilir.
4. Ajanın programı arka planda, penceresiz başlar. İstek ona verilir.
5. Ajan çalıştıkça satır satır haber verir. Sayfada gördüğün "şu an şunu yapıyor" yazısı buradan gelir.
6. 20 dakika hiç ses çıkmazsa takıldı sayılır ve durdurulur. O ana kadar yazdığı kaybolmaz.
7. Bitince cevap, süre, token ve değişen dosyalar kaydedilir ve Claude'a döner. Claude kendi yardımcı ajanlarını başlattıysa onların token'ları da sayılır.

Cevabın başında `conversation_id` yazar. Aynı sohbete devam etmek için kullanılır.

**Kodda:** `runner.py` (`validate_request` → `ask_sync` → `_run_single_attempt`), programı çalıştıran kısım `proc_exec.py`.

## 3. Modlar: ajan ne yapabilir

| Mod | Ne yapabilir |
|---|---|
| `plan` | Sadece okur. Varsayılan budur. |
| `accept-edits` | Klasördeki dosyaları değiştirebilir. |
| `auto` | Claude, agy ve OpenCode senin yapabildiğin her şeyi yapabilir. Codex `accept-edits` ile aynı kalır. |

Her ajanda bu sınır başka yoldan konuyor:

| Ajan | Salt okunur nasıl sağlanıyor |
|---|---|
| Claude | Claude Code'un kendi izin sistemi, sadece okumadığı belli olan her şeyi reddeder |
| agy | `--mode plan` + bizim verdiğimiz yasaklar |
| Codex | Kendi korumalı alanı (sandbox). Klasör dışını okuyabilir ama yazamaz |
| OpenCode | Bizim verdiğimiz kurallar. Başlamadan önce geçerli olup olmadıkları sorulur |

**Kodda:** `backends.py` (Claude, Codex), `agy_backend.py`, `opencode_backend.py`.

## 4. MCP araçları

Bunları sen değil, konuştuğun ajan çağırır. Sen normal cümleyle istersin.

| Araç | Ne yapar | Örnek istek |
|---|---|---|
| `ask_agent` | Seçilen ajana iş verir, bekler | "Codex'e sor, bu test neden patlıyor?" |
| `ask_agent_start` | Aynısı, arka planda | "Claude'a ver, arka planda yapsın" |
| `ask_agents` | Aynı soruyu hepsine birden sorar (sadece okur) | "Diğerlerine de sor" |
| `ask_agy`, `ask_agy_start` | Antigravity'ye iş verir | "agy'ye yaptır" |
| `ask_agy_result` | Arka plandaki işin sonucunu alır, bir seferde en fazla 45 saniye bekler | Ajan kendisi kullanır |
| `ask_agy_list`, `ask_agy_cancel` | İşleri listeler, durdurur | "Çalışan işi durdur" |
| `analyze_files` | Büyük dosyaları başka ajana okutur | "Bu dev log dosyasını agy okusun" |
| `deep_search` | Projede ve git geçmişinde arar | "Bu ayar ne zaman eklenmiş, bul" |
| `adversarial_review` | Değişikliği, kodu ya da planı inceletir | "Codex değişikliklerimi incelesin" |
| `agy_compact` | Uzun agy sohbetini özete çevirir | "Bu agy sohbetini compact yap" |
| `agy_conversations` | Eski sohbetleri listeler, içlerinde arar, kayıttan okur | "agy ile dünkü sohbete devam et", "Codex geçen hafta giriş için ne demişti?" |
| `agy_models`, `agy_stats` | Modeller, kullanım sayıları | "Bu hafta kaç token gitti?" |
| `room_list`, `room_read`, `room_post` | Odalara dışarıdan bakar ve yazar | "Odaya şunu yaz" |
| `npm_run`, `npm_log`, `npm_stop`, `npm_status` | İzinli npm görevleri | "dev sunucusunu başlat" |

Adında `agy` geçse de `ask_agy_result`, `ask_agy_list` ve `ask_agy_cancel` bütün ajanların işleri için geçerli.

**Bitince bildirim:** Bir dakikadan uzun süren iş bitince ya da hata verince bilgisayarda küçük bir bildirim çıkar: "Codex has finished", altında oda ya da klasör adı. Ajanın yazdığı hiçbir şey görünmez. Senin durdurduğun iş bildirilmez, `ask_agents` tek bildirim verir. Süre ayarda `notify_after_s`, `0` kapatır. **Kodda:** `notify.py` (ne zaman, ne yazar), `notice.py` (Windows, Mac ve Linux'ta nasıl gösterilir).

**Geçmişte arama nasıl çalışır?**

1. Ajan kelimeleri verir. Hepsi aynı sorunun ve cevabının içinde geçmeli. Büyük küçük harf, `İ`/`i` ve `\`/`/` fark etmez.
2. Parlens kayıtta yeniden eskiye arar, her sohbetten kısa bir parça gösterir.
3. Ajan isterse o sohbeti kayıttan okur: önce son turlar gelir, öncesini `from_turn` ile ister.

Hiçbir ajan çalışmaz, yani onların kotası harcanmaz. Bir sohbetin geçtiği **bütün** klasörler izinli değilse o sohbet hiç görünmez. Oda sohbetleri de görünmez. Klasör verilmezse izinli bütün projelerde arar. **Kodda:** `past.py`.

**İş bitti ama sonucu soran olmadıysa:** Bir sonraki Parlens cevabının altına tek satırlık bir not düşer: hangi ajan, hangi iş numarası. Her iş için bir kez söylenir, cevabın kendisi yazılmaz. Boşta bekleyen uygulamayı uyandırmaz. **Kodda:** `open_tasks.py`.

`ask_agents` soran ajanı kendiliğinden listeden çıkarır. OpenCode'a sadece ayarda bir model seçiliyse sorar. Biri hata verirse diğerlerinin cevabı yine gelir.

**Kodda:** `tools_agents.py` (iş verme, arka plan işleri, compact), `tools_review.py` (inceleme, analiz, arama), `tools_rooms.py` (odalar), `server.py` (geçmiş, npm ve hepsini birleştiren kısım).

## 5. Compact

**Ne işe yarar?** agy bir sohbete her devam ettiğinde bütün geçmişi yeniden okur. Sohbet uzadıkça her mesaj daha pahalı olur. Compact, geçmişin yerine kısa bir özet koyar.

**Adım adım:**

1. Ajan `agy_compact` aracını sohbetin numarası (`conversation_id`) ve klasörüyle çağırır.
2. Parlens o sohbette agy'nin **kendi** `/compact` komutunu arka plan görevi olarak çalıştırır. Normalde `/` ile başlayan istekler komut sayılmaz, burada bilerek izin verilir.
3. agy geçmişi özetler.
4. Parlens agy'nin çıktısında "checkpoint" adımını arar. Varsa "sohbet özetlendi" der, yoksa özetlenmemiş olabileceği konusunda uyarır.
5. 40 saniyede bitmezse bir iş numarası döner, sonuç `ask_agy_result` ile alınır.

Sohbetin numarası değişmez, aynı yerden devam edersin.

**Bilinmesi gerekenler:**

- Bir model çağrısı harcar. Kısa sohbette değmez.
- Özete girmeyen ayrıntıyı agy artık hatırlamaz. Parlens'teki kayıtlar silinmez.
- Konu değişiyorsa compact yerine yeni sohbet aç.
- **Sadece agy için var.** Claude, Codex ve OpenCode için yok, odalarda düğmesi yok, kendiliğinden de çalışmaz.

**Kodda:** `tools_agents.py` (`agy_compact`), `runner.py` (`start_compact`), kontrol kısmı `agy_backend.py` (`outcome`).

## 6. Değişiklik inceleme

"Codex değişikliklerimi incelesin" dediğinde:

1. Parlens değişiklikleri git'ten kendisi toplar. Soran ajanın diff yapıştırması gerekmez.
2. `changes` neyin inceleneceğini söyler:

   | Değer | Ne incelenir |
   |---|---|
   | `auto` | Daldaysan ana daldan ayrıldığından beri her şey, ana daldaysan commit edilmemiş olanlar |
   | `uncommitted` | Sadece commit edilmemiş olanlar, yeni dosyalar da dahil |
   | `main` gibi bir isim | O noktadan beri her şey |

3. Şifre içerebilecek dosyalar (`.env`, `*.pem`, `*.key` ...) ve ikili dosyalar çıkarılır.
4. En fazla 120 KB gönderilir. Önce kod, sonra testler ve belgeler, en son kilit dosyaları.
5. İnceleyen ajan salt okunur çalışır, önem sırasına göre yazar.
6. Cevabın başında neyin gönderildiği ve neyin dışarıda kaldığı yazar.

**Kodda:** `diff.py` (`collect`), istek metni `tools_review.py` (`_review_prompt`).

## 7. Hazır komutlar (/parlens:...)

Claude Code'da `/` yazıp seçersin. Sadece sen başlatabilirsin, Claude kendiliğinden kullanamaz.

| Komut | Ne olur | Arkadaki araç |
|---|---|---|
| `/parlens:review-plan` | Kod yazılmadan önce başka bir ajan planı kontrol eder | `adversarial_review` |
| `/parlens:review-changes` | Başka bir ajan git değişikliklerini inceler | `adversarial_review` (`changes=auto`) |
| `/parlens:ask-others` | Konuştuğunuz soru diğer ajanların hepsine gider, cevaplar karşılaştırılır | `ask_agents` |
| `/parlens:debate` | Ajanlar soruyu cevaplar, sonra birbirlerinin cevabında hata arar. Sonunda kim haklıydı, ne açık kaldı anlatılır | `ask_agents`, iki kez |

İlk ikisinin yanına ajan ve not yazabilirsin: `/parlens:review-plan codex girişe dikkat et`. `ask-others` ve `debate` her zaman hepsine sorar, yanına sadece soru ya da not yazılır.

**Tartışma nasıl ilerler?** İkinci turda cevaplar adsız gider: A, B, C. Ajan hangisinin kimin olduğunu bilmez, kendi cevabını da tanımaz. İlk turda herkes anlaşırsa ikinci tur yapılmaz. Tek ajan cevap verebildiyse Claude kendi görüşünü karşısına koyar. Normal sorunun yaklaşık iki katı kota harcar.

**Arkada ne oluyor?** Komut aslında hazır bir **metin**. Sen o uzun isteği elle yazmışsın gibi Claude'a gider: hangi aracı çağıracak, ne verecek, sonra ne yapacak. İnceleme komutlarında Claude her bulguyu kendisi kontrol eder ve sen demeden bir şey değiştirmez.

Metinler iki yerde bulunur:

- **Dosya olarak:** `~/.claude/commands/parlens/` klasöründe. `parlens connect claude` koyar, Parlens Claude Desktop'a bağlıysa `parlens connect claude-desktop`.
- **MCP üzerinden:** Bunu gösteren diğer uygulamalar için.

Dosyaları elle değiştirme, `parlens connect` yeniden yazar. Kendi hâlini istiyorsan başka isimle bir üst klasöre kopyala.

**Kodda:** `commands.py` (metinler ve dosyalar), `prompts.py` (MCP).

## 8. Odalar

Bir oda = sen + en az iki ajan + bir klasör.

**Mesaj kime gider?** `@codex` ya da `@all` yazarsan ona. Yazmazsan seçili düğme karar verir. Not olarak gönderilen mesaj kimseye gitmez: kaydedilir, ajanlar sonraki turlarında okur.

**Mesaj gönderince:**

1. Mesaj odanın dosyasına yazılır ve ilgili ajanlar aynı anda sıraya alınır.
2. Boştaki ajan hemen başlar. Meşgul olan bitince bekleyen mesajların hepsini birlikte alır.
3. Ajan odanın klasöründe, kendi modeli, düşünme seviyesi ve moduyla çalışır.
4. Cevabı odaya yazılır.

**Ajan ne kadar geçmiş görür?**

| Durum | Ne gönderilir |
|---|---|
| İlk turu | Son 14 mesaj. Senin son mesajından öncekiler en fazla 2.500 karaktere kısaltılır |
| Sonraki turlar | Sadece son cevabından beri başkalarının yazdıkları. Gerisini kendi oturumundan hatırlar |
| Oturumu kaybolmuşsa | Yeni oturum açılır, ilk turdaki gibi 14 mesajla başlar |

Hepsi birlikte en fazla 150.000 bayt. Fazlaysa en eskiler kısalır. Ajana ayrıca diğerlerinin o an ne yaptığı da söylenir.

**`@all`:**

- Sadece okuyanlar aynı anda çalışır.
- Dosya değiştirebilenler sırayla çalışır. Önce `room_all_first` ayarındaki (varsayılan agy), sonra agy, Claude, Codex, OpenCode sırasıyla diğerleri. Sonrakiler "baştan yapma, kontrol et, eksiği tamamla" notunu alır.

**Ajan sana soru sorarsa:** Kararsız kalan ajan cevabını bir soru ve 2-5 seçenekle bitirir, sen düğmeye basarsın ya da elle yazarsın. Ajan kaldığı yerden devam eder.

- Düğme üstünde ne yazıyorsa aynen onu gönderir, sadece soran ajana. İçinde `@all` yazsa bile başkasına gitmez, ayar ya da izin değiştirmez.
- Bekleyen soru oda listesinde "sana soruyor" diye, sekmede sayıyla görünür, bilgisayarda bildirim çıkar.
- Cevaplayınca, o ajana başka bir şey yazınca ya da ajan odadan çıkınca soru kapanır.
- `@all` ile yazdığında sırayla çalışan ajanlardan biri soru sorarsa sıradaki beklemez. Ona "bu soru daha cevaplanmadı, sen karar verme, sadece ona bağlı olmayan işi yap" denir.
- Ajanlar bu kuralı odadaki ilk turlarında öğrenir. Bu özellikten önce başlamış bir odada ajan soru düğmesi çıkarmayabilir.
- Oda dışında (`ask_agent` gibi) düğme yoktur: soran uygulama ajanın sorusunu zaten okur ve sana kendisi sorar.

**Kararlar:** Odada "bundan sonra hep SQLite" gibi bir şey dersen, ajan bunu cevabının sonuna karar olarak yazar. Parlens de projenin klasöründeki `DECISIONS.md` dosyasına ekler.

- Dosyaya ajanlar değil, Parlens yazar, sırayla. Salt okunur bir ajan da bu yolla karar ekleyebilir, projede başka bir şeyi değiştiremez.
- Mesajın altında ne yazıldığı görünür, **Sil** o satırı dosyadan çıkarır. Dosyayı elle de değiştirebilirsin.
- Her ajan kararları bir kez alır: ilk turunda hepsini, sonra sadece eklenen ve silinenleri. Dosya projede durduğu için aynı klasördeki diğer odalar da görür.
- `@all` ile söylediğin bir kararı her ajan kendi cümlesiyle yazardı. O yüzden aynı mesajdan sadece ilk yazanın kararı alınır.
- Bir cevapta en fazla 5 karar, her biri en fazla 300 karakter. Ajanlara dosyanın son 50 maddesi gider.

**Durdur:** Bir ajanı ya da hepsini durdurabilirsin. O ana kadar yazdığı "yarım" işaretiyle kalır, bekleyen mesajları da silinir.

**Ayar değişikliği:** Ajana tıklayıp model, seviye ya da modu değiştirirsen sonraki turundan itibaren geçerli olur ve odaya küçük bir not düşer.

**Parlens bir tur sırasında zorla kapanırsa:** `open-turns.json` kimin cevabının eksik kaldığını tutar. Servis yeniden açılınca odaya bununla ilgili not yazar.

**Kodda:** `questions.py` (soru biçimi ve kuralı), `decisions.py` (kararlar), `room.py` (mesajlar ve sıra), `room_agents.py` (kime, hangi ayarla), `room_context.py` (ajanın okuduğu metin).

## 9. Terminal komutları

**Tek satırda kurulum nasıl çalışır?** README'deki satır `install.ps1` (Windows) ya da `install.sh` (Mac, Linux) betiğini çalıştırır:

1. Ne yapacağını yazar ve sorar. Parlens zaten varsa (`pip`, `pipx`, `uv`) ikincisini kurmaz, nasıl güncelleneceğini söyler.
2. `uv` yoksa onu kurar. `uv`, Python programlarını kuran bir araç.
3. `uv tool install parlens` çalışır. Python'u da `uv` indirir, bilgisayardakine dokunmaz.
4. `parlens init` klasörleri ve uygulamaları sorar. Port sorulmaz: 8765 doluysa sıradaki boş port seçilir. Port sonradan dolarsa servis açılırken kendisi taşınır ve yenisini `config.json`'a yazar, açık uygulamalar da oradan öğrenir. Yeniden başlatınca taşınmaz, çünkü o sırada portu tutan eski servistir.

Windows'ta betik önce dosyaya iner, sonra çalışır. Eskiden `irm ... | iex` ile doğrudan çalışıyordu, ama bazı bilgisayarlarda betik satır satır geliyor ve "Missing closing '}'" hatası veriyordu. `uv`'nin betiği de aynı nedenle dosyaya iner.

`PARLENS_YES=1` ile hiç sormaz ve 4. adımı atlar. `.github/workflows/install.yml` aynı satırı her hafta temiz Windows, Mac ve Linux bilgisayarlarda dener.

| Komut | Ne yapar |
|---|---|
| `parlens init` | İlk kurulum: ayar dosyasını oluşturur, uygulamalara eklemeyi önerir |
| `parlens connect` | Parlens'i uygulamalara ekler: `claude`, `claude-desktop`, `codex`, `grok-build` (eski adı Cursor, `cursor` da olur), `agy` |
| `parlens connect <uygulama> --remove` | Geri çıkarır |
| `parlens doctor` | Her şey yerinde mi diye bakar. Sorun olunca ilk çalıştırılacak komut |
| `parlens allow <klasör>` | Klasöre izin verir. Klasörsüz yazınca listeyi gösterir |
| `parlens allow --remove <klasör>` | İzni geri alır |
| `parlens trust <klasör>` | Projenin program başlatan dosyalarına güvendiğini söyler |
| `parlens service start --open` | Servisi arka planda başlatır, sayfayı açar |
| `parlens service status` | Servis çalışıyor mu |
| `parlens service restart` | Yeniden başlatır |
| `parlens service stop` | Durdurur |
| `parlens service run` | Arka planda değil, bu pencerede çalıştırır (`parlens viewer` ile aynı) |
| `parlens shortcut` | Başlat menüsüne ekler |
| `parlens autostart` | Bilgisayar açılınca servisi başlatır. `--remove` kapatır |
| `parlens update` | En yeni sürümü kurar. Windows'ta `pip` ile kurulduysa `py -m parlens update` |
| `parlens serve` | Köprüyü başlatır. Bunu uygulaman yapar, sen yazmazsın |

`parlens` bulunamazsa Windows'ta başına `py -m` koy: `py -m parlens doctor`.

`allow` ve `trust` hemen geçerli olur, yeniden başlatmak gerekmez.

**`connect` arkada ne yapıyor?** Claude Code, Codex ve agy için onların kendi ekleme komutunu kullanır. Claude Desktop ve Grok Build için ayar dosyalarını değiştirir. Parlens zaten ekliyse ikinci kez eklemez, diğer ayarlara dokunmaz. Sonrasında uygulamayı yeniden başlatman gerekir.

**Kodda:** `cli.py`, `connect.py`, `service.py`, `shortcut.py`, `autostart.py`, `updates.py`.

## 10. Servis ve izleme sayfası

**Sayfa nasıl canlı kalıyor?** Her istek ve cevap `chat.jsonl` dosyasına bir satır olarak eklenir. Servis yeni satırları görüp açık sayfaya yollar, sayfa baştan yüklenmez.

**Şu an çalışan işler** ayrı tutulur: her Parlens programı `live/` klasörüne kendi durumunu yazar. Servis hepsini birleştirir. Sayfadan başka bir programın işini de bu yolla durdurabilirsin.

**Servis kapalıysa** köprü aynı adreste sade bir sayfa açar: canlı akış var, oda yok. Servis başlayınca adresi ona bırakır.

**Kim ne yapabilir?** Sayfa sadece bu bilgisayardan açılır. Bir şey değiştiren istekler `service.token` dosyasındaki anahtarı ister, sayfa bunu kendisi ekler. Başka web sitelerinden gelen istekler reddedilir.

**Sayfa dosyaları** `web/` klasöründe. Servis açılırken bir kez okunur, o yüzden değişiklikten sonra `parlens service restart` gerekir.

**Kodda:** `service.py`, `viewer.py`, `viewer_http.py`, `chat_store.py`, `live.py`, `web/`.

## 11. İzinler ve güven

İki ayrı soru var:

| | Soru | Komut |
|---|---|---|
| **İzin** | Ajan bu klasörde çalışabilir mi? | `parlens allow` |
| **Güven** | Bu projenin kendi dosyaları program başlatabilir mi? | `parlens trust` |

**İzin olmayan bir klasör istenirse** sırayla:

1. Uygulaman soru penceresi gösterebiliyorsa orada sorulur. Sadece o oturum için geçerlidir.
2. Yoksa izleme sayfasının üstünde çıkar: bu oturum, her zaman ya da reddet.
3. O da yoksa ajan sana çalıştıracağın `parlens allow` komutunu verir.

"Hayır" dersen aynı klasör 10 dakika sorulmaz.

**Güvenilmeyen projede ne olur?**

- agy, projede kendi hooks ya da MCP dosyaları varsa başlamaz.
- Claude yazma modunda projenin `.claude` ayarları olmadan çalışır.
- OpenCode projenin ayarlarını hiçbir modda okumaz.
- `.git` ayarları program başlatıyorsa Claude ve Codex hiç, agy ve OpenCode `auto` modunda başlamaz.

**Kodda:** `folder_question.py` (soruyu soran kısım), `permissions.py`, `project_trust.py`, `git_programs.py`.

## 12. Salt okunur ajan git'e nasıl bakıyor

| Ajan | Nasıl |
|---|---|
| Claude | Kendisi çalıştırır, sadece okuyan komutlara izni var |
| Codex | Kendisi çalıştırır, korumalı alanda yazamaz |
| agy | Komut çalıştıramaz. `git log` istediğinde Parlens araya girer, komutu kendisi çalıştırır, çıktıyı verir |
| OpenCode | Komut çalıştıramaz. Parlens ona sadece git okuyan küçük bir araç verir |

agy ve OpenCode'da komut izinli listeyle karşılaştırılır (`log`, `show`, `diff`, `blame`, `grep` ...). Listede olmayan komut ya da seçenek reddedilir. OpenCode'da `.env` dosyalarının içeriği de gizlenir.

**Kodda:** `git_reads.py` (liste), `agy_git.py`, `opencode_git.py`.

### agy neden araçsız başlıyor

agy, tek mesaj için açıldığında önce kullanıcının bütün MCP araçlarını bekler. Cevap vermeyen bir araç varsa bu 5 dakikayı bulur, kapalı araçta bile. Kendi penceresinde beklemez, o yüzden sadece Parlens yavaş görünürdü.

- **Salt okunurken (Windows):** Araçlar zaten yasaktır. Parlens agy'yi `~/.gemini/parlens-home` klasörüyle açar: araç listesi boştur, konuşmalar ve beceriler gerçek klasöre bağlıdır, ayarlar ve yasaklar kopyalanır. agy'de araç yoksa bu klasör hiç oluşmaz.
- **Kullanılmadığı haller:** Kullanıcının agy için kurduğu bir kancası (hook) varsa, ayarlarında `~` geçen bir yol varsa ya da güvenilen projenin kendi programları varsa agy eskisi gibi açılır. Yoksa bir koruma kaybolabilirdi.
- **Yazma izinli modlarda, macOS ve Linux'ta:** Araçlar yüklenir. agy 30 saniyeden uzun beklerse sayfa ve cevap hangi aracı beklediğini ve nasıl silineceğini yazar.

**Kodda:** `agy_home.py`.

## 13. Kota

Sayfadaki "kalan kota" bilgisi kota harcamadan alınır:

| Ajan | Nereden |
|---|---|
| agy | `agy usage` komutundan, en sık 5 dakikada bir |
| Codex | `codex app-server` adlı parçasından, en sık 5 dakikada bir. Cevap vermezse kendi oturum dosyalarındaki son sayılardan |
| Claude | `claude -p /usage` komutundan, en sık 5 dakikada bir. Claude Code 2.1.350'den eskiyse Parlens üzerinden yapılan son çalıştırmadan, o yüzden eski olabilir |

Kota penceresini açınca, son soru 1 dakikadan eskiyse hepsine hemen sorulur. Ajanlar hesabın tamamını söyler, kendi uygulamalarında harcanan da içindedir. 5 saatlik ve haftalık sınır aynı cevapta gelir. 15 dakikadan eski bir sayının altında sayfa bunu yazar.

**agy'de kota biterse** ve `fallback_models` ayarlıysa sıradaki modele geçilir. Kotası biten model 5 dakika denenmez.

**Kodda:** `quota.py`, model değiştirme `runner.py` ve `agy_backend.py`.

## 14. Güncelleme

1. Sayfayı açınca ya da yenileyince PyPI'ya "en yeni sürüm ne?" diye sorulur, 10 dakikada en fazla bir kez. Sayfa açık kalırsa dört saatte bir yine sorulur. Sen ya da projen hakkında bir şey gönderilmez. Parlens bunun dışında internete bir şey yollamaz, kullanım verisi toplamaz. Ajana verdiğin iş ise her zamanki gibi o ajanın şirketine gider.
2. Yeni sürüm varsa **Yeni sürüm mevcut** düğmesi çıkar.
3. Basıp onaylarsan: ajanlar çalışmıyorsa yeni sürüm kurulur, kontrol edilir, servis yeniden başlar, sayfa kendini yeniler.
4. Kurulum bozulursa eski sürüm geri kurulur.

Uygulamalar (Claude, Codex, Antigravity vb.) yeniden başlatılana kadar eski sürümü kullanır. Sistem tepsisinde ya da menü çubuğunda simgesi olanı oradan kapatmak gerekir, Claude Desktop böyledir.

Güncellenirken sayfa hangi adımda olduğunu gösterir: kuruluyor, yeniden başlıyor, hazır. Yüzde yazmıyor, çünkü kurulum programı gerçek bir yüzde vermiyor.

**Kodda:** `updates.py`, sayfa kısmı `web/update.js`.

## 15. Hangi dosya nerede

Ayar dosyası: `~/.parlens/config.json` (ya da `PARLENS_CONFIG` ile gösterilen dosya).

Kayıt klasörü: `~/.parlens/logs/` (ya da `log_dir` ayarı). İçinde:

| Dosya | Ne |
|---|---|
| `chat.jsonl` | Bütün istekler ve cevaplar |
| `rooms/index.json` | Odaların listesi ve ayarları |
| `rooms/<oda>.jsonl` | O odanın mesajları |
| `rooms/open-turns.json` | Cevabı henüz gelmemiş turlar |
| `rooms/deleted/` | Silinen odalar, elle geri alınabilir |
| `live/` | Şu an çalışan işler |
| `permissions/` | Cevap bekleyen klasör izinleri |
| `service.token` | Sayfanın yazma anahtarı. Kimseyle paylaşma |
| `service.log` | Servisin kendi günlüğü |
| `quota-*.json`, `update.json` | Son kota bilgisi, son sürüm kontrolü |
| `agy-git/` | Salt okunur agy'nin git'e bakması için küçük dosyalar |
| `agy-*.agylog` | Çalışan bir agy'nin günlüğü, iş bitince silinir |
| `<proje>-<görev>.log` | npm görevlerinin çıktısı |

Kayıt klasörünün dışında:

| Yer | Ne |
|---|---|
| Projenin klasöründe `DECISIONS.md` | Odalarda verdiğin kararlar |
| `~/.gemini/parlens-home` (sadece Windows, agy'de MCP aracın varsa) | Salt okunur agy'nin araçsız klasörü. Silinebilir, gerekince yeniden oluşur |

Kod dosyalarının listesi [CONTRIBUTING.md](../CONTRIBUTING.md) içinde, ayarların tamamı [README.md](../README.md) içinde.

## 16. Bir şey çalışmıyorsa

| Belirti | Bak |
|---|---|
| Herhangi bir sorun | Önce `parlens doctor` |
| Odalar açılmıyor | `parlens service status`, gerekirse `parlens service start --open` |
| Servis başlamıyor | Kayıt klasöründeki `service.log` |
| "Folder outside allowed_roots" | `parlens allow <klasör>` |
| "is already changing files" | O klasörde başka bir ajan yazıyor. Bitmesini bekle ya da `plan` ile sor |
| "No model is chosen for OpenCode" | Odada model seç ya da `opencode_model` ayarla |
| Güncelledim ama eski sürüm görünüyor | Uygulamayı tamamen kapatıp aç, `parlens service restart` |
| agy çok geç cevap veriyor | Sayfada ya da cevapta "waiting for the MCP server ..." yazıyorsa o araç cevap vermiyor: `agy mcp remove <ad>` |
| npm logları sekmesi yok | Parlens üzerinden hiç npm görevi çalışmadı. İlk görevle kendiliğinden çıkar |
| `/parlens:` komutları görünmüyor | `parlens connect claude` (Claude Desktop'a bağlıysa `claude-desktop`), sonra Claude'u yeniden başlat |

---

Bir özellik değişince buradaki bölümü de aynı değişiklikte güncelleyelim.
