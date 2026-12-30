# Yeni sağlayıcı (provider) eklemek

Her AI servisi bir **provider plugin**'idir. Claude ve Codex de dahil tüm
sağlayıcılar aynı yoldan yüklenir; yeni bir sağlayıcı eklemek için agent-hopper'ın
koduna dokunmak gerekmez.

## 1. Provider sınıfını yaz

```python
# my_provider/__init__.py
from agent_hopper.providers.base import Provider
from agent_hopper.quota import FIVE_HOUR, WEEKLY, QuotaReport, QuotaWindow


class GeminiProvider(Provider):
    name = "gemini"              # config ve komut satırında kullanılan kısa ad
    display_name = "Gemini CLI"
    executable = "gemini"        # is_installed() bunu PATH'te arar

    def read_quota(self, *, allow_spend: bool = False) -> QuotaReport:
        res = self.runner(["gemini", "...kota komutu..."], timeout=30)
        if res.returncode != 0:
            return QuotaReport(self.name, error=res.stderr.strip())
        return QuotaReport(
            self.name,
            windows=[QuotaWindow(FIVE_HOUR, "5h", used=0.12)],  # used: 0.0–1.0
            source="gemini ...",
        )
```

## 2. Entry point olarak kaydet

```toml
# pyproject.toml
[project.entry-points."agent_hopper.providers"]
gemini = "my_provider:GeminiProvider"
```

Paketi agent-hopper'ın kurulu olduğu ortama kur (`pip install -e .`).
`agent-hopper providers` artık `gemini`'yi listeler, `agent-hopper quota gemini` çalışır.

## Kurallar

- **Resmi CLI, kullanıcının kendi girişi.** Token okuma, proxy, belgelenmemiş
  uç nokta yok.
- **`read_quota` hata fırlatmaz.** Beklenen hatalarda (CLI yok, giriş yapılmamış,
  çıktı değişmiş) `error` alanı dolu bir `QuotaReport` döndür.
- **Önce ücretsiz yöntem.** Kota harcayan bir yöntem (ör. tek kelimelik model
  çağrısı) yalnızca `allow_spend=True` iken ve ücretsizler başarısız olunca.
- **Normalize et.** `used` her zaman 0.0–1.0 kesir; `resets_at` timezone'lu
  `datetime` (`quota.from_epoch` saniye ya da milisaniye kabul eder).
- **Ortak pencere id'leri:** Aynı anlamdaki pencereler için `FIVE_HOUR` ve
  `WEEKLY` kullan ki "haftalıkta %95'te devret" gibi kurallar her sağlayıcıda
  çalışsın. Sağlayıcıya özel pencereler başka id alabilir (ör. `weekly_opus_only`).
- **Subprocess'i `self.runner` ile çağır.** Testlerde sahte çıktı verilebilsin.

## Sürüm uyumluluğu

`Provider.api_version` plugin'in yazıldığı sözleşme sürümüdür. Sözleşme
**yeni isteğe bağlı metotlar eklenerek** büyür (varsayılan davranışla), böylece
eski plugin'ler çalışmaya devam eder. Kıran bir değişiklikte `API_VERSION`
artar; daha yeni bir sürüm isteyen plugin net bir hata mesajıyla atlanır.
Bozuk bir plugin uyarı verip atlanır, diğerlerini durdurmaz.

## İsteğe bağlı metotlar (kurulum sihirbazı ve doğrulama için)

Hepsinin güvenli bir varsayılanı var; yazmazsan plugin yine çalışır, sadece
sihirbaz model önermez ve her model adı kabul edilir.

| Metot | Ne için | Varsayılan |
|---|---|---|
| `list_models()` | Seçilebilecek modeller (`ModelInfo`: id, açıklama, effort seviyeleri), en iyi önce | `None`: bilinmiyor |
| `recommend(tier)` | Bir rol için önerilen model/effort (`"lead"`, `"mid"`, `"simple"`, `"receptionist"`) | `None`: CLI varsayılanı |
| `check_agent(model, effort)` | Config'teki model/effort çiftini doğrular | `list_models()`'a göre: bilinmeyen model uyarı, desteklenmeyen effort hata |

Model listesi CLI'dan canlı okunabiliyorsa oradan oku (Codex `codex debug models`
ile yapıyor); okunamıyorsa statik liste ver (Claude bunu yapıyor).

## Agent çalıştırmak: `run(request)`

`run`, bir agent'ı headless başlatır ve olay akışı döndürür. Plugin sadece iki
şey yazar: CLI komutunu kuran bir fonksiyon ve CLI'ın her JSON satırını ortak
olaylara çeviren bir parser. Süreç yönetimini (akış, timeout, iptal) ortak
`JsonlAgentRun` yapar.

```python
from agent_hopper.run import JsonlAgentRun, RunRequest, RunState, AgentEvent, MESSAGE, SESSION

def build_command(req: RunRequest) -> list[str]:
    return ["gemini", "--json", "--model", req.model or "default", req.prompt]

def parse_line(event: dict, state: RunState) -> list[AgentEvent]:
    if event.get("type") == "text":
        state.result.final_text = event["text"]
        return [AgentEvent(MESSAGE, event["text"])]
    if event.get("type") == "done":
        state.finished = True
        state.result.ok = True
    return []

class GeminiProvider(Provider):
    ...
    def run(self, request):
        return JsonlAgentRun(self.name, build_command(request), parse_line,
                             cwd=request.workdir, timeout=request.timeout)
```

**`RunRequest`**: `prompt`, `workdir`, `model`, `effort`, `access`, `resume`
(sağlayıcının oturum id'si), `system_prompt`, `timeout`, `mcp_servers`.

`mcp_servers`, agent'ın o çalıştırmada kullanabileceği stdio MCP sunucularıdır
(`McpServer`: name, command, args, env, tools, tool_timeout_s). Lead'in `delegate`
aracı bu yoldan gelir. Plugin bunları CLI'ının MCP ayarına çevirmeli, izin
listesi kullanıyorsa `tools`'u listeye eklemeli ve araç zaman aşımını
`tool_timeout_s`'e çıkarmalı ve sınıfta `supports_mcp = True` demeli (varsayılan
`False`). CLI'ın çalıştırma başına MCP bayrağı yoksa geçici bir ayar dosyasıyla
da çözülebilir: `JsonlAgentRun(on_start=..., on_finish=...)` kancaları süreçten önce
kurmayı ve sonra (hata ya da iptal olsa bile) geri almayı sağlar; Antigravity
plugin'i böyle yapıyor. Hiçbiri yoksa lead rolünde delege edemez; `run` bunu
bildirir, başka her şey çalışır.

**Olay türleri** (her sağlayıcı için aynı): `session`, `message`, `tool_call`,
`tool_result`, `quota`, `error`, `other`. Orijinal satır `raw`'da saklanır.

**`RunResult`** (akış bitince `run.result`): `ok`, `final_text`, `session_id`,
`quota_exhausted`, `error`, `usage`, `quota`, `exit_code`, `duration_s`.

`count_tokens(usage)`, `usage`'ı `input` / `cached` / `output` sayılarına çevirir (`agent-hopper stats`
için). CLI'ınız `input_tokens`, `cache_read_input_tokens`, `output_tokens` dışında adlar kullanıyorsa ya da
önbelleği `input_tokens` içinde sayıyorsa bunu yeniden tanımlayın.

**Kurallar:**
- **`access` en sıkı bayraklarla uygulanmalı**: `read-only` (sadece okuma),
  `workspace-write` (çalışma klasörüne yazma), `full` (her şey). İzin verilmeyen
  her şey reddedilmeli; headless agent kullanıcıya soru soramaz.
- Kota bitince `result.quota_exhausted = True` yap. Devir buna bakarak tetiklenir.
- Akışta kota bilgisi varsa `state.saw_quota(report)` çağır; böylece kota
  ücretsiz güncellenir.
- Parser CLI'ın kendi "bitti" olayını görünce `state.finished = True` yapmalı;
  yoksa süreç çıkış koduna göre hata sayılır.

## Resepsiyonist arayüzü: `interactive_command(...)`

`agent-hopper` (komutsuz) resepsiyonistin kendi CLI'ını açar. Bunun için plugin, CLI'ı
etkileşimli modda, verilen `instructions` sistem prompt'una eklenmiş ve `mcp_servers`
yüklenmiş olarak başlatan komutu (`InteractiveCommand(argv, env)`) döndürür. CLI ikisini
birden alamıyorsa `None` döner (varsayılan) ve agent-hopper kendi sohbetini açar.
Resepsiyonist dosya değiştirmemeli: CLI'ın izin/sandbox ayarlarıyla kısıtla.

### Canlı durum satırı: `status_line` ve `status`

CLI kendi arayüzünde, sohbete girmeyen bir durum satırı gösterebiliyorsa, plugin bunu
`status_line` sınıf özelliğiyle bildirir:

- `"command"`: CLI, bir shell komutunun çıktısını status line olarak gösteriyor (Claude Code).
  `status.command` bu komuttur (`agent-hopper statusline ...`).
- `"mcp"`: CLI, satırı bir MCP sunucusundan okuyor (Codex). `status.mcp_server` ve
  `status.mcp_tool`, resepsiyonist sunucusunun adı ve onun `statusline` aracıdır. Sunucu
  satırı `ui://agent-hopper/status` kaynağı olarak verir.
- `None` (varsayılan): CLI bunu desteklemiyor.

`interactive_command(..., status=StatusLine(...))`, `status` verildiğinde ayarı sadece o
oturum için ekler; kullanıcının ayar dosyalarını değiştirmez.

## Yol haritası: sözleşmeye eklenecekler

| Metot | Ne için |
|---|---|
| `resume(handoff)` | Başka bir sağlayıcının devir paketinden işe devam etmek |
