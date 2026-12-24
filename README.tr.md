<div align="center">

# 🐇 agent-hopper

**Zaten ödediğin AI abonelikleri, tek bir ekip olarak.**

Claude Code, Codex CLI ve diğerleri birer rol alır, paralel ve kendi başlarına düşünür,<br>
sana bir şey gelmeden önce birbirlerinin işini kontrol eder.

[![test](https://github.com/ersankavaf/agent-hopper/actions/workflows/test.yml/badge.svg)](https://github.com/ersankavaf/agent-hopper/actions/workflows/test.yml)
[![release](https://img.shields.io/github/v/release/ersankavaf/agent-hopper?color=blue)](https://github.com/ersankavaf/agent-hopper/releases/latest)
![platforms](https://img.shields.io/badge/platform-Linux%20%7C%20macOS-lightgrey)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

[English](README.md) · **Türkçe**

</div>

## ⚡ Kurulum

Linux ya da macOS. Python, `sudo` ya da API key gerekmez.

```bash
curl -fsSL https://raw.githubusercontent.com/ersankavaf/agent-hopper/main/install.sh | sh
```

Sonra proje klasöründe ekibini seç (Enter önerileri kabul eder):

```bash
agent-hopper configure
```

Ve konuşmaya başla:

```bash
agent-hopper
```

<details>
<summary><b>Henüz AI CLI'ın yok mu?</b> Önce Claude Code ve Codex CLI'ı kur</summary>

agent-hopper resmi CLI'ları **senin kendi** hesabın ve planınla çalıştırır.

```bash
curl -fsSL https://claude.ai/install.sh | bash
```

```bash
curl -fsSL https://chatgpt.com/codex/install.sh | sh
```

Sonra `claude` ve `codex`'i birer kez çalıştırıp giriş yap. Temiz bir Ubuntu'da önce
`sudo apt install -y curl`. Kaynak: [Claude Code](https://code.claude.com/docs/en/setup) ve
[Codex CLI](https://github.com/openai/codex).

</details>

<details>
<summary><b>Diğer kurulum yolları</b>: wget, sabit bir sürüm, uv ya da pipx, güncelleme, kaldırma</summary>

`curl` yoksa aynısı `wget` ile:

```bash
wget -qO- https://raw.githubusercontent.com/ersankavaf/agent-hopper/main/install.sh | sh
```

Bir sürümde kalmak için:

```bash
curl -fsSL https://raw.githubusercontent.com/ersankavaf/agent-hopper/main/install.sh | AGENT_HOPPER_VERSION=0.2.0 sh
```

Python 3.11+ varsa, Python aracı olarak:

```bash
uv tool install git+https://github.com/ersankavaf/agent-hopper
```

- **Güncelleme:** kurulum satırını tekrar çalıştır. Kurulu sürümü `agent-hopper --version`, neyin
  değiştiğini [CHANGELOG.md](CHANGELOG.md) gösterir.
- **Ne kurar:** bilgisayarına uygun hazır agent-hopper'ı (kendi Python'u içinde), sürümün
  SHA256SUMS'ıyla doğrulayıp `~/.local/share/agent-hopper` içine; komut `~/.local/bin` içinde.
- **Kaldırma:** o iki yolu sil.

</details>

## 🤝 Nasıl çalışır

Tek bir **lead**'le konuşursun. Arkasında farklı şirketlerden iki model vardır:

```mermaid
flowchart LR
    you(["🧑 Sen"]) -->|tek mesaj| opus["🧠 Claude Opus<br/><i>lead</i>"]
    you -->|aynı mesaj| astra["🤝 GPT Astra<br/><i>partner</i>"]
    opus -->|kendi önerisi| review{{"🔍 birbirinin önerisini<br/>okur ve eleştirir"}}
    astra -->|kendi önerisi| review
    review --> answer(["💬 tek ortak cevap<br/>+ alternatifler"])
    answer --> work["🛠️ işi Opus yapar"]
    work --> check["✅ sonucu Astra kontrol eder<br/>testler · çıktılar · metrikler"]
    check --> you
```

1. **Önce bağımsız:** ikisi de isteğini kendi başına, paralel ve birbirini görmeden araştırır.
2. **Çapraz kontrol:** her biri diğerinin önerisini okur ve eleştirir.
3. **Tek cevap:** önerdikleri yolu, alternatifleri ve hâlâ ayrıldıkları yeri alırsın.
4. **İş, sonra doğrulama:** biri işi yapar, diğeri gerçek sonucu kontrol eder.

## ✨ Neden agent-hopper

|  |  |
| --- | --- |
| 🎭 **Her agent, her rol** | Her rolün sağlayıcısını, modelini ve effort'unu tek bir dosyada seç ya da `configure` sorsun. |
| 🔀 **Bir değil, iki görüş** | Farklı şirketlerin modelleri farklı hatalar yapar, o yüzden birbirlerininkini yakalar. |
| 🔋 **Kotada takılmaz** | Bir abonelik bitmek üzereyken iş bağlamıyla birlikte devam eder, sonra geri döner. |
| 🔐 **Kendi CLI'ların, kendi girişlerin** | Her agent sağlayıcının değiştirilmemiş kendi CLI'ıdır. agent-hopper giriş bilgilerine dokunmaz. |

## 🧩 Desteklenen CLI'lar

| CLI | Konuştuğun lead olarak | Partner, yedek ya da ekip üyesi olarak |
| --- | :---: | :---: |
| **Claude Code** (`claude`) | ✅ | ✅ |
| **OpenAI Codex CLI** (`codex`) | ✅ | ✅ |
| **Qwen Code** (`qwen`) | agent-hopper'ın sohbetinde | ✅ |
| **Google Antigravity CLI** (`agy`) | agent-hopper'ın sohbetinde | ✅ |
| **Meta Muse Code** (`muse`) | agent-hopper'ın sohbetinde | ✅ |

Yenileri [plugin](docs/PLUGINS.md) olarak eklenebilir.

## 💬 Günlük kullanım

| Yaz | Ne olur |
| --- | --- |
| `agent-hopper` | Lead'in kendi CLI'ı açılır (ör. Claude Code). Her mesajın partnere de gider. |
| `solo: ...` | Bu mesaj sadece lead'de kalır: daha hızlı ve ucuz. |
| `agent-hopper -c` | Kaldığın yerden, iki üyenin oturumlarıyla devam. |
| `agent-hopper configure` | Ekibi değiştir. Seçerken her aboneliğin kotasını gösterir. |
| `agent-hopper quota` | Bütün aboneliklerin canlı kotası. |

## 📖 Ayrıntılar

<details>
<summary><b>Lead çifti, adım adım</b></summary>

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

`agent-hopper` lead'in **kendi CLI'ını** (Opus için Claude Code) bütün arayüzüyle açar, partner
arka planda çalışır:

- **Mesajların partnere de gider.** Claude Code'un mesaj kancası (UserPromptSubmit) her mesajı
  Opus görmeden önce partnere verir, böylece ikisi aynı anda araştırmaya başlar.
- **Opus partnerle araçlarla konuşur:** `partner_proposal` partnerin bağımsız önerisini okur,
  `partner_discuss` kendi önerisini ve eleştirisini gönderip cevabı alır, `partner_check` sonucu
  partnere kendisi kontrol ettirir (çıktılar, testler, metrikler).
- **`solo:`** ile başlayan mesaj sadece Opus'ta kalır. Claude Code'un durma kancası (Stop) Opus'un
  cevaplarını kaydeder, partner kaçırdıklarını sonra okur.
- **Kota:**
  - Partnerin kotası biterse Opus tek başına devam eder; partnerin `partner_fallbacks`'ı varsa
    kotası olan ilk yedek yerine geçer.
  - Opus'un kotası biterse Claude Code durur; `agent-hopper -c` bu sefer **partnerin CLI'ını**
    (Codex) lead olarak, partnerken kullandığı oturumla açar, yani bütün tartışmayı bilir.
  - Opus'un kotası geri gelince `agent-hopper -c` yine Opus'u açar, arada olanların özetiyle.
- Codex de kendi kancalarıyla çalışır. Kancalar sadece o oturum için verildiğinden Codex, kanca
  güveni atlandı diye uyarır.

</details>

<details>
<summary><b>Aynı çift agent-hopper'ın kendi sohbetinde</b> (<code>agent-hopper chat</code>)</summary>

Her mesajın iki modele aynı anda gider:

1. **Önce kendi başlarına:** ikisi paralel araştırır ve kendi önerisini yazar; dosya değiştirmez,
   birbirinin önerisini görmez.
2. **Sonra birbirinin önerisine bakarlar:** nerede daha iyi, nerede yanlış söyler ve kendi
   önerisini günceller.
3. **Ortak cevap:** önerilen yol, alternatifler ve hâlâ farklı düşünüyorlarsa iki görüş. Karar
   vermen gereken bir şey varsa sorarlar.
4. **İş:** sadece iş istediysen, ikisi anlaştıysa ve seçmen gereken bir şey kalmadıysa. Başkan işi
   yapar ve kanıtla raporlar (komutlar ve çıktıları, dosyalar, riskli yerler). Partner **sonucu**
   inceler: çıktı dosyaları, videolar, metrikler, test sonuçları; kodu sadece önemli yerlerde.
5. **Sonuçları ikisi de yorumlar:** her biri testleri çalıştırır, videoyu izler ya da metrikleri
   kendisi hesaplar; ne gösterdiğini ve sırada ne olduğunu yazar.

Basit bir soru 2. ve 3. adımları atlar. Birinin kotası biterse diğeri tek başına devam eder,
geri gelen kaçırdıklarının özetini alır. `/solo <mesaj>` sadece başkana gider, `/details` son
tartışmanın tamamını gösterir, `/clear` baştan başlatır, `agent-hopper chat -c` devam eder. Her
şey `.agent-hopper/logs/` altına da yazılır.

</details>

<details>
<summary><b>Ekip düzeni</b>: resepsiyonist ile lead, orta ve basit agent'lar</summary>

[examples/team.toml](examples/team.toml): ucuz Claude resepsiyonist, GPT Astra lead (staff
engineer ve araştırmacı), Claude Opus orta seviye (yazılımcı), ffmpeg gibi basit işler için ucuz
Claude; her rolün yedekleri ve lead için Opus kritiği.

`agent-hopper` resepsiyonistin kendi CLI'ını (Claude Code, Codex ya da Qwen Code) açar. Sohbete
kendisi cevap verir, işi `dispatch` aracıyla doğru role verir; takip soruları aynı agent'ın
oturumunda devam eder. Kendisi hiçbir dosyayı değiştirmez.

```
$ agent-hopper
» receptionist: claude haiku effort=low in Claude Code; team tools: dispatch, quota
> test.mp4 videosunu 320x180'e küçültüp small.mp4 olarak kaydet
  ⏺ agent_hopper - dispatch (role: "simple", task: "Resize the video file test.mp4 ...")
  test.mp4 videosunu 320x180'e küçülttüm ve small.mp4 olarak kaydettim. ...
```

</details>

<details>
<summary><b>Yedekler</b>: kota bitince kim devralır</summary>

Her rol yedek listesi alabilir; sağlayıcısının kotası olan ilk yedek işi alır.

```toml
[roles.lead]
provider = "codex"
model = "gpt-6.3-astra"
fallbacks = [
  { provider = "claude", model = "opus", effort = "high" },
  { provider = "antigravity", model = "gemini-4-hydrogen-xhigh" },
]
```

- **Kota bitince:** her yeni iş önce asıl agent'a bakar, bitmişse sıradaki yedeğe geçer.
- **Kota gelince:** bir sonraki iş yine asıl agent'tan başlar; süren iş olduğu yerde biter.
- **İş sırasında biterse:** agent bir devir notu yazar, iş notla birlikte devam eder.
- **Takip soruları** işi en son yapan agent'ın oturumunda devam eder.

</details>

<details>
<summary><b>Bütün komutlar</b></summary>

```bash
agent-hopper configure          # bu klasörü sorularla kur (init de aynı)
agent-hopper configure --defaults  # soru sormadan önerilen ayarlarla
agent-hopper config show        # kurulumun özeti
agent-hopper config check       # kurulumu doğrula (model, effort, eşikler)
agent-hopper run "görev"        # tek görev, ekransız; kota devri dahil
agent-hopper run --role lead "görev"                                # resepsiyonisti atla
agent-hopper run --no-review "görev"                                # kritiği atla
agent-hopper run --from-handoff .agent-hopper/handoffs/<dosya>.md   # devredilen işi sürdür
agent-hopper run --provider codex --model gpt-6-luna "görev"
agent-hopper providers          # yüklü plugin'ler
agent-hopper quota              # canlı kota (Ctrl-C ile çık)
agent-hopper quota --once       # bir kere yaz ve çık
agent-hopper quota codex --json # makine tarafından okunur
```

```
PROVIDER  WINDOW      USED              RESETS
claude    5h session  9%    #.........  12:20 (in 4h 01m)
          weekly      41%   ####......  Dec 13 16:00 (in 1d 7h)
codex     5h          100%  ##########  12:01 (in 3h 42m)         BLOCKED
          weekly      16%   ##........  Dec 19 07:01 (in 6d 22h)
```

Kota okumak ücretsizdir: hiçbir model çağrılmaz.

</details>

<details>
<summary><b>Canlı durum satırı ve görünüm</b></summary>

agent-hopper Claude Code ya da Codex'i açtığında, onların kendi durum satırında ekip, bütün
sağlayıcıların kotası ve çalışan işler görünür:

```
🐇 agent-hopper  💁 haiku  🧠 gpt-6.3-astra  👷 opus  ⚡ haiku
📊  claude 5h 39% wk 56%  codex 5h 13% wk 18%  agy wk 19%
⏳ 🧠 lead · codex gpt-6.3-astra (high) · 3m12s · 🤝 delegate → simple: Make clip.mp4…
```

Sadece o oturum için verilir, ayar dosyaların değişmez. Kapatmak için `agent-hopper --no-status`.
`NO_COLOR=1` renkleri kapatır, `AGENT_HOPPER_ASCII=1` emoji yerine düz ASCII kullanır. Sonra
devam etmek (`agent-hopper -c`) konuşmayı, her rolün oturumunu ve yarıda kalan işleri geri getirir;
bilgiler projenin `.agent-hopper/` klasöründe durur.

</details>

<details>
<summary><b>Kullanım koşulları ve güvenlik</b></summary>

agent-hopper her sağlayıcının resmi, değiştirilmemiş CLI'ını kendi bilgisayarında, kendi hesabınla
girişli olarak çalıştırır; tıpkı senin elle çalıştıracağın gibi. Giriş bilgilerini ya da
token'ları okumaz, saklamaz, paylaşmaz. Bir proxy ya da API değildir: aboneliğinden başkalarına
hizmet veremez. Sağlayıcının koşulları yine de geçerlidir: sıradan, bireysel kullanımı varsayan
limitler ve otomatik kullanım kuralları dahil; ör.
[Claude Code'un yasal ve uyumluluk sayfası](https://code.claude.com/docs/en/legal-and-compliance) ve
[OpenAI'ın kullanım koşulları](https://openai.com/policies/row-terms-of-use/). agent-hopper bağımsız
bir projedir; hiçbir sağlayıcı tarafından yapılmamış ya da onaylanmamıştır.

Agent'lar verdiğin yetkiyle çalışır: `read-only`, `workspace-write` ya da `full`. `full` ile
Claude Code `--dangerously-skip-permissions` ile, Codex de sandbox dışında çalışır, yani sormadan
her komutu çalıştırabilirler. Bunu sadece istediğin projelerde kullan. Bkz.
[SECURITY.md](SECURITY.md).

</details>

## 🛠️ Katkı

Hata bildirimleri, sağlayıcı plugin'leri ve düzeltmeler hoş karşılanır: bkz.
[CONTRIBUTING.md](CONTRIBUTING.md).

```bash
git clone https://github.com/ersankavaf/agent-hopper && cd agent-hopper
```

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -t .
```

Kodun düzeni [AGENTS.md](AGENTS.md)'de (kod yazan agent'lar için de, insanlar için de), yeni
sağlayıcı eklemek [docs/PLUGINS.md](docs/PLUGINS.md)'de, tasarım notları
[docs/DESIGN.md](docs/DESIGN.md)'de.

<div align="center">

**[MIT](LICENSE)** · birden fazla AI aboneliğine para verenler için yapıldı

</div>
