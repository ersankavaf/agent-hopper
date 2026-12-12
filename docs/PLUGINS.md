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

## Yol haritası: sözleşmeye eklenecekler

| Metot | Ne için |
|---|---|
| `run(task, model, effort, workdir)` | Bir agent'ı headless çalıştırmak, olay akışı döndürmek |
| `quota_from_event(event)` | Çalışırken akan olaylardan kotayı ücretsiz güncellemek |
| `resume(handoff)` | Devir paketinden işe devam etmek |
