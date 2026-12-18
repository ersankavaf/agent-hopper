# agent-hopper

Mevcut AI aboneliklerini (Claude, ChatGPT/Codex, …) API key olmadan birlikte
kullanan çoklu-agent orkestratörü:

- Resepsiyonist agent işi doğru seviyeye yönlendirir.
- Ya da **lead çifti**: doğrudan lead'le konuşursun, her mesajın aynı anda iki modele
  (ör. Claude Opus ve GPT Astra) gider; birlikte düşünüp ortak karar verirler.
- Lead / orta / basit seviyeler; her biri için sağlayıcı, model ve effort seçilir.
- Her seviyede isteğe bağlı aktör–kritik çapraz kontrolü.
- Kota azalınca iş, bağlamıyla birlikte başka sağlayıcıya devredilir.
- Sağlayıcılar plugin: yeni bir servis, agent-hopper'a dokunmadan eklenir.

Desteklenen sağlayıcılar: **Claude Code** (`claude`), **OpenAI Codex CLI** (`codex`),
**Qwen Code** (`qwen`, Qwen4-Max dahil), **Google Antigravity CLI** (`agy`, Gemini),
**Meta Muse Code** (`muse`). Her biri kendi resmi CLI'ı ve kendi girişinle çalışır.

Durum: erken aşama. Şu an çalışan: sağlayıcı plugin sistemi, `quota` komutu,
kurulum dosyası, agent'ı headless çalıştırma, kota eşiğinde otomatik devir,
resepsiyonist yönlendirmesi, lead'in alt işleri orta/basit agent'lara devretmesi
ve her rolde isteğe bağlı aktör–kritik incelemesi.

## Kurulum

```bash
uv tool install -e .     # ya da: pipx install -e .
```

Kurmadan denemek için: `PYTHONPATH=src python3 -m agent_hopper ...`

## Lead çifti: iki model birlikte düşünür

[examples/pair.toml](examples/pair.toml). Resepsiyonist yok, ara katman yok. Lead'e bir `partner`
verince lead iki modelden oluşur:

```toml
[roles.lead]
provider = "claude"          # başkan: ortak cevabı yazar, işi uygular
model = "opus"
effort = "high"
partner = { provider = "codex", model = "gpt-6.3-astra", effort = "high" }
```

### Lead'in kendi CLI'ında (`agent-hopper`)

`agent-hopper` yazınca lead'in **kendi CLI'ı** açılır (Opus için Claude Code). Doğrudan Opus'la,
Claude Code'un bütün arayüzüyle konuşursun; partner arka planda çalışır:

- **Mesajların partnere de gider.** Claude Code'un mesaj kancası (UserPromptSubmit) her mesajını
  Opus görmeden önce partnere de verir. Partner o anda kendi başına araştırmaya başlar, Opus da
  kendi araştırmasını yapar.
- **Opus partnerle araçlar üzerinden konuşur:**
  - `partner_proposal`: partnerin bağımsız önerisini okur.
  - `partner_discuss`: kendi önerisini ve karşı önerinin eleştirisini gönderir, cevabı alır.
  - `partner_check`: işten sonra partner sonucu kendisi kontrol eder (çıktılar, testler, metrikler)
    ve sonuçları kendisi yorumlar.
- **Sana ortak cevap gelir:** öneri, alternatifler, farklı düşündükleri yer. İşi Opus Claude
  Code'da yapar.
- **`solo: ...`** ile başlayan mesaj sadece Opus'ta kalır. Claude Code'da `/` kendi komutları için
  kullanıldığı için `/solo` yerine bu ön ek kullanılır.
- **Opus'un cevapları kaydedilir.** Claude Code'un durma kancası (Stop), Opus'un her cevabını
  kaydeder. Partner, katılmadığı mesajları (ör. `solo:`) sonra okur.
- **`agent-hopper -c`** aynı konuşmayı açar. Hem Opus hem partner kendi oturumlarıyla devam eder.
- **Kota:**
  - Partnerin kotası biterse araçlar bunu söyler, Opus tek başına devam eder.
  - Opus'un kotası biterse Claude Code durur. `agent-hopper -c` yazdığında bu sefer **partnerin
    CLI'ı** (Codex) lead olarak açılır. Partner olarak kullandığı oturumla açıldığı için bütün
    tartışmaları bilir.
  - Opus'un kotası geri gelince `agent-hopper -c` yine Opus'u açar. Opus yokken olanların özetini alır.
- **Codex de kendi kancalarıyla çalışır.** Kancalar sadece o oturum için verildiğinden Codex,
  kanca güveni atlandı diye bir uyarı gösterir.

### agent-hopper'ın kendi sohbeti (`agent-hopper chat`)

Aynı çift, agent-hopper'ın basit sohbetinde de çalışır. Burada her mesajın iki modele aynı anda gider:

1. **Önce kendi başlarına:** İkisi paralel araştırır ve kendi önerisini yazar. Bu adımda dosya
   değiştirmezler, birbirlerinin önerisini de görmezler.
2. **Sonra birbirlerinin önerisine bakarlar:** Her biri diğerinin önerisini okur. Nerede daha iyi,
   nerede yanlış, onu söyler ve kendi pozisyonunu günceller.
3. **Ortak cevap:** Başkan çiftin cevabını yazar: önerdikleri yol, alternatifler ve hâlâ farklı
   düşünüyorlarsa iki tarafın görüşü. Karar vermen gereken bir şey varsa onu sorarlar.
4. **Uygulama:** Sadece sen bir iş istediysen (kod, komut, test, video...), ikisi anlaştıysa ve
   seçmen gereken bir şey kalmadıysa yapılır. Başkan işi, tartıştığı oturumun içinde kendisi yapar
   ve raporuna kanıt koyar: çalıştırdığı komutlar ve çıktıları, ürettiği dosyalar, riskli yerler.
   Partner de **sonucu** kendi oturumunda, yani tartışmayı hatırlayarak inceler: çıktı dosyalarına,
   videolara, metriklere ve test sonuçlarına bakar. Kodu sadece önemli yerlerde okur.
5. **Sonuçları ikisi de yorumlar:** İş bitince ikisi de sonuçlara kendisi bakar. Testleri
   çalıştırır, videoyu inceler, metrikleri hesaplar ve kendi yorumunu yazar: sonuçlar ne gösteriyor,
   ne işe yaradı, ne şaşırttı, sırada ne yapılmalı. Yorumlanacak bir şey varsa birbirlerinin
   yorumunu okurlar ve başkan ikisinin görüşünü birleştirip sana yazar. Yoksa iki yorum ayrı ayrı
   gösterilir. Bu adımda rolün yetkisiyle çalışırlar, ama proje dosyalarını değiştirmezler.
   Aksi halde sana sorarlar. "Tamam, ikinci yolla yap" dediğinde uygularlar.

Sohbet ya da basit bir soru tartışmaya gerek görmez: 2. ve 3. adımlar atlanır, başkan cevap verir.

**Kota:** İş sırasında birinin kotası biterse diğeri tek başına devam eder:

- Bu durum ekranda yazar. Bitenin kotası açılıp açılmadığı bir sonraki mesajda yeniden kontrol edilir.
- Geri gelen model kaçırdığı turların özetini alır: sorduğun şeyler, verilen cevaplar, yapılan işler.
  Böylece ikisi aynı yerden devam eder.
- Uygulama sırasında başkanın kotası biterse işi partner devralır. O zaman işi inceleyecek kimse
  kalmaz; sonuç "incelenmedi" olarak bildirilir, partner kendi işini onaylamaz.

**Tek model, düşük maliyet: `/solo <mesaj>`.** Mesaj sadece başkana (ör. Opus) gider:
tartışma, kontrol ve sonuç yorumu yapılmaz, normal bir agent'a iş vermek gibidir. Başkan mesajı
kendi oturumunda işler, yani önceki konuşmayı bilir; iş gerekiyorsa doğrudan yapar. Partner bu
mesajı ve sonucunu bir sonraki normal mesajda özet olarak alır. Başkanın kotası bitmişse mesajı
partner alır.

Bu sohbette `/details`, son mesajın bütün tartışmasını gösterir: iki öneri ve iki eleştiri. Hepsi
`.agent-hopper/logs/*-pair-*.log` dosyalarına da yazılır. `/clear` iki modele de yeni oturum açar,
`agent-hopper -c` ise kaldığın yerden devam eder. `agent-hopper run --role lead "..."` aynı süreci
tek seferlik çalıştırır.

Tartışma adımlarında iki model de salt okunurdur. Claude bu adımlarda web'de arama yapıp sayfa
okuyabilir (`WebSearch`, `WebFetch`).

## Örnek ekip

[examples/team.toml](examples/team.toml): ucuz Claude resepsiyonist, GPT-6.3 Astra
staff engineer ve araştırmacı (lead), Claude Opus junior yazılımcı (mid), ucuz
Claude basit işler (ffmpeg vb.; ffmpeg shell komutu olduğu için sadece bu rolde
`access = "full"`); her rolün yedekleri ve lead için Opus kritiği.

## Kullanım

Proje klasöründe sadece `agent-hopper` yaz: resepsiyonistin **kendi CLI'ı** (Claude Code,
Codex ya da Qwen Code) normal arayüzüyle açılır. agent-hopper ona iki şey ekler:
"sen resepsiyonistsin, işi kendin yapma" talimatı ve ekibi araç olarak veren bir MCP
sunucusu: `dispatch(role, task, continue)` ve `quota()`.

```
$ agent-hopper
» receptionist: claude haiku effort=low in Claude Code; team tools: dispatch, quota
> test.mp4 videosunu 320x180'e küçültüp small.mp4 olarak kaydet
  ⏺ agent_hopper - dispatch (role: "simple", task: "Resize the video file test.mp4 ...")
  test.mp4 videosunu 320x180'e küçülttüm ve small.mp4 olarak kaydettim. ...
```

- Resepsiyonist sohbete kendisi cevap verir; iş gerekiyorsa görevi eksiksiz yazıp
  `dispatch` ile doğru role verir. Takipte (`continue: true`) aynı agent'ın oturumu sürer.
- İşin ilerleyişi MCP ilerleme bildirimleriyle gider ve `.agent-hopper/logs/` altına yazılır
  (canlı izlemek için `tail -f`).
- Resepsiyonist kendi başına dosya değiştirmez: Claude'da `Edit/Write/Bash` kapalı, Codex'te
  sandbox salt okunur.
- Resepsiyonistin sağlayıcısı bunu desteklemiyorsa (Antigravity, Muse) ya da config'te
  resepsiyonist yoksa agent-hopper'ın kendi basit sohbeti açılır; onu her zaman
  `agent-hopper chat` ile de açabilirsin.

Tek seferlik ve script'ler için:

```bash
agent-hopper init               # kurulum sihirbazı: sağlayıcılar, roller, kritikler, eşikler
agent-hopper init --defaults    # soru sormadan önerilen ayarlarla
agent-hopper config show        # kurulumun özeti
agent-hopper config check       # kurulumu doğrula (model, effort, eşikler)
agent-hopper run "görev"        # resepsiyonist doğru role yönlendirir; lead alt işleri delege eder,
                                #   kota azalınca iş yedeğe devredilir
agent-hopper run --role lead "görev"                                # resepsiyonisti atla
agent-hopper run --no-review "görev"                                # kritik incelemesini atla
agent-hopper run --from-handoff .agent-hopper/handoffs/<dosya>.md   # kalan işi elle devam ettir
agent-hopper run --no-handover "görev"                              # sadece primary agent
agent-hopper run --role simple --access read-only "görev"
agent-hopper run --provider codex --model gpt-6-luna "görev"
agent-hopper run --resume <session_id> "devam et"
agent-hopper providers          # yüklü plugin'ler
agent-hopper quota              # kotalar ekranda kalır ve kendini günceller (Ctrl-C ile çık)
agent-hopper quota -n 30        # 30 saniyede bir yeniden oku (varsayılan 60, en az 10)
agent-hopper quota --once       # bir kere yaz ve çık
agent-hopper quota codex --json # makine tarafından okunur çıktı (bir kere)
agent-hopper quota -v --once    # değerlerin nereden okunduğu
```

```
PROVIDER  WINDOW      USED              RESETS
claude    5h session  9%    #.........  12:20 (in 4h 01m)
          weekly      41%   ####......  Dec 13 16:00 (in 1d 7h)
codex     5h          100%  ##########  12:01 (in 3h 42m)         BLOCKED
          weekly      16%   ##........  Dec 19 07:01 (in 6d 22h)
```

Terminalde `agent-hopper quota` ekranda açık kalır: kota her dakika yeniden okunur, sıfırlanma geri sayımları ve "son güncelleme" her saniye ilerler. Bir sağlayıcı bir kere okunamazsa son iyi değer gösterilmeye devam eder ve altta uyarı çıkar. Çıktı bir dosyaya ya da başka bir komuta yönlendirilince bir kere yazılır.

Kota okuma ücretsizdir (model çağrılmaz). `--allow-spend`, ücretsiz yöntem
çalışmazsa küçük bir model çağrısına izin verir.

## Yedekler: kota dolunca kim devralır

Her rol için istediğin kadar yedek yazabilirsin. Sıra önemlidir: kotası olan ilk agent işi alır.

```toml
[roles.lead]
provider = "codex"
model = "gpt-6.3-astra"
fallbacks = [
  { provider = "claude", model = "opus", effort = "high" },
  { provider = "antigravity", model = "gemini-4-hydrogen-xhigh" },
]
```

- **Kota doluyken:** Her yeni iş önce asıl agent'ın (Astra) kotasına bakar. Doluysa iş sıradaki yedeğe (Opus) gider.
- **Kota açılınca:** Kendiliğinden geri dönülür. Bir sonraki iş yine Astra'dan başlar, ayrıca bir şey yapman gerekmez. O sırada yedekte süren bir iş yarıda kesilmez, yedek o işi bitirir.
- **İş sırasında kota biterse:** agent durdurulur, bir devir notu yazdırılır ve iş not ile birlikte yedeğe geçer.
- **Devam etmek:** "Şunu da düzelt" dediğinde işi en son hangi agent yaptıysa (asıl ya da yedek) onun oturumu sürdürülür. O agent artık çalışamıyorsa (kotası bitti ya da asıl agent'ın kotası geri geldi), işi alan agent'a "önceki işi şu agent yaptı, önce dosyaların durumuna bak" notu verilir.
- **Eleştirmen düzeltmeleri** de işi yapan agent'ın kendi oturumunda yapılır.

Kimin kotasının ne durumda olduğunu `agent-hopper quota` ya da canlı durum satırı gösterir.

## Kaldığın yerden devam: `agent-hopper -c`

`agent-hopper`'ı kapatıp sonra aynı klasörde `agent-hopper -c` dersen oturum aynen geri gelir:

- **Resepsiyonist:** Aynı Claude Code ya da Codex konuşması açılır, önceki mesajlar yerinde olur.
- **Ekip (lead, mid, simple):** Her rolün son agent oturumu saklanır. "Devam et" ya da "şunu da düzelt" dediğinde agent kendi oturumundan, bildikleriyle devam eder.
- **Alt-agent'lar:** Lead'in delege ettiği her rolün oturumu da saklanır. Lead bir alt işi `continue` ile sürdürebilir.
- **Yarıda kesilen işler:** agent-hopper kapanırken çalışan agent'lar durdurulur, oturumları saklanır. Açılınca resepsiyoniste hangi işlerin yarıda kaldığı söylenir.
  - Aynı iş tekrar gönderildiğinde agent yeni oturum açmaz, kesildiği oturumdan devam eder. Ona da "kesintiye uğradın, yapılanları kontrol et ve bitir" denir.
  - Bu, lead'in alt işleri için de geçerlidir.

Bilgiler proje klasöründe `.agent-hopper/session.json` dosyasında tutulur. Yerleşik sohbet için: `agent-hopper chat -c`.

## Canlı durum satırı

`agent-hopper` resepsiyonisti Claude Code ya da Codex içinde açtığında, o CLI'ın kendi alt satırında agent-hopper'ın durumu görünür. Bu satır sohbete hiçbir şey eklemez:

```
🐇 agent-hopper  💁 haiku  🧠 gpt-6.3-astra  👷 opus  ⚡ haiku
📊  claude 5h 39% wk 56%  codex 5h 13% wk 18%  agy wk 19%
⏳ 🧠 lead · codex gpt-6.3-astra (high) · 3m12s · 🤝 delegate → simple: Make clip.mp4…
   ↳ ⏳ ⚡ simple · claude haiku (low) · 40s · 💻 Bash ffmpeg -i test.mp4 -t 1 clip.mp4
```

- **Birinci satır:** ekip.
- **İkinci satır:** ekibin kullandığı bütün sağlayıcıların kotası. Yeşil, sarı ya da kırmızı görünür; devir eşiğine gelince kırmızı olur.
- **Sonraki satırlar:** çalışan iş, lead'in delege ettiği alt işler ve her birinin son adımı. İş yoksa son biten iş gösterilir.

Nasıl çalıştığı:

- **Claude Code:** Satır, `--settings` ile sadece bu oturum için verilen bir `statusLine` komutudur ve 2 saniyede bir yenilenir. Ayar dosyaların değişmez.
- **Codex:** Satır, Codex'in deneysel "custom status line" özelliğiyle çizilir. Bu özellik de sadece bu oturum için açılır ve footer'ı resepsiyonistin MCP sunucusu doldurur.
- **Kota:** Kota bilgisi `~/.cache/agent-hopper/quota.json` önbelleğinden okunur; MCP sunucusu bu önbelleği 3 dakikada bir tazeler. Claude ve Codex'in kendi limitleri ise CLI'ın verdiği canlı bilgiden gelir.
- **İşler:** İşler `.agent-hopper/jobs/` klasörüne yazılır.

Durum satırını kapatmak için: `agent-hopper --no-status`. Qwen Code'da oturuma özel ayar verilemediği için bu satır yoktur.

## Görünüm

Terminalde renkli yazı, ikon ve tablo kullanılır; çıktı bir dosyaya ya da pipe'a gidiyorsa renk kapanır.

- `NO_COLOR=1`: renkleri kapatır.
- `FORCE_COLOR=1`: pipe'ta da renk kullanır.
- `AGENT_HOPPER_ASCII=1`: emoji yerine düz ASCII işaretler kullanır (emoji göstermeyen terminaller için).

Resepsiyonist Claude Code ya da Codex içinde açıldığında o CLI'ın kendi arayüzü kullanılır. Resepsiyoniste cevaplarını Markdown ve birkaç emoji ile düzenli yazması söylenir.

## Testler

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -t .
```

## Belgeler

- [docs/DESIGN.md](docs/DESIGN.md): tasarım ve araştırma notları
- [docs/PLUGINS.md](docs/PLUGINS.md): yeni sağlayıcı eklemek
