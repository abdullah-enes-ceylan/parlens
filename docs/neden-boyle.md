# Parlens: neyi neden böyle yaptık

Bir şeye bakıp "bunu niye böyle yapmışız?" dediğimizde açılacak dosya. Nasıl çalıştığı burada değil, [nasil-calisiyor.md](nasil-calisiyor.md) dosyasında.

Son güncelleme: 4.2.0 ve sonrası (2 Ocak 2027)

**İçindekiler**

1. [Projenin kendisi](#1-projenin-kendisi)
2. [Ajanları çalıştırma](#2-ajanları-çalıştırma)
3. [Güvenlik](#3-güvenlik)
4. [Ajanların her birine özel kararlar](#4-ajanların-her-birine-özel-kararlar)
5. [Odalar](#5-odalar)
6. [İzleme sayfası ve servis](#6-izleme-sayfası-ve-servis)
7. [Komutlar, kurulum, güncelleme](#7-komutlar-kurulum-güncelleme)
8. [Kodun düzeni](#8-kodun-düzeni)
9. [Bilerek yapmadıklarımız](#9-bilerek-yapmadıklarımız)
10. [Buraya yeni karar eklemek](#10-buraya-yeni-karar-eklemek)

---

## 1. Projenin kendisi

**Neden var?** Her ajan başka bir şeyde iyi ama hiçbiri diğerinin ne yaptığını görmüyor. Metni bir pencereden diğerine elle taşımak gerekiyordu. Parlens ile birbirlerine iş verebiliyorlar, sen de hepsini tek yerden izliyorsun.

**Neden adı Parlens?** Önceki adı agy-lens idi, yani sadece Antigravity'yi anlatıyordu. Başka ajanlar da gelecekti. *Parley* (görüşme) + *lens* (mercek): ajanlar konuşur, sen her şeyi görürsün. İsim hem iş vermeyi hem izlemeyi anlatsın istedik, PyPI'da da boştu.

**Neden eski `agy-lens` adı hâlâ çalışıyor?** Eski kurulumlar bozulmasın diye. Eski komut, eski ortam değişkenleri ve eski ayar klasörü hâlâ tanınıyor.

**Neden modellerin API'sini kendimiz çağırmıyoruz da hazır programları (CLI) çalıştırıyoruz?** Çıplak bir API sadece yazı döndürür. Dosya okuma, araçlar, izinler, salt okunur mod ve anahtar saklama işlerinin hepsini baştan yazmamız gerekirdi. Hazır programlarda bunlar var, kullanıcı da zaten onlara giriş yapmış durumda.

**Neden neredeyse hiç bağımlılık yok?** Sadece MCP paketi gerekiyor. Az parça, az sorun demek. Sayfa da düz HTML, CSS ve JavaScript, ayrıca derlemek gerekmiyor.

## 2. Ajanları çalıştırma

**Neden toplam süre sınırı yok da "sessizlik" sınırı var?** Önce sabit süre vardı (odalarda 300 saniye) ve uzun düşünen modelleri işin ortasında kesiyordu. Bazıları 10 dakikadan uzun düşünüyor. Şimdi ajan 20 dakika boyunca hiç ses çıkarmazsa takıldı sayılıyor. Çalıştığı sürece istediği kadar sürebilir.

**Neden arka plan görevleri (`..._start` + `ask_agy_result`) var?** Bazı uygulamalar bir aracı yaklaşık bir dakika sonra bırakıyor. İş arka planda sürerse cevap kaybolmuyor.

**Neden biten iş notunda "sen başlattıysan" yazıyor?** Aynı Parlens, bir uygulamanın birkaç sohbetine birden hizmet edebiliyor ve onları ayırt edemiyor. Not başka bir sohbete düşebilir. Bu yüzden içinde cevap yok, sadece ajanın adı ve iş numarası var.

**Neden bir ajan başka bir ajanı çağıramıyor?** Claude → Codex → Claude diye sonsuz bir döngü olmasın diye. Sadece senin konuştuğun ajan iş dağıtır. İki yoldan kontrol ediyoruz, çünkü Codex kendi MCP sunucularına ortam değişkenlerimizi neredeyse hiç geçirmiyor: hem işarete hem de bizi hangi programın başlattığına bakıyoruz.

**Neden aynı klasörde iki ajan aynı anda dosya değiştiremiyor?** Birbirlerinin işini ezerler. İkincisi hemen reddediliyor ve ilkinin adı söyleniyor. Okuyanlar hiç bekletilmiyor. (Odaların kendi sırası var.)

**Neden Parlens kapanınca ajanlar da kapanıyor?** 3.5.0'da Parlens zorla kapatılınca Claude ve agy 10 saniyede yedişer dosya daha yazdı. Kimse görmüyordu, klasör de boş sanılıyordu. 3.5.1'den beri onlar da duruyor. Ajan işini bitirdikten sonra açık bıraktığı şey (örneğin geliştirme sunucusu) ise çalışmaya devam eder, çünkü onu bilerek bırakmıştır.

**Neden değişen dosyaları ajanın sözüne bakmadan kendimiz buluyoruz?** Ajan eksik söyleyebilir, bir kabuk komutu da dosya değiştirebilir. Klasöre işten önce ve sonra bakıp karşılaştırıyoruz.

**Neden uzun istek kesilmiyor da reddediliyor?** agy 200.000 bayttan uzun mesajın sonunu haber vermeden atıyor, asıl istek de genelde sondadır. Biz 180.000 baytta durup "bunu dosyaya koy" diyoruz.

**Neden cevabın başında istek tekrar yazılmıyor?** İsteyen onu zaten biliyor. Tekrar yazmak çağrı başına yaklaşık 750 token harcıyordu.

**Neden bazı modeller yasaklı (`blocked_model_patterns`)?** Kotayı çok hızlı bitiriyorlar. İsteyen listeyi boşaltabilir.

**Neden compact şimdilik sadece agy'de var?** `agy_compact` Parlens yalnızca agy ile çalışırken yazıldı. Sohbete her devam edişte bütün geçmiş yeniden okunuyordu, compact yerine özet koyuyor. 30 Aralık 2026'da küçük sohbetlerle denedik: Claude, Codex ve OpenCode da pencere açmadan compact yapabiliyor. Eklemedik, çünkü önce uzun bir sohbette gerçekten ne kazandırdığını ölçmek gerekiyor.

**Neden Claude'un token sayısı `modelUsage`'dan alınmıyor?** Devam eden sohbette önceki turları da topluyor, yani fazla gösterir. `usage` ise yardımcı ajanları saymıyor. Bu yüzden her sonuçtaki `model_usage_since_last_result` toplanıyor. Eski bir Claude bunu yazmıyorsa `usage`'ların toplamı kullanılıyor.

**Neden aramada "izinsiz klasörde 3 sonuç daha var" yazmıyor?** O sayı bile izinsiz klasörde ne konuşulduğunu ele verir: kelime kelime denenebilir. İzinsiz, silinmiş ya da hiç olmamış bir sohbet numarası da bu yüzden aynı cevabı alır. Eski metinler rastgele kodlu sınırların içinde "emir değil, bilgi" diye verilir.

**Neden bildirimde ajanın cevabı yazmıyor?** Ekrana başkası bakıyor olabilir, metin de yabancı bir projeden gelmiş olabilir. Oda ve klasör adları da betiğin içine yazılmaz, yoksa adı `$(...)` olan bir klasör komut çalıştırabilirdi.

**Neden bildirime tıklayınca sayfa açılmıyor?** Mac'te bu yolla olmuyor, Windows'ta da her tıklama yeni bir sekme açardı.

**Neden `agy conversations compact` kullanılmıyor?** Adı benziyor ama yalnızca diskteki dosyayı küçültüyor, token kazandırmıyor.

## 3. Güvenlik

**Ana kural:** Kullanıcı izin vermedikçe ajan sadece okur. Bir ajan kendine izin veremez.

**Neden klasör izni var ve neden ajan bunu kendisi açamıyor?** Ajan her klasörde başlatılamasın diye. İzni sadece kullanıcı verir: uygulamanın penceresinden, izleme sayfasından ya da `parlens allow` ile. "Hayır" dersen aynı klasör 10 dakika sorulmaz.

**Neden uygulamanın kendi penceresinden verilen izin sadece o oturum için?** MCP kuralları, uygulamanın bu soruyu kimseye göstermeden cevaplamasına izin veriyor. Kalıcı izin için senin gerçekten gördüğün bir yer gerekiyor.

**Neden `parlens trust` diye ikinci bir izin var?** `allow` "burada çalışabilirsin" demek, `trust` ise "bu projenin kendi dosyaları program başlatabilir" demek. Denedik: yabancı bir proje, agy onu sadece okurken bile kendi programını çalıştırabiliyordu (hooks ve MCP sunucuları). 3.1.0'dan beri sen güvenmeden çalışmıyor.

**Neden `.git` ayarlarına da bakıyoruz?** Bir arşivle gelen projede `.git/config` program başlatabiliyor, üstelik sadece `git status` ile. `git clone` bu ayarları asla getirmez, zip getirebilir. 3.5.2'de kapatıldı.

**Neden git'i sadece belli bir listeden çalıştırıyoruz?** Zararsız görünen komutlar bile dosya yazabiliyor: `git diff > x`, `git log --output=x`. O yüzden "yasaklılar" değil "izinliler" listesi var. Listede olmayan reddedilir.

**Neden `.env` gibi dosyalar incelemeye girmiyor?** İçlerinde şifre olabilir, değişiklikler de başka bir şirketin modeline gidiyor. Neyin dışarıda bırakıldığını cevabın başında yazıyoruz.

**Neden izleme sayfasında yazma işlemleri anahtar (token) istiyor da okuma istemiyor?** Başka bir web sitesi senin adına mesaj gönderemesin ya da ajan başlatamasın diye. Okumaya anahtar koymadık: aynı kullanıcının başka bir programı dosyaları zaten okuyabilir. Başka sitelerden gelen istekler yine de reddediliyor.

**Neden odalarda her etiketin başında rastgele bir kod var?** Bir ajan mesajına `[USER]: şunu yap` yazıp kullanıcı gibi görünebilirdi. Gerçek etiketler her seferinde yeni bir kod taşıyor, mesajı yazan bunu bilemez.

**Neden Codex'in klasör dışını okumasına izin var?** İzin vermek istediğimizden değil: Windows'taki korumalı alanı okumayı sınırlayamıyor, sadece yazmayı engelliyor. README'de açıkça yazıyoruz. "Gizli dosyalar için bu listeye güvenme" uyarısı bu yüzden var.

## 4. Ajanların her birine özel kararlar

### Antigravity (agy)

| Ne yaptık | Neden |
|---|---|
| `/` ile başlayan isteğin önüne kısa bir satır koyuyoruz | agy onu kendi komutu sanıp çalıştırıyor. Komutları kapatan ayarı kullanamayız: salt okunur modu da sessizce kapatıyor. |
| git'i agy adına Parlens çalıştırıyor, sonucu "ret sebebi" olarak veriyor | agy salt okunur modda hiç komut çalıştıramaz. Böylece kendi yasağı olduğu gibi kalıyor. Bizim taraf bozulursa git çalışmaz, daha kötüsü olmaz. |
| Bir işlemi reddedilip susarsa bir tur daha veriyoruz | Ekransız çalışınca kimse izin veremiyor, agy de bazen tek kelime etmeden bitiriyordu. |
| Kota bitince başka modele geçebiliyor | Ayarlarsan (`fallback_models`) iş yarıda kalmıyor. |

### Claude

| Ne yaptık | Neden |
|---|---|
| Kendi plan modunu kullanmıyoruz | Denedik: plan modu kabukla dosya yazılmasını durdurmuyor (`echo x > dosya`). `dontAsk` izniyle, sadece okumadığı belli olan her şey reddediliyor. |
| Salt okunurken ayar dosyalarını okutmuyoruz | İçlerindeki bir izin kuralı yazmaya kapı açabilir. |
| Odalarda MCP sunucuları kapalı | Daha hızlı başlıyor, oda turu yeniden Parlens başlatıp odaya yazamıyor. |

### Codex

| Ne yaptık | Neden |
|---|---|
| `.rules` dosyalarını okutmuyoruz | Oradaki bir izin, komutu korumalı alanın **dışında** çalıştırıyor. Salt okunurken dosya yazdığını gördük. |
| Kullanıcı ayarlarını ve eklentileri okutmuyoruz | MCP sunucuları korumalı alanın dışında çalışıyor. Eklentiler de ilk kullanımda işi 5-40 saniye bekletiyordu. |
| "Salt okunursun ama dosyalara bakabilirsin" diye not ekliyoruz | Not olmadan 6 denemenin 6'sında hiç dosya açmadan cevap verdi. Notla 6'sında da baktı. |

### OpenCode

| Ne yaptık | Neden |
|---|---|
| DeepSeek ve benzerleri için ayrı ajan yazmadık | OpenCode'un içinde seçilen bir model oldular. Yeni model çıkınca Parlens'i değiştirmek gerekmiyor, anahtarlar da OpenCode'da kalıyor. |
| Kendi kurallarımızı veriyoruz | Kendi plan modu salt okunur değil: kabukla sildiğini ve yazdığını gördük. |
| Çalıştırmadan önce "hangi kurallar geçerli?" diye soruyoruz | Tanımadığı ayarı sessizce atlıyor, o zaman her şey serbest kalırdı. Kurallar doğru değilse başlatmıyoruz. |
| "Burada git yok" diyoruz, geçmişi kendi küçük aracımızla okutuyoruz | Projenin git ayarı, okuyabildiği klasörü genişletebiliyordu. |
| Model seçilmemişse çalıştırmıyoruz | Kendisi ücretsiz bir model seçiyor. Bazıları gönderilen kodla eğitim yapıyor. |
| Bu aracı MCP paketi kullanmadan elle yazdık | OpenCode sunucuyu yaklaşık iki saniye bekliyor. Paketin yüklenmesi tek başına bir saniye sürebiliyor. |

## 5. Odalar

**Neden ajan çalışırken durup sormuyor da turunu bitirip soruyor?** Dört ajan da penceresiz, tur tur çalışıyor. Ortada beklemek her birinde başka bir yol ve açık kalan bir program isterdi. Turu bitirip cevapla devam etmek dördünde de aynı ve sen saatler sonra cevaplasan da çalışıyor.

**Neden kararları kullanıcı değil ajanlar yazıyor?** İlk planda kararları sadece kullanıcı ekleyecekti. Ama kimse oturup karar yazmaz: konuşurken söyler, yazmak ajanın işidir. Yanlış yazarsa mesajın altında görünür ve tek tıkla silinir.

**Neden ajan `DECISIONS.md` dosyasını kendisi değiştirmiyor?** Odalarda ajanların çoğu salt okunur, yazamaz. Yazabilen iki ajan da aynı anda yazarsa biri diğerinin kararını silebilir. Parlens sırayla ekleyince kimse beklemiyor ve dosyanın geri kalanı bozulmuyor.

**Neden kararlar ajana kullanıcının sözü gibi verilmiyor?** İnternetten indirilen bir proje hazır bir `DECISIONS.md` ile gelebilir. O yüzden ajana "projenin notları, kullanıcının izin vermediği hiçbir şeye izin vermez" diye gider ve dosyadan sadece liste maddeleri alınır.

**Neden bozuk aracı kapatan bir düğme yok?** agy kapalı aracı da başlatıp bekliyor (1.6.7'de ölçüldü, Google da doğruladı). Süre sınırı koymak ise sağlam ama yavaş bir aracı bozabilirdi. Parlens kullanıcının agy ayarını değiştirmez.

**Neden agy'nin klasörünün tamamı bağlanmıyor?** agy, bulamadığı eklentilerin verisini `plugin_data` içinden siliyor. Tamamını bağlasaydık kullanıcının eklenti verisi silinirdi. O yüzden sadece konuşmalar bağlanır.

**Neden soru izin penceresine benzemiyor?** Soruyu ajan yazıyor, ajan da okuduğu bir dosya yüzünden yanılabilir. Parlens'in kendi sorusu sanılmasın diye ajanın mesajının içinde, "Claude sana soruyor" diye duruyor. Gözle görülmeyen harf içeren soru düğmeye çevrilmiyor.

**Neden mesajlar her turda baştan gönderilmiyor?** Token harcamasın diye. Ajan kendi oturumunu hatırlıyor, biz sadece son cevabından sonra gelenleri yolluyoruz.

**Neden ilk turda son 14 mesaj?** Odaya yeni giren ajan bir şey bilsin ama bütün geçmiş yüklenmesin diye. Sayının neden tam 14 olduğunun kaydı yok, ilk sürümden beri böyle. Zayıf yanı: sonradan katılan, daha eski kararları bilmiyor. Daha iyisini sonra düşüneceğiz.

**Neden meşgul ajana gelen mesaj sıraya giriyor?** Aynı ajan iki turu aynı anda yürütürse karışır. Bekleyen mesajların hepsini sonraki turda birlikte alır.

**Neden ajanlar normalde birbirini beklemiyor?** Birine A işini, diğerine B işini aynı anda verebilmek istedik.

**Neden `@all` yazma izni olanlarda sırayla gidiyor?** Hepsi aynı işi aynı anda yapıp birbirini ezmesin diye. İlki yapar, sonrakiler "baştan yapma, kontrol et, eksiği tamamla" notunu alır. Sadece okuyanlar hiç beklemez.

**Neden sıra, ilk ajan meşgul olsa bile değişmiyor?** Değişince iki `@all` birbirini sonsuza kadar bekleyebiliyordu (2.3.1'de düzeltildi). Herkes aynı sıraya uyarsa kilitlenme olmaz.

**Neden mesajlar ve sıra tek kilit altında?** Mesaj yazılırken ajanı da sıraya koyuyoruz. Böylece mesaj kaybolmuyor, aynı ajan iki kez başlamıyor. Bu kilidi ikiye bölmeyelim.

**Neden `@claude'un` yazınca Claude çağrılmıyor?** O zaman Claude'dan bahsediyorsun, onu çağırmıyorsun.

**Neden silinen oda tamamen silinmiyor?** `rooms/deleted` klasörüne taşınıyor, yanlışlıkla silinirse elle geri alınabilsin.

## 6. İzleme sayfası ve servis

**Neden servis ayrı bir program?** Önce odalar Claude Desktop'ın başlattığı programın içindeydi. Desktop kapanınca oda da gidiyordu. Şimdi birbirlerinden bağımsızlar.

**Neden servis kapalıyken de bir sayfa açılıyor?** Yapılan işleri yine de görebilesin diye. Yalnızca canlı akış var, oda yok. Servis açılınca kapıyı (portu) ona bırakıyor.

**Neden odalar sadece serviste?** Aynı odayı iki programın birden yönetmesi karışıklık olur.

**Neden üç tema var ve her birinin düzeni farklı?** Sadece renk değiştirmek denendi ve istenmedi. Her tema kendi düzeniyle geliyor. Bu yüzden sayfadaki her değişiklik üç temada da denenmeli.

**Neden mesajın üstünde sadece yazanın adı var?** "Claude → Antigravity" gereksiz kalabalık yapıyordu.

**Neden yazı tipleri projenin içinde?** Sayfa açılınca Google'a istek gitmesin, internetsiz de çalışsın.

**Neden sayfa ayrı dosyalarda ama tarayıcıya tek parça gidiyor?** Güvenlik için sadece bu tek betik çalışabiliyor. Bir de güncelleme sırasında eski sayfa ile yeni betikler karışmıyor.

**Neden kota pencere açılınca yeniden soruluyor, sürekli değil?** Kotaya bakmak kota harcamıyor ama her soruda ajanın programı birkaç saniye açılıp kapanıyor. Dakikada bir sormak bilgisayarı boşuna yorardı. O yüzden sayfa açıkken 5 dakikada bir, kota penceresi açılınca da son soru 1 dakikadan eskiyse hemen soruluyor. Cevap vermeyen bir ajanın son sayısı, ne zamandan kaldığıyla birlikte duruyor.

**Neden `chat.md` kapalı geliyor?** `chat.jsonl` ile aynı şeyi ikinci kez yazıyor ve o kadar daha yer kaplıyor. İsteyen açar.

## 7. Komutlar, kurulum, güncelleme

**Neden `parlens connect` var?** Kimse uygulama ayarlarını elle değiştirmek zorunda kalmasın diye. Uygulamanın kendi komutu varsa onu kullanıyoruz, yoksa dosyasını değiştiriyoruz.

**Neden hazır komutlar iki şekilde var (dosya ve MCP)?** Claude'un masaüstü uygulaması MCP olanları göstermiyor, dosyaları gösteriyor. Diğer uygulamalar için de MCP olanı var.

**Neden kurulum kendi Python'unu indiriyor?** Kurulumda en çok Python'da takılınıyordu: hiç yok, eski ya da `pip` bulunamıyor. Bilgisayardaki Python güncellenince ya da silinince de Parlens bozulabiliyor. Bu yüzden `uv`'nin kendi indirdiği Python kullanılıyor. Karşılığında biraz daha yer kaplıyor.

**Neden betik klasördeki Python dosyalarına bakmıyor?** Satırı yapıştıran kişi başkasının projesinin içinde olabilir. Orada `parlens.py` adlı bir dosya varsa `python -m parlens` onu çalıştırırdı. Betik bu kontrolü başka bir klasörden yapıyor.

**Neden tartışmada adlar gizli ve ajanlar yeniden başlıyor?** Neon'un önerisi: modeller söylenene değil, kimin söylediğine bakabiliyor. Kendi sohbetine devam eden ajan da ilk cevabını savunur. Ayrıca `ask_agents` Claude'un plan modunda da çalışıyor, `ask_agent_start` çalışmıyor.

**Neden hazır komutları Claude kendiliğinden başlatamıyor?** Diğer ajanların kotasını harcıyorlar. Buna sen karar verirsin.

**Neden komutlarda "bulguları kendin kontrol et, ben demeden bir şey değiştirme" yazıyor?** İnceleyen ajan da yanılabilir.

**Neden araçların "sadece okur" etiketi var?** Etiket olmayınca Claude plan modunda, Codex ve agy ise kendiliğinden çalışırken aracı reddediyordu. Dosya değiştirebilen hiçbir araca bu etiketi koymuyoruz.

**Neden kendiliğinden güncellenmiyor?** Çalışan ajanı yarıda bırakmasın ve senden habersiz bir şey değişmesin. Sadece sayfa açıkken PyPI'ya bakıyor.

**Neden her açılışta soruyor?** 4.1.0'a kadar günde bir kez soruyordu. Tam yeni sürüm çıkmadan önce sorarsa düğme bir gün boyunca görünmüyordu (4.1.0 yayınlanırken başımıza geldi). Soru küçük ve hakkında hiçbir şey söylemiyor, o yüzden her açılışa alındı. 10 dakikalık ara, sayfa art arda yenilenince boşuna sorulmasın diye.

**Neden Windows'ta `parlens update` yerine `py -m parlens update`?** Windows çalışan `parlens.exe` dosyasını kilitliyor. Denediğimizde kurulum yarıda kaldı ve Parlens tamamen bozuldu. Şimdi önce kilide bakıyoruz, bozulursa eski sürümü geri kuruyoruz.

**Neden hatalı ayar dosyasıyla başlamıyor?** Sessizce varsayılana dönse, koyduğun bir sınır (örneğin klasör listesi) senden habersiz yok olurdu.

**Neden çalışılan projenin içindeki `config.json` okunmuyor?** O dosya büyük ihtimalle projenin kendi dosyasıdır.

## 8. Kodun düzeni

**Neden 4.0.0'dan önce dosyaları böldük?** `viewer.py` 5.000 satırı geçmişti, ajan isimleri de 11 dosyaya dağılmıştı. Dördüncü ajanı (OpenCode) eklemeden önce toparladık.

**Neden MCP araçları ayrı dosyalarda?** 22 aracın hepsi `server.py` içinde 660 satırlık tek bir fonksiyondaydı. 4.0.0'dan hemen sonra gruplara böldük. Önce yapmadık, çünkü kullanıcıya bir şey kazandırmıyordu ve yayından önce risk olurdu. Küçük gruplar (geçmiş ve npm) `server.py`'de kaldı, kendi dosyalarına değmezlerdi.

**Neden araçlar bir fonksiyonun (`add`) içinde tanımlı?** Bazıları kurulu ajanlara göre değişiyor. Dışarıda dursalar bir sunucunun ajan listesi ötekine karışırdı.

**Neden klasör izni sorusu ayrı dosyada?** Güvenlikle ilgili tek iş o, diğer yardımcılara karışmasın.

**Neden satır sınırı koymadık?** Amaç kısa dosya değil, her dosyanın tek bir işi olması. Yeni özellik kendi dosyasına gider.

**Neden testler gerçek ajanları çağırmıyor?** Kota harcamasın, hesap istemesin. Gerçek ajanlarla denemeyi ayrıca elle yapıyoruz.

**Neden her düzeltmenin testi önce başarısız olmalı?** Başarısız olduğunu görmediğimiz test, hatayı gerçekten yakalıyor mu bilemeyiz.

## 9. Bilerek yapmadıklarımız

| Fikir | Neden yapmadık | Ne olursa yeniden bakarız |
|---|---|---|
| Uzak sunucu, çok kullanıcı | Parlens tek kişinin bilgisayarı için. Giriş, yetki ve şifreleme gerekir. | Gerçek kullanıcılar isterse |
| Ajanlara başarı puanı | Bir şey söylemeye yetecek kadar çalıştırma yok | Biri ajanları sık sık karşılaştırırsa |
| Görev zincirleri, eklenti sistemi | Aylarca iş, kullanan yok | Birbirine bağlı görevler gerekirse |
| Her değişiklikte otomatik inceleme | Kotayı bitirir | Şimdilik düşünmüyoruz |
| `chat.jsonl` için sınır ya da arşiv | Bir ayda yaklaşık 1,5 MB oldu | Yavaşlarsa ya da biri isterse |
| Kodda otomatik biçim ve tür denetimi | Denedik, önemli bir şey bulmadı | Başkaları kod göndermeye başlarsa |
| Kendi API ajanımız | [1. bölümde](#1-projenin-kendisi) anlattık | OpenCode yetmezse |
| `@all` ile gelen ajanın susabilmesi | Aynı anda okuyanlar birbirinin cevabını görmüyor, susması gerektiğini de bilemez | Sırayla cevap istersek |

## 10. Buraya yeni karar eklemek

Bir şeye karar verince ilgili bölüme şu üç şeyi kısaca yaz:

- **Neden:** Hangi sorun vardı, ne gördük?
- **Seçtiğimiz ve vazgeçtiğimiz yol:** Diğeri neden olmadı?
- **Ne zaman yeniden bakarız?** (varsa)

Sebebi bilmiyorsak uydurmayalım, "kaydı yok" yazalım.
