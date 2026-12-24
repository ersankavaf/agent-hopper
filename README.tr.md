# agent-hopper

[![test](https://github.com/ersankavaf/agent-hopper/actions/workflows/test.yml/badge.svg)](https://github.com/ersankavaf/agent-hopper/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)

[English](README.md)

**Zaten abone olduğun AI kodlama agent'larını tek bir ekipte çalıştır.** agent-hopper her agent'ına
(Claude Code, Codex CLI, Qwen Code, ...) bir rol verir, onları birbirlerinin işini görmeden paralel
çalıştırır ve sana bir şey gelmeden önce birbirlerini kontrol ettirir.

- **Agent'ları rollere tek bir dosyada ata.** Her role istediğin sağlayıcı, model ve effort,
  yedekleriyle. Ekibi `agent-hopper.toml`'u düzenleyerek ya da `agent-hopper configure` ile değiştir.
- **Önce bağımsız çalışma, sonra çapraz kontrol.** Lead çiftinde farklı sağlayıcılardan iki model
  her isteği önce kendi başına, paralel araştırır; sonra birbirinin önerisini okuyup eleştirir ve
  tek bir cevapta anlaşır: alternatifler ve hâlâ farklı düşündükleri yerle birlikte. Biri işi yapar,
  diğeri sonucu kontrol eder: çıktılar, test sonuçları, metrikler.
- **Kota bitince durmaz.** Bir abonelik bitmek üzereyken iş, devir notuyla başka bir agent'a geçer;
  kota geri gelince geri döner.
- **Kendi CLI'ların, kendi girişlerin.** Her agent sağlayıcının değiştirilmemiş resmi CLI'ıdır ve
  senin hesabınla girişlidir; yani senin aboneliğini ve alışık olduğun arayüzü kullanır.
  agent-hopper giriş bilgilerine hiç dokunmaz.

```
sen ──► lead çifti ──► Claude Opus ─┐  kendi başlarına, paralel öneri
                     └► GPT Astra  ─┤  birbirinin önerisini inceleme
                                    └► tek ortak cevap ──► işi Opus yapar ──► sonucu Astra kontrol eder
```

İki düzen:

- **Lead çifti** (önerilen): lead'le onun kendi CLI'ında (ör. Claude Code) konuşursun; her mesajın
  başka bir sağlayıcıdan olan partnerine de gider.
- **Ekip:** Ucuz bir resepsiyonist her isteği lead, orta ya da basit bir agent'a yollar; her birinin
  kendi sağlayıcısı ve modeli vardır, istersen başka bir sağlayıcıdan kritik de.

Sağlayıcılar: **Claude Code** (`claude`), **OpenAI Codex CLI** (`codex`), **Qwen Code** (`qwen`),
**Google Antigravity CLI** (`agy`), **Meta Muse Code** (`muse`), ve [plugin](docs/PLUGINS.md)
olarak daha fazlası.

Durum: erken aşama (0.x), yazarı her gün kullanıyor. macOS'ta denendi; CI testleri Ubuntu ve
macOS'ta çalıştırır.

## Hızlı başlangıç

En az bir AI CLI'ı kurulu ve girişli olmalı (çift için iki tane: ör. Claude Code ve Codex CLI).
agent-hopper onların aboneliğini kullanır, hiçbir key istemez.

```bash
# 1. kur (Linux ve macOS; Python, uv ya da sudo gerekmez)
curl -fsSL https://raw.githubusercontent.com/ersankavaf/agent-hopper/main/install.sh | sh

# 2. proje klasöründe birkaç soruyu cevapla; agent-hopper.toml dosyasını yazar
cd ~/projem
agent-hopper configure

# 3. başlat
agent-hopper          # lead'in kendi CLI'ını açar (ör. Claude Code)
agent-hopper -c       # sonra: kaldığın yerden devam
```

Kurulum betiği bilgisayarına uygun hazır agent-hopper'ı son sürümden indirir, sürümün checksum'ıyla
doğrular ve sadece senin kullanıcın için kurar (`~/.local/share/agent-hopper`, komut
`~/.local/bin` içinde). `curl` ya da `wget`, hangisi varsa onunla çalışır. Güncellemek için aynı
satırı tekrar çalıştır; `agent-hopper --version` hangi sürümün kurulu olduğunu gösterir. Bir
sürümde kalmak için: `curl -fsSL .../install.sh | AGENT_HOPPER_VERSION=0.1.0 sh`. Kaldırmak için
o iki yolu sil. Her sürümde neyin değiştiği [CHANGELOG.md](CHANGELOG.md) dosyasında.

Python 3.11+ varsa Python aracı olarak da kurabilirsin:
`uv tool install git+https://github.com/ersankavaf/agent-hopper` (ya da `pipx install ...`).

`agent-hopper configure` sana hangi düzeni istediğini (çift ya da ekip), her üyenin hangi abonelik
ve modeli kullanacağını, ne kadar düşüneceğini ve projende neler yapabileceğini sorar. Varsayılanlar
bilgisayarında kurulu sağlayıcılardan ya da mevcut `agent-hopper.toml`'undan gelir; dosyayı
değiştirirsen eskisi `agent-hopper.toml.bak` olarak kalır. Elle yazdığın bir dosyayı
`agent-hopper config check` kontrol eder.

## Lead çifti: iki model birlikte düşünür

Lead'e bir `partner` verince lead iki modelden oluşur ([examples/pair.toml](examples/pair.toml)):

```toml
[roles.lead]
provider = "claude"          # başkan: ortak cevabı yazar, işi uygular
model = "opus"
effort = "high"
partner = { provider = "codex", model = "gpt-6.3-astra", effort = "high" }
# isteğe bağlı: biri kotasını bitirince sırayla kim yerine geçer
# fallbacks = [{ provider = "antigravity", model = "gemini-helium-high" }]           # lead için
# partner_fallbacks = [{ provider = "antigravity", model = "gemini-helium-high" }]   # partner için
```

Yedek yoksa kotası olan üye tek başına devam eder. `agent-hopper configure` ikisini de sorar ve
seçerken her aboneliğin kotasını gösterir.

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
  - Partnerin kotası biterse araçlar bunu söyler, Opus tek başına devam eder; partnerin yedekleri
    varsa (`partner_fallbacks`) kotası olan ilk yedek partnerin yerine geçer.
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
   gösterilir.

Sohbet ya da basit bir soru tartışmaya gerek görmez: 2. ve 3. adımlar atlanır, başkan cevap verir.

**Kota:** İş sırasında birinin kotası biterse diğeri tek başına devam eder. Bu durum ekranda yazar;
bitenin kotası bir sonraki mesajda yeniden kontrol edilir, geri gelen model kaçırdığı turların
özetini alır. Uygulama sırasında başkanın kotası biterse işi partner devralır; o zaman işi
inceleyecek kimse kalmaz ve sonuç "incelenmedi" olarak bildirilir.

**Tek model, düşük maliyet: `/solo <mesaj>`.** Mesaj sadece başkana gider, kendi oturumunda:
tartışma, kontrol ve sonuç yorumu yapılmaz. Partner bu mesajı bir sonraki normal mesajda özet
olarak alır.

`/details` son mesajın bütün tartışmasını gösterir. Hepsi `.agent-hopper/logs/*-pair-*.log`
dosyalarına da yazılır. `/clear` iki modele de yeni oturum açar, `agent-hopper chat -c` devam eder.
`agent-hopper run --role lead "..."` aynı süreci tek seferlik çalıştırır.

## Ekip düzeni

[examples/team.toml](examples/team.toml): ucuz Claude resepsiyonist, GPT Astra lead (staff
engineer ve araştırmacı), Claude Opus orta seviye (yazılımcı), ucuz Claude basit işler (ffmpeg vb.;
sadece bu rolde `access = "full"`); her rolün yedekleri ve lead için Opus kritiği.

Proje klasöründe `agent-hopper` yazınca resepsiyonistin **kendi CLI'ı** (Claude Code, Codex ya da
Qwen Code) açılır. agent-hopper ona iki şey ekler: "sen resepsiyonistsin, işi kendin yapma"
talimatı ve ekibi araç olarak veren bir MCP sunucusu: `dispatch(role, task, continue)` ve `quota()`.

```
$ agent-hopper
» receptionist: claude haiku effort=low in Claude Code; team tools: dispatch, quota
> test.mp4 videosunu 320x180'e küçültüp small.mp4 olarak kaydet
  ⏺ agent_hopper - dispatch (role: "simple", task: "Resize the video file test.mp4 ...")
  test.mp4 videosunu 320x180'e küçülttüm ve small.mp4 olarak kaydettim. ...
```

- Resepsiyonist sohbete kendisi cevap verir; iş gerekiyorsa görevi eksiksiz yazıp `dispatch` ile
  doğru role verir. Takipte (`continue: true`) aynı agent'ın oturumu sürer.
- İşin ilerleyişi MCP ilerleme bildirimleriyle gider ve `.agent-hopper/logs/` altına yazılır
  (canlı izlemek için `tail -f`).
- Resepsiyonist kendi başına dosya değiştirmez: Claude'da `Edit/Write/Bash` kapalı, Codex'te
  sandbox salt okunur.
- Resepsiyonistin sağlayıcısı bunu desteklemiyorsa (Antigravity, Muse) ya da resepsiyonist yoksa
  agent-hopper'ın kendi basit sohbeti açılır; onu her zaman `agent-hopper chat` ile açabilirsin.

## Komutlar

```bash
agent-hopper configure          # bu klasörü sorularla kur (init de aynı)
agent-hopper configure --defaults  # soru sormadan önerilen ayarlarla
agent-hopper config show        # kurulumun özeti
agent-hopper config check       # kurulumu doğrula (model, effort, eşikler)
agent-hopper run "görev"        # resepsiyonist rolü seçer; kota devri dahil
agent-hopper run --role lead "görev"                                # resepsiyonisti atla
agent-hopper run --no-review "görev"                                # kritiği atla
agent-hopper run --from-handoff .agent-hopper/handoffs/<dosya>.md   # devredilen işi sürdür
agent-hopper run --no-handover "görev"                              # sadece asıl agent
agent-hopper run --role simple --access read-only "görev"
agent-hopper run --provider codex --model gpt-6-luna "görev"
agent-hopper run --resume <session_id> "devam et"
agent-hopper providers          # yüklü plugin'ler
agent-hopper quota              # kotalar ekranda kalır ve kendini günceller (Ctrl-C ile çık)
agent-hopper quota --once       # bir kere yaz ve çık
agent-hopper quota codex --json # makine tarafından okunur çıktı (bir kere)
```

Kota okuma ücretsizdir (model çağrılmaz). `--allow-spend`, ücretsiz yöntem çalışmazsa küçük bir
model çağrısına izin verir.

## Yedekler: kota dolunca kim devralır

Her rol için istediğin kadar yedek yazabilirsin; kotası olan ilk agent işi alır.

```toml
[roles.lead]
provider = "codex"
model = "gpt-6.3-astra"
fallbacks = [
  { provider = "claude", model = "opus", effort = "high" },
  { provider = "antigravity", model = "gemini-4-hydrogen-xhigh" },
]
```

- **Kota doluyken:** Her yeni iş önce asıl agent'a bakar; doluysa sıradaki yedeğe gider.
- **Kota açılınca:** Bir sonraki iş yine asıl agent'tan başlar. Yedekte süren iş yarıda kesilmez.
- **İş sırasında kota biterse:** agent durdurulur, bir devir notu yazdırılır ve iş notla birlikte
  yedeğe geçer.
- **Devam etmek:** İşi en son hangi agent yaptıysa onun oturumu sürer; o çalışamıyorsa yeni
  agent'a önceki işi kimin yaptığı ve önce dosyalara bakması söylenir.

## Kaldığın yerden devam: `agent-hopper -c`

agent-hopper'ı kapatıp sonra aynı klasörde `agent-hopper -c` dersen konuşma, her rolün son agent
oturumu ve yarıda kesilen işler geri gelir. Kesilen agent'lar kendi oturumlarında devam eder ve
yapılanı kontrol edip bitirmeleri söylenir. Bilgiler projenin `.agent-hopper/` klasöründe tutulur
(git'e koyma).

## Canlı durum satırı

agent-hopper Claude Code ya da Codex'i açtığında, o CLI'ın kendi durum satırında ekip, bütün
sağlayıcıların kotası (yeşil, sarı, kırmızı) ve çalışan işler son adımlarıyla görünür. Sadece o
oturum için verilir, ayar dosyaların değişmez. Kapatmak için: `agent-hopper --no-status`.

`NO_COLOR=1` renkleri kapatır, `FORCE_COLOR=1` pipe'ta da renk kullanır, `AGENT_HOPPER_ASCII=1`
emoji yerine düz ASCII kullanır.

## Kullanım koşulları

agent-hopper her sağlayıcının resmi, değiştirilmemiş CLI'ını kendi bilgisayarında, kendi hesabınla
girişli olarak çalıştırır; tıpkı senin elle çalıştıracağın gibi. Giriş bilgilerini ya da token'ları
okumaz, saklamaz, paylaşmaz. Bir proxy ya da API değildir: aboneliğinden başkalarına hizmet veremez.

Nasıl kullandığına sağlayıcının koşulları yine de uygulanır: sıradan, bireysel kullanımı varsayan
kullanım limitleri ve otomatik kullanım kuralları dahil. Kullandığın planların koşullarını oku, ör.
[Claude Code'un yasal ve uyumluluk sayfası](https://code.claude.com/docs/en/legal-and-compliance) ve
[OpenAI'ın kullanım koşulları](https://openai.com/policies/row-terms-of-use/). agent-hopper bağımsız
bir projedir; hiçbir sağlayıcı tarafından yapılmamış ya da onaylanmamıştır.

## Güvenlik

Ayrıca bkz. [SECURITY.md](SECURITY.md). Agent'lar verdiğin yetkiyle çalışır (`read-only`, `workspace-write` ya da `full`). `full` ile
Claude Code `--dangerously-skip-permissions` ile, Codex de sandbox dışında çalışır: bilgisayarında
sormadan her komutu çalıştırabilirler. Bunu sadece bunu istediğin projelerde kullan.

## Geliştirme

```bash
git clone https://github.com/ersankavaf/agent-hopper && cd agent-hopper
PYTHONPATH=src python3 -m unittest discover -s tests -t .   # testler (ağ yok, model çağrısı yok)
uvx ruff check src tests                                     # lint
uv tool install -e .                                         # checkout'unu `agent-hopper` olarak kullan
```

Katkı için [CONTRIBUTING.md](CONTRIBUTING.md), kodun düzeni için [AGENTS.md](AGENTS.md), yeni sağlayıcı eklemek için
[docs/PLUGINS.md](docs/PLUGINS.md), tasarım ve araştırma notları için
[docs/DESIGN.md](docs/DESIGN.md).

## Lisans

[MIT](LICENSE)
