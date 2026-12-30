# agent-hopper — Tasarım taslağı

> Durum: erken aşama. Çalışanlar: sağlayıcı plugin sistemi, `quota` komutu,
> kurulum dosyası (`init`, `config`), agent'ı headless çalıştırma (`run`), kota
> eşiğinde otomatik devir, resepsiyonist yönlendirmesi, lead'in delege etmesi,
> aktör–kritik döngüsü. Vizyondaki ana parçaların hepsi var; sıradakiler sağlamlaştırma.

## Amaç

Kullanıcının **zaten ödediği abonelikleri** (ör. Claude Pro, ChatGPT Plus) API key
kullanmadan, resmi CLI'lar (`claude`, `codex`, …) üzerinden birlikte çalıştırmak:

- Pahalı/zeki model düşünür, tasarlar, yönetir.
- Ucuz modeller basit ve orta düzey işleri yapar.
- Bir sağlayıcının kotası bitmeden iş, diğer sağlayıcıya kayıpsız devredilir.

## Kurulum (kullanıcının baştan seçtikleri)

1. **Sağlayıcılar:** Aboneliği olan araçlar (ör. Claude + Codex).
2. **Seviyeler:** Her seviye için sağlayıcı, model ve effort seviyesi.

   | Seviye | Görev | Örnek |
   |---|---|---|
   | Resepsiyonist | Kullanıcıyla konuşur, işi doğru seviyeye yönlendirir | ucuz, hızlı model |
   | Lead | Problemi bulur, tasarlar, işi böler, gerekirse kod yazar, sonuçları yorumlar | en güçlü model, yüksek effort |
   | Orta | Orta zorlukta alt işler | orta model |
   | Basit | Mekanik işler (küçük kod, script, ffmpeg komutu vb.) | en ucuz model |

3. **Aktör–kritik:** Her seviye için isteğe bağlı (lead, orta, basit).
4. **Devir kuralları:** Kota eşikleri (ör. "%5'te toparla", "%3'te bırak") ve
   her seviye için yedek sağlayıcı.

### Kurulum dosyası (`agent-hopper.toml`)

Bu seçimlerin hepsi tek bir TOML dosyasında durur. Arama sırası: `--config`,
`$AGENT_HOPPER_CONFIG`, `./agent-hopper.toml` (proje), `~/.config/agent-hopper/config.toml`
(kullanıcı).

```toml
[providers.claude]
enabled = true

[handover]
wrap_up_remaining = "5%"     # bu kadar kalınca toparlamaya başla
switch_remaining = "3%"      # bu kadar kalınca yedeğe devret
windows = ["five_hour", "weekly"]

[roles.lead]
provider = "claude"
model = "opus"
effort = "high"
fallbacks = [{ provider = "codex", model = "gpt-6.3-astra", effort = "high" }]
critic = { provider = "codex", model = "gpt-6.3-astra", effort = "high" }
critic_rounds = 2
```

- Roller: `receptionist`, `lead` (zorunlu), `mid`, `simple`. Kritik sadece
  lead/mid/simple'da.
- **Rol başına erişim:** `[roles.<ad>] access = "read-only" | "workspace-write" | "full"`
  (lead/mid/simple). Kuralı `config.effective_access`: rolün kendi `access`'i
  seviyesini belirler; olmayan roller çalıştırmanın `--access`'ini (varsayılan
  `workspace-write`) kullanır; komut satırında verilen `--access` ayrıca bir
  **üst sınırdır**, hiçbir rol onu aşamaz (`--access read-only` = hiçbir şey
  yazılmaz). Resepsiyonist, kritikler ve devir notu her zaman salt okunur.
  Delege edilen alt işler de kendi rollerinin seviyesini alır; lead'e her rolün
  ne yapabildiği (örn. "shell komutu çalıştırabilir") söylenir. `full` için
  `config check` uyarı verir. Örnek: ffmpeg için sadece `simple` rolüne `full`.
- Eşikler **kalan** kota olarak yazılır ("%5 kala"), çünkü kullanıcı öyle düşünüyor.
- `fallbacks` sıralıdır ve sayısı sınırsızdır: kotası olan ilk aday seçilir. Her iş
  listenin başından başlar, yani asıl agent'ın kotası açılınca sonraki iş ona döner.
- İki aşamalı kontrol: `parse` dosyanın şeklini (yazım hataları, bilinmeyen
  anahtarlar), `validate` içeriğini kontrol eder. İçerik kontrolünü plugin'ler
  yapar (`check_agent`): desteklenmeyen effort hata, bilinmeyen model uyarı
  (listeler eskiyebilir; son sözü CLI söyler).
- Uyarılar: yedeği olmayan rol (devredemez), primary ile aynı sağlayıcıdaki
  yedek (aynı kotayı paylaşır), aktörle aynı sağlayıcıdaki kritik.
- `agent-hopper configure` (eski adıyla `init`) önce düzeni sorar: lead çifti (önerilen) ya da
  ekip. Seçenekler numaralıdır; modeller plugin'lerden canlı listelenir, listede olmayan bir model
  adı da yazılabilir. Kendi CLI'ında lead olabilen sağlayıcılar (Claude Code, Codex) öne gelir.
  Klasörde bir `agent-hopper.toml` varsa değerleri varsayılan olur; özet gösterilir, onaydan sonra
  yazılır ve eski dosya `.bak` olarak kalır. `--defaults` soru sormadan üretir.

## Akış

```
Kullanıcı ──▶ Resepsiyonist ──▶ Lead / Orta / Basit
                                  │
                         Lead işi böler, alt işleri
                         doğrudan Orta / Basit'e verir
                         (resepsiyoniste geri dönmeden)
```

- Resepsiyonist sadece **kullanıcıdan gelen** işi yönlendirir.
- Agent'lar arası iş ataması doğrudan yapılır; işi bölen agent, alt işin
  hangi seviyeye gideceğine kendisi karar verir.

## Resepsiyonist kendi CLI'ında (`agent-hopper`) — uygulandı

`reception.py`. Kendi terminal arayüzümüzü yazmak yerine resepsiyonistin sağlayıcısının
etkileşimli CLI'ı açılır (`os.execvp`, terminal tamamen ona geçer):

- `Provider.interactive_command(instructions, mcp_servers, model, effort, status)` isteğe bağlı
  sözleşme metodu. Claude: `--append-system-prompt`, `--mcp-config`, `--allowedTools`
  (bizim araçlar), `--disallowedTools Edit Write NotebookEdit Bash`. Codex:
  `-c developer_instructions=...`, `-c mcp_servers.*`, `--sandbox read-only`. Qwen:
  `--append-system-prompt`, `--mcp-config`, `--allowed-tools`. Antigravity ve Muse'da
  talimat bayrağı yok → `None` → agent-hopper'ın kendi sohbeti (`chat.py`).
- `agent-hopper mcp-receptionist` sunucusu oturum boyunca yaşar: `dispatch(role, task,
  continue)` işi `orchestrator.run_role` ile çalıştırır (delege, erişim, devir, kritik),
  ilerlemeyi `notifications/progress` olarak gönderir ve log'a yazar; rol oturumlarını
  hatırladığı için `continue: true` aynı agent'ı sürdürür. `quota()` kotaları verir.
- MCP araç zaman aşımı 6 saat (uzun lead işleri için).
- Ortak MCP döngüsü `mcpserver.py`'de; `delegate` sunucusu da onu kullanır.

Gerçek deneme: Claude Code içindeki Haiku resepsiyonist, ffmpeg işini `dispatch` ile
`simple`'a (Antigravity) verdi ve sonucu özetledi; komutsuz `agent-hopper` gerçek Claude
Code arayüzünü açtı.

## Etkileşimli sohbet (`agent-hopper chat`) — uygulandı

`chat.py`. agent-hopper'ın kendi basit sohbeti; resepsiyonistin CLI'ı talimat ve MCP
alamıyorsa varsayılan olarak bu açılır.

- Her mesaj resepsiyoniste gider (salt okunur). Resepsiyonist JSON ile karar verir:
  `{"action": "reply", "text": ...}` (kendisi cevap verir) ya da
  `{"action": "route", "role": ..., "task": ..., "continue": bool}`. `task` kendi kendine
  yeterli yazılır, çünkü agent sohbeti görmez. JSON yerine düz metin gelirse cevap sayılır.
- Hafıza iki katmanlı: resepsiyonistin kendi oturumu her mesajda devam ettirilir, ve
  prompt'a son işlerin/cevapların kısa bir kaydı eklenir (oturum devamı olmayan
  sağlayıcılarda da çalışsın diye).
- `continue: true` olduğunda o rolün son işini yapan agent'ın (primary ya da yedek)
  oturumu devam ettirilir (örn. "bir de 720p yap"). O agent şimdi çalışamıyorsa
  işi alan agent'a, önceki işi kimin yaptığını ve önce çalışma alanına bakmasını
  söyleyen bir not verilir.
- İşler `run` ile aynı yolu kullanır (`orchestrator.run_role`): delege, rol başına erişim,
  devir, kritik. Agent'ın son cevabı ayrı bir mesaj olarak gelmezse sonuçtan yazdırılır.
- Komutlar: `/team`, `/quota`, `/role`, `/access` (sohbet için üst sınır), `/clear`, `/help`,
  `/exit`. Ctrl+C çalışan işi durdurur, sohbeti değil. Girdi geçmişi
  `~/.config/agent-hopper/history`'de.
- Resepsiyonist yoksa her mesaj, son etkinlik kaydıyla birlikte lead'e gider.

## Yönlendirme ve iş bölme — uygulandı

**Resepsiyonist** (`router.py`): `run --role auto` (varsayılan) isteği önce
resepsiyonist rolüne verir. Resepsiyonist salt okunur çalışır, işi yapmaz,
sadece `{"role": "...", "reason": "..."}` döndürür. Cevap anlaşılmazsa ya da
resepsiyonist yoksa/kotası yoksa iş **lead**'e gider. Resepsiyonist de bir rol
zinciri olarak çalışır (yedeğine devredebilir).

**Delege etme** (`delegate.py`): Lead agent'a, agent-hopper'ın kendi küçük
stdio **MCP sunucusu** üzerinden tek bir araç verilir: `delegate(role, task)`
(`mid` ya da `simple`). İki CLI de MCP sunucusunu çalıştırma başına yükleyebiliyor
(Claude: `--mcp-config`, Codex: `-c mcp_servers.*`), bu yüzden delege etme her
sağlayıcıda aynı çalışır; bir plugin'in yapması gereken tek şey
`RunRequest.mcp_servers`'ı CLI'ına iletmek.

- Alt iş, rolün kendi zinciriyle çalışır: kendi sağlayıcı/model/effort'u ve
  otomatik devir dahil.
- Lead'in sistem prompt'una ekip ve kurallar eklenir: alt agent konuşmayı görmez,
  görev kendi kendine yeterli yazılmalı; sonuç lead tarafından kontrol edilir.
- Alt işler **sırayla** çalışır (aynı klasörü paylaşıyorlar).
- Her alt işin görevi ve adımları `<workdir>/.agent-hopper/logs/` altına yazılır;
  araç sonucu lead'e log yolunu da verir.
- MCP araç zaman aşımı alt işler için 1 saate çıkarılır (Codex varsayılanı 60 sn).
- Sadece lead delege edebilir; orta/basit agent'lar bu aracı almaz.

## Aktör–kritik — uygulandı

`review.py`. Config'te rol başına: `critic = {provider, model, effort}`,
`critic_rounds = N` (lead, mid, simple; resepsiyonistte yok).

```
aktör işi yapar ──▶ kritik inceler (salt okunur) ──▶ approve: bitti
        ▲                                     │
        └──────── revise: sorun listesi ──────┘   (en fazla critic_rounds tur)
```

- Kritik dosyalara kendisi bakar (aktörün raporuna güvenmez) ve sadece JSON
  döner: `{"verdict": "approve" | "revise", "issues": [...]}`. Stil önerisi ya da
  istenmeyen ekstra istemesi yasak; sadece gerçek sorunlar.
- Sorunlar aktöre geri gider. İşi yapan agent'ın (primary ya da yedek) **kendi
  oturumu devam ettirilir** (her şeyi hatırlar); düzeltmeyi başka bir agent
  yapıyorsa görev, son rapor ve sorunlar tek bir taze prompt'ta verilir.
- Kritik turlar arasında kendi oturumunu korur, böylece ilk turda bulduğu
  sorunların gerçekten düzeltilip düzeltilmediğini kontrol eder.
- İki taraf da zincir olarak çalışır: kota ön kontrolü ve devir geçerli.
- Kritik her sorun için yer ve yeniden üretme adımı verir. Aktör sorunları önce koda karşı kontrol
  eder; yanlış olanı uygulamak zorunda değildir, kanıtıyla cevaplar.
- `revise` deyip sorun yazmayan kritik onay sayılmaz: iş "doğrulanmadı" olarak raporlanır.
- **Projenin kendi kontrolleri** (`checks.py`, `checks = [...]`): Komutlar sadece config'ten gelir,
  shell'siz çalışır. Her çalışma turundan sonra agent-hopper kendisi çalıştırır (dosya
  değişmediyse çalıştırmaz). Kalan kontrol, kritiğe sorulmadan aktöre bir kez geri gider; hâlâ
  kalıyorsa kritik onaylasa bile sonuç "onaylı" olmaz. Kritik salt okunur olduğu ve testi
  çalıştıramadığı için çıktı ona da verilir.
- Kritik kotasızsa ya da cevabı okunamıyorsa inceleme biter, aktörün işi kalır;
  sonuçta "review incomplete" yazar. Turlar biterse kalan sorunlar raporlanır.
- Kritik `delegate` aracını almaz. Delege edilen alt işlerde de (mid/simple)
  rolün kritiği varsa aynı döngü çalışır ve sonucu lead'e raporlanır.
- İdeal olarak kritik **farklı sağlayıcıdan** olur (`config check` aynı
  sağlayıcıysa uyarır).
- `--no-review` kritiği atlar.

## Lead çifti — uygulandı

`pair.py`. `[roles.lead] partner = {...}` lead'i iki agent'tan oluşan bir çifte çevirir. A üyesi
`[primary, *fallbacks]` zinciridir (kotası olan ilk agent) ve başkandır. B üyesi partnerdir.
Ön yüz agent-hopper'ın kendi sohbetidir, bir modelin CLI'ı değil. Böylece hangi modelin kotası
biterse bitsin sohbet açık kalır.

Bir tur:

| Adım | Kim | Erişim | Ne |
|---|---|---|---|
| propose | ikisi, paralel | salt okunur | kendi araştırması ve önerisi; sonunda `{"discuss", "act"}` |
| review | ikisi, paralel | salt okunur | karşı önerinin eleştirisi ve güncel pozisyon; `{"agree", "act"}` |
| agree | başkan (yoksa partner) | salt okunur | kullanıcıya ortak cevap; `{"next": "implement" \| "ask_user", "plan"}` |
| implement | başkan yapar, partner sonucu inceler | rolün `access`'i | `orchestrator.run_role`, `critic` = partner, `critic_prompt` = `RESULT_REVIEW` |
| results | ikisi, paralel | rolün `access`'i | sonuçlara kendileri bakar, kendi yorumu ve sonraki adımlar; `{"discuss"}` |
| results review | ikisi, paralel | salt okunur | sadece `discuss` varsa: karşı yorumu okur, kendi yorumunu günceller |
| results, joint | başkan (yoksa partner) | salt okunur | iki görüşü birleştirir; `discuss` yoksa iki yorum ayrı ayrı gösterilir |

- **Tartışmasız mesajlar:** İki üye de `discuss: false` derse review ve agree atlanır.
- **Uygulama şartı:** `next == "implement"` olmalı, iki üye de `agree` ve `act` demiş olmalı.
- **JSON satırı:** Her adımın cevabı Markdown'dır, sonunda bir satır JSON gelir. `split_meta` bu
  satırı ayırır, kullanıcı sadece metni görür.
- **Oturumlar:** Her üye bütün adımlarda kendi oturumunu sürdürür. Başkan uygulamayı tartıştığı
  oturumda yapar (`resume`). Partner incelemeyi **yeni bir oturumda** yapar: planı birlikte
  kurduğu oturumda, kendi planını savunmaya meyillidir. Plan ve rapor prompt'ta verilir;
  `_debrief`'te iki üye de incelemenin sonucunu okur.
- **Sonucu incelemek:** Partner kodu satır satır değil, sonucu inceler (`RESULT_REVIEW`): çıktı
  dosyaları, test ve komut çıktıları; kodu sadece riskli yerlerde okur. Bunun için başkanın
  uygulama raporunda kanıt istenir: komutlar ve çıktıları, üretilen dosyalar, riskli yerler.
- **Sonuç değerlendirmesi (`_debrief`):** Partnerin incelemesi sadece "onay / düzelt" kararı
  verir. Sonuçların ne anlama geldiğini ve sırada ne yapılacağını ise iki üye de kendisi çıkarır.
  - Bu adım rolün yetkisiyle çalışır. Salt okunur modda Claude'da shell olmadığı için Opus testi ya
    da ffprobe'u yeniden çalıştıramıyordu, gerçek denemede bu görüldü.
  - Proje dosyaları değiştirilmez, kontrol için üretilen dosyalar proje dışına yazılır.
- **Kendi işini onaylamak yok:** Kritik işi kendisi devraldıysa (ör. başkanın kotası bitti)
  `ReviewedRunner` incelemeyi atlar ve sonucu "the critic did the work itself" diye raporlar.
- **Dil:** Ortak cevap ve uygulama raporu prompt'larına kullanıcının mesajı alıntılanır. Küçük
  modeller oturumun başındaki dili unutup İngilizce yazıyordu.

Partner ne zaman katılır (`partner_when`):

- `"always"` (varsayılan): her mesaj ikisine de gider.
- `"auto"`: başkan her mesajda karar verir (`WHEN_PARTNER`): *alone*, *check* (işi yapar, partner
  sonucu inceler) ya da *discuss* (normal tur). `Pair.run` → `_direct`.
- **Neden ayrı bir küçük model değil:** Küçük model yalnızca mesajı görür. "Şunu düzelt"in kolay mı
  zor mu olduğu mesajdan değil koddan anlaşılır; bunu okuyacak olan zaten başkandır. Ayrı
  sınıflandırıcı her mesaja bir CLI açılışı ekler ve yanlış kararını sonradan düzeltemez. Başkan
  ise kararı ve işi aynı adımda yapar (basit iş tek çalıştırma), iş zorlaşınca fikrini değiştirir.
- **Başkanın zayıf yanı aşırı güven.** Buna karşı: ölçüt "yapabilir miyim" değil "doğruluğunu
  gösterebilir miyim"; arada kalınca daha çok partner; okunamayan karar *check* sayılır; `checks`
  modelden bağımsız çalışır; kullanıcı `pair:` / `solo:` ile her zaman üstün gelir.
- **Bağımsızlık korunur:** *discuss* seçilirse başkan öneri yazmadan durur. Kendi CLI'ında
  `partner_start` partnere kancanın kaydettiği **kullanıcı mesajını** verir, lead'in yorumunu değil.

Kota:

- Tartışma adımlarında üye zinciri `HandoverRunner` ile çalışır, yani ön kontrol ve iş sırasında
  durdurma burada da geçerli. Tartışmada devir notu anlamsız olduğu için yazılan not silinir.
- **Biri düşerse:** Önerisini yazamayan üye o turu kaçırır; diğerinin önerisi cevap olur.
- **Sonraki tur:** Önceki turda dışarıda kalan üyenin kotası önce kontrol edilir (`_available`,
  ücretsiz). Hâlâ yoksa diğeri baştan "tek başınasın" talimatıyla (`SOLO_PROPOSE`) çalışır.
- **Uygulama sırasında:** Başkanın yedekleri önce partner, sonra zincirlerin geri kalanıdır.
  Başkan düşerse işi tartışmayı bilen partner devralır.

Senkron kalmak:

- `.agent-hopper/pair/turns.jsonl` her turun isteğini, ortak cevabını ve uygulama sonucunu tutar.
- `state.json`, her üye için oturumu ve "en son hangi turun sonucunu duydu" bilgisini (`seen`) tutar.
- **Bir sonraki turda:** Her üyeye `seen`'den sonraki turların sonuçları verilir. Böylece partner
  ortak cevabı ve uygulamayı, geri gelen üye de kaçırdığı turları öğrenir.
- **Oturumu açılamayan üye:** Örneğin işi bir yedek yapacaksa son 6 tur verilir
  (`HandoverRunner`'ın `fresh_prompt`'u).

Giriş noktaları:

- **Sohbet** (`chat.py`): Resepsiyonist yoksa ya da `/role lead` seçiliyse mesaj çifte gider.
  `/details` son turun bütün tartışmasını gösterir, `/clear` çifti sıfırlar.
- **`run --role lead`:** Tek bir tur çalıştırır.
- **Resepsiyonistin `dispatch`'i:** Lead'e giden iş de çift olarak çalışır.

Gerçek deneme (2026-12-18): Claude Haiku ve Codex Luna, ikisi de effort low.
- "div sıfıra bölünce çökmesin" isteği: iki öneri, karşılıklı eleştiri, anlaşma. Haiku değişikliği
  oturumunda uyguladı, Luna kendi oturumunda inceleyip onayladı. Toplam 53 sn.
- "Sadece fikrinizi söyleyin" sorusu: Türkçe ortak cevap, iki alternatif ve iki soru geldi.
  Dosyaya dokunulmadı.

## Lead çifti, lead'in kendi CLI'ında — uygulandı

`front.py`. Resepsiyonist yoksa ve lead bir çiftse `agent-hopper` (`cmd_pair_front`), lead'in kendi
CLI'ını açar. Ön yüz, kotası olan ilk üyedir (`pick_front`): önce başkan, o yoksa partner.

Açılışta CLI'a verilenler:

| Ne | Claude Code | Codex |
|---|---|---|
| Talimat (`LEAD_INSTRUCTIONS`) | `--append-system-prompt` | `-c developer_instructions` |
| Partner araçları (`agent-hopper mcp-pair`) | `--mcp-config` | `-c mcp_servers.*` |
| Kancalar | `--settings {"hooks": ...}` | `-c hooks.<Olay>=[...]` + `--dangerously-bypass-hook-trust` |
| Rolün `access`'i | `acceptEdits` / `--dangerously-skip-permissions` | `--sandbox ...` (+ `-a never` for full) |

- **Kanca betikleri:** Codex kanca komutunu argümansız bir dosya yolu olarak istiyor (argümanlı
  komut hiç çalışmadı). O yüzden kancalar `.agent-hopper/pair/hooks/{prompt,stop}.sh` betikleridir
  ve `agent-hopper pair-hook <olay>` komutunu çağırırlar.
- **Codex'te kanca güveni:** Codex, config'ten gelen kancaları kullanıcı onlara güvenmeden
  çalıştırmıyor. Proje içindeki `.codex/hooks.json` ise "güvenilir proje" ister, bu da kullanıcının
  ayarlarına kalıcı yazmak demek. Oturuma özel `--dangerously-bypass-hook-trust` ile kalıcı hiçbir
  şey yazılmıyor.

Kancalar:

- **UserPromptSubmit** (`on_prompt`):
  - Mesajı yeni bir tur olarak kaydeder.
  - Ön yüzün oturum kimliğini (`session_id`) günceller. Bu, `/clear` sonrasını da takip eder.
  - Mesajı `.agent-hopper/pair/inbox/` klasörüne bırakır ve modele `additionalContext` notu ekler.
  - `solo:` ile başlayan mesaj partnere gitmez.
  - `partner_when = "auto"` ise mesaj sadece kaydedilir (`asked: false`); `partner_start` gönderir.
    `pair:` ile başlayan mesaj yine doğrudan gider.
- **Stop** (`on_stop`): Son turun cevabını `last_assistant_message`'tan kaydeder. İki CLI da bu
  alanı veriyor. Mesaj dosya değiştirdiyse (`checks.fingerprint`, git ister) rolün `checks`'ini
  çalıştırır; kalan varsa `decision: block` ile lead'i bir kez geri çevirir (`stop_hook_active`
  ikinci kez engeller), sonra sadece kullanıcıya söyler.

MCP sunucusu (`Desk`):

- **Gelen kutusu:** Kutuyu 0,3 sn'de bir okur ve her mesaj için partnerin bağımsız önerisini arka
  planda başlatır. `partner_proposal` çağrıldığında da kutuya önce kendisi bakar, böylece hemen
  sorulduğunda yarış olmaz.
- **Partner adımları:** Partnerin oturumu tek olduğu için adımlar sırayla çalışır (kilit).
- **İş tablosu:** Her adım iş tablosuna "partner" rolüyle yazılır, böylece status line'da görünür.
- **İlerleme:** Lead beklerken partnerin son adımı MCP ilerleme bildirimi olarak gider.
- **Erişim:** `partner_check` rolün `access`'iyle çalışır, böylece partner testleri ve kontrolleri
  kendisi çalıştırabilir. Diğer adımlar salt okunurdur. Her inceleme yeni bir oturumdadır; kararı
  bir sonraki `partner_discuss`'ta partnerin asıl oturumuna aktarılır.
- **Partner kotasızsa:** Araçlar "unavailable" der.

Paylaşılan durum:

- Kancalar, sunucu ve sohbet `.agent-hopper/pair/` klasörünü paylaşır.
- `PairStore` artık dosya kilidiyle çalışır. `save_member` sadece bir üyenin kaydını değiştirir,
  `new_turn` ve `update_turn` turları yönetir.
- Partner, kaçırdığı turları (solo mesajlar, cevaplar, notlar) bir sonraki önerisinin başında okur.
- Ön yüz değişirse (Claude'un kotası bitti), yeni ön yüz kaçırdıklarını talimatın sonunda alır.

Gerçek deneme (2026-12-18), Haiku lead ve Luna partner:

- **Komutun kendisi:** `agent-hopper`'ın ürettiği komut, `exec` yerine yakalanıp `-p` ile
  çalıştırıldı.
- **Akış:**
  - Kanca mesajı kaydetti ve Luna arka planda önerisini yazdı.
  - Haiku kendi araştırmasını yaptı, sonra `partner_proposal` ve `partner_discuss` çağırdı.
  - Türkçe ortak cevap geldi, partnerin görüşü de içindeydi.
  - Durma kancası cevabı kaydetti.
- **`-c`:** Aynı Claude oturumunu `--resume` ile açtı.
- **Denenmedi:** Codex'in lead CLI'ı olarak etkileşimli açılması. Kancalar ve `hooks.*` ayarı
  `codex exec` ile doğrulandı.

## Kota dolunca devir (handover) — uygulandı

`agent-hopper run` bir rolü config'ten çalıştırırken devir varsayılan olarak açık
(`src/agent_hopper/handover.py`). Rolün adayları sırayla: primary, sonra `fallbacks`.

**Eşikler** kalan kota üzerinden, izlenen pencerelerin (`handover.windows`)
en dolusuna bakılarak:

| Kalan kota | Ne olur |
|---|---|
| `> wrap_up_remaining` | çalışmaya devam |
| `switch < kalan ≤ wrap_up` | agent durdurulur, **aynı oturuma dönülüp** (salt okunur) devir notu yazdırılır, sonra yedeğe geçilir |
| `≤ switch_remaining` ya da limit doldu | not isteyecek kota yok: not, agent'ın yaptıklarından (araç çağrıları, yazdığı dosyalar, son mesajı) **mekanik** olarak çıkarılır |

- **Kayıt her zaman gider:** Notu agent yazsa da yazmasa da `Handoff.recorded()` eklenir: son
  commit, git durumu ve diff özeti, yazılan dosyalar, son komutlar ve son testin sonucu. Not
  agent'ın yorumudur, kayıt ölçülendir; sıradaki agent'a bu ayrım söylenir.
- **Başlamadan kontrol:** Toparlama bölgesindeki bir agent hiç başlatılmaz, sıradakine geçilir.
  Bu kontrol her işte yapılır, bu yüzden kotası açılan asıl agent bir sonraki işi alır.
- **Kota kaynağı:** Akıştaki `quota` olayları (Claude, ücretsiz) ya da akıtmayan
  sağlayıcılar için `--quota-poll` aralığında `read_quota()` (Codex, ücretsiz).
- **Kota dışı hata devretmez:** Gerçek bir hata başka bir agent'a geçmekle çözülmez.
- **Devir notu:** `<workdir>/.agent-hopper/handoffs/<zaman>-<rol>-<sağlayıcı>.md`.
  İçinde: kimden/kime/neden, orijinal görev, not (Goal / Done so far / Current state /
  Remaining steps / Open questions / Next immediate step), agent-hopper'ın kaydettiği
  dosya listesi, varsa `git status`.
- **Devralan agent** orijinal görevi ve notu alır, önce dosyaların durumunu
  kendisi kontrol etmesi söylenir (not eksik olabilir; gerçek denemede de öyleydi:
  ilk agent'ın komutu yarıda kesilmişti ve devralan bunu kontrol edip düzeltti).
- **Herkes kotasızsa** zincir durur, son not kalır; sonra elle:
  `agent-hopper run --from-handoff <dosya>`.

Henüz yok: git commit/branch ile kod durumunu dondurmak, makine tarafından
okunur görev listesi (`tasks.json`). Bunlar iş bölme (lead → orta/basit) gelince
anlamlı olacak.

## Mimari: her şey plugin

Sistem belirli sağlayıcılara bağlı değildir. Her AI servisi bir **provider plugin**'i
olarak eklenir (`agent_hopper.providers` entry-point grubu); Claude ve Codex de
aynı yoldan yüklenen yerleşik plugin'lerdir. Ayrıntılar: [PLUGINS.md](PLUGINS.md).

```
src/agent_hopper/
  quota.py            sağlayıcıdan bağımsız kota modeli (QuotaWindow, QuotaReport)
  registry.py         plugin keşfi, doğrulama, sürüm kontrolü
  proc.py             subprocess ve JSON-RPC yardımcıları (testte sahtelenebilir)
  providers/base.py   Provider sözleşmesi (API_VERSION)
  providers/claude.py
  providers/codex.py
  cli.py              agent-hopper providers | quota
```

Orkestratörün geri kalanı (resepsiyonist, seviyeler, aktör–kritik, devir)
yalnızca `Provider` sözleşmesini ve `QuotaReport`'u bilir; hangi sağlayıcı
olduğunu bilmez. Sözleşme ileride `run`, `models`, `resume` gibi isteğe bağlı
metotlarla büyür.

## Agent çalıştırma (`run`)

Her sağlayıcı `RunRequest`'i kendi CLI'ının headless komutuna çevirir ve JSONL
çıktısını ortak olaylara (`session`, `message`, `tool_call`, `tool_result`,
`quota`, `error`) dönüştürür. Sonuç `RunResult`'ta: son mesaj, oturum id'si,
kullanım, ve **`quota_exhausted`**. Devir mekanizması bu bayrağa ve akan
`quota` olaylarına bakacak.

Erişim seviyeleri (gerçek CLI'larla denendi):

| `access` | Claude Code | Codex |
|---|---|---|
| `read-only` | `--permission-mode dontAsk --allowedTools "Read Grep Glob WebSearch WebFetch"` | `--sandbox read-only` |
| `workspace-write` | `dontAsk` + `Read Grep Glob WebSearch WebFetch Edit Write NotebookEdit` | `--sandbox workspace-write` |
| `full` | `--permission-mode bypassPermissions` | `--sandbox danger-full-access` |

- `dontAsk`, izin listesinde olmayan her aracı reddeder; headless agent asla
  soru sorarak takılmaz.
- **Fark:** Codex `workspace-write`'ta shell komutlarını sandbox içinde çalıştırır;
  Claude Code'da bunun karşılığı yok, bu yüzden Claude `workspace-write`'ta
  dosya yazabilir ama **shell çalıştıramaz** (test koşturmak için `full` gerekir).
  İleride Claude'un kendi sandbox ayarlarıyla kapatılabilir.
- Devam: Claude `--resume <session_id>`, Codex `codex exec ... resume <thread_id>`.
  Bu sadece **aynı** sağlayıcı içinde çalışır; sağlayıcılar arası devir için
  HANDOFF paketi gerekir.
- Codex'te sistem prompt'u bayrağı yok; ek talimat prompt'un başına eklenir.

## Sağlayıcılar

| Plugin | CLI | Giriş | Kota okuma | Effort | Not |
|---|---|---|---|---|---|
| `claude` | Claude Code | Claude Pro/Max | `/usage` + akış | var | |
| `codex` | Codex CLI | ChatGPT Plus/Pro | app-server | var | model listesi canlı |
| `antigravity` | Antigravity CLI (`agy`) | Google hesabı (`agy login`; ücretsiz, AI Pro/Ultra) | `agy usage --json` | var (model adında da) | Delege için geçici `.agents/mcp_config.json` |
| `muse` | Meta Muse Code (`muse`) | Meta hesabı (`muse login`) + Muse Code planı, ya da `META_API_KEY` | `muse usage --json` | var | Ücretsiz katman yok; plansızken "BLOCKED" |
| `qwen` | Qwen Code (`@qwen-code/qwen-code`) | Qwen hesabı (chat.qwen.ai Plus/Pro) ya da Alibaba Coding Plan, `qwen` içinde `/auth` | **yok** | yok | Bedava Qwen OAuth 2026-04-15'te kapandı |

**Qwen Code** (0.29.10 ile kontrol edildi): stream-json çıktısı Claude Code'unkiyle
aynı yapıda, bu yüzden Claude parser'ı yeniden kullanılıyor; hatalar
`result.error.message`'da geliyor. Erişim: `read-only` → `--approval-mode default`
+ okuma araçları izinli, `workspace-write` → `auto-edit` (dosya düzenleme var,
shell yok), `full` → `yolo`. MCP sunucuları `--mcp-config` ile, `trust: true`
ve araç izin listesiyle veriliyor. Kalan kotayı söyleyen bir komutu olmadığı
için kota "bilinmiyor" sayılır; devir, çalışmanın sonundaki kota hatasıyla tetiklenir.
Qwen Code `--model`'a sadece `~/.qwen/settings.json`'da tanımlı modelleri kabul
ediyor; başka bir adı **sessizce yok sayıp** varsayılan modeli kullanıyor. Bu yüzden
plugin model listesini oradan okuyor ve tanımsız bir modeli hata olarak raporluyor
(Qwen hesabıyla girişte, modeller ayarlarda listelenmediği için yerleşik liste kullanılır).
Qwen Code OpenRouter gibi OpenAI uyumlu sağlayıcılarla da giriş yapabiliyor; o
durumda "Qwen" plugin'i aslında o sağlayıcının modellerini çalıştırır.

Qwen ertelenmiş araçları (MCP araçları dahil) `tool_call {name, arguments}` adlı
bir köprü araçla çağırıyor; plugin bunu açıp gerçek aracı gösteriyor ve köprüden
geçen dosya yazmalarını da devir notuna kaydediyor.

Gerçek denemeler (2026-12-12, qwen 0.29.10, OpenRouter üzerinden ücretsiz
`nvidia/nemotron-3-ultra-550b-a55b:free`): dosya yazma, `read-only`'de yazma
aracının hiç verilmemesi, `workspace-write`'ta shell aracının olmaması, ve Qwen'in
lead olarak `delegate` aracıyla bir alt işi Claude Haiku'ya verip sonucu kontrol
etmesi. Qwen4-Max'in kendisi denenmedi (ücretli).

**Antigravity CLI** (agy 1.5.30 ile kontrol edildi; Gemini CLI'ın kişisel hesaplar
için yerini aldı): Google'ın şartları (bölüm 6) ve SSS'si resmi `agy`'yi headless,
başka bir aracın alt agent'ı olarak çalıştırmaya **izin veriyor**; OAuth token'larını
dışarıda kullanmak, agy'yi ham model proxy'si yapmak ve aboneliği paylaşmak yasak.
agent-hopper sadece resmi programı çalıştırıyor.

- Olaylar: `init`, `step_update` (agent_response metin parçaları birleştirilir,
  tool adımları), `result` (status SUCCESS/ERROR...).
- Erişim: `read-only` → `--mode accept-edits` + bu çalıştırmaya özel
  `--settings '{"permissions":{"deny":["write_file(/)"]}}'` (ayar dosyasına yazılmaz);
  `workspace-write` → `accept-edits`; `full` → `--dangerously-skip-permissions`.
  `--mode plan` kullanılmıyor: agent cevap vermek yerine plan yazıp onay istiyor.
- **Tuzak:** headless modda onay gerektiren bir shell komutu reddedilince agy turu
  **SUCCESS durumu ama boş cevapla** bitiriyor (uyarı sadece stderr'de). Kısıtlı
  çalıştırmalarda agent'a shell olmadığı söyleniyor ve boş cevap hata sayılıyor.
  Gerçek denemede kritik `ls` denediği için cevapsız kalmıştı; düzeltmeden sonra
  dosya araçlarıyla inceleyip onay verdi.
- MCP sunucuları sadece `mcp_config.json` dosyalarından okunuyor (çalıştırma başına
  bayrak yok). agy lead olduğunda `delegate` aracı, çalıştırma süresince çalışma
  klasörünün `.agents/mcp_config.json` dosyasına eklenir (`WorkspaceMcp`):
  - Dosya varsa yanına yedeklenir, kullanıcının sunucuları korunur, çalıştırma
    bitince dosya **birebir** geri yazılır; yoksa oluşturulur ve sonra silinir
    (klasör de, agent-hopper açtıysa).
  - Çöken bir çalıştırmanın bıraktığı yedek, bir sonraki çalıştırmada önce geri yüklenir.
  - Okunamayan (bozuk JSON) bir dosyaya dokunulmaz; çalıştırma hata verir.
  - Araç izni çalıştırmaya özel `mcp(agent_hopper/delegate)` kuralıyla verilir.
  - agy'nin oturum sırasında açtığı `~/.gemini/antigravity-cli/mcp/agent_hopper/`
    önbellek klasörü, boşsa, sonradan kaldırılır.
  - agy MCP çağrılarını `call_mcp_tool {ServerName, ToolName, Arguments}` ile yapıyor;
    plugin gerçek aracı gösteriyor.
- Dosya klasörde durduğu için alt işlerdeki agy agent'ları da `delegate`'i görebilir.
  Bunu sunucu engelliyor: bir alt işin içinden başlatılan delegate sunucusu
  (`AGENT_HOPPER_SUBTASK` ortam değişkeni) araç listelemez ve çağrıyı reddeder.
  Böylece sadece lead delege edebilir, iç içe delege zinciri oluşmaz.

**Meta Muse Code** (muse 1.4.28 ile kontrol edildi): ücretsiz katmanı yok (planlar
aylık 5 dolardan başlıyor). Plansızken `muse usage` `no_allowance` döndürüyor ve
çalıştırmalar 402 ücret hatasıyla bitiyor; plugin bunu "BLOCKED" sayıyor, zincir
Muse'u başlamadan atlıyor, bir çalıştırma sırasında gelirse de devrediyor.

- Çıktı event-sourcing JSONL'i (`payload_type`: `run.output.delta`,
  `task.lifecycle.*`, `run.terminal.completed/failed`, `run.usage`). Oturum id'si
  `session` akışının id'si. Var olan bir `--session-id` oturumu devam ettiriyor.
- Erişim: `read-only` → `--disable-write --disable-shell`, `workspace-write` →
  `--disable-shell`, ikisinde de `--approval-mode never` (headless beklemesin);
  `full` → `--yolo`. OS sandbox açık kalıyor.
- MCP: `-c 'mcpServers.<ad>={...}'` ile çalıştırma başına; Muse bunları **sadece
  `--trust-workspace` ile** yüklüyor. `env` değerlerini gizli bilgi saydığı için
  sadece `${DEĞİŞKEN}` kabul ediyor: değer Muse sürecinin ortamına konuyor,
  config ona referans veriyor. Gerçek `delegate` sunucusunun Muse içinde
  başladığı doğrulandı.
- Tuzak: `muse exec`, geçici klasörün (`TMPDIR`) kendisinde çalıştırılınca
  başlamıyor; yardımcı çağrılar (`usage`, `--list-models`) ev klasöründen yapılıyor.
- Modeller: `muse-wonder-1.0` (en güçlü → lead), `muse-spark-1.3` (orta),
  `muse-ember-1.1` (en küçük, alt işler/yönlendirme → basit, resepsiyonist);
  `-contributor` sürümleri eğitim için veri paylaşıyor ve daha ucuz.
- **Doğrulanmadı:** gerçek bir modelle araç çağrısı olayları (ücretsiz `echo`
  sağlayıcısı araç çağırmıyor); araç olayları şimdilik genel olarak ayrıştırılıyor.

## Kota okuma (araştırıldı ve doğrulandı, 2026-12-12)

İki CLI'da da kalan kota **resmi CLI'ın kendi çıktısından**, API key olmadan
okunabiliyor. Test edilen sürümler: Claude Code 2.1.340, codex-cli 0.177.1.

### Claude Code

**Ana yol: `claude -p --output-format stream-json --verbose`.** Headless çalışırken
akışta `rate_limit_event` mesajı geliyor (gerçek çıktı, kısaltılmış):

```json
{"type":"rate_limit_event","rate_limit_info":{
  "status":"allowed","rateLimitType":"five_hour","resetsAt":1797078000,
  "unifiedWindows":{
    "five_hour":{"utilization":0.05,"resetsAt":1797078000,"status":"allowed"},
    "seven_day":{"utilization":0.4,"resetsAt":1797177600,"status":"allowed"}}}}
```

- `utilization` 0.0–1.0 arası (0.05 = %5 kullanıldı), `resetsAt` Unix saniye.
- `status`: `allowed` / `allowed_warning` / `rejected`.
- Agent SDK'da aynı veri `RateLimitEvent` olarak geliyor.
- Uyarı: Bir GitHub issue'su (#50518) `status: allowed` iken `utilization`
  alanının bazen gelmediğini bildiriyor. Bu sürümde geldi, ama kod alanın
  eksik olabileceğini hesaba katmalı.

**Yedek yollar:**
- Etkileşimli oturumda statusline script'i stdin'den `rate_limits.five_hour` /
  `rate_limits.seven_day` (`used_percentage` 0–100, `resets_at`) alıyor.
  Script bunu bir dosyaya yazarsa orkestratör okuyabilir. Sadece TUI'da çalışır.
- Topluluk araçlarının kullandığı `api.anthropic.com/api/oauth/usage` uç noktası
  belgelenmemiş ve kullanıcının OAuth token'ını gerektiriyor. **Kullanmıyoruz.**

### Codex CLI

**Ana yol: `codex app-server` (JSON-RPC, stdio) → `account/rateLimits/read`.**
Kota harcamadan anlık değeri döndürüyor (gerçek çıktı, kısaltılmış):

```json
{"ordinaryUsageAllowed":false,"rateLimits":{
  "primary":  {"usedPercent":100,"windowDurationMins":300,  "resetsAt":1797076874},
  "secondary":{"usedPercent":16, "windowDurationMins":10080,"resetsAt":1797663674},
  "planType":"plus","rateLimitReachedType":"rate_limit_reached"}}
```

- `primary` = 5 saatlik pencere, `secondary` = haftalık pencere;
  `usedPercent` 0–100, tam sayı çözünürlükte.
- Çağrıdan önce `initialize` + `initialized` el sıkışması gerekiyor.

**Yedek yol:** `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` dosyalarındaki
`token_count` olayları `payload.rate_limits.primary/secondary.used_percent`
taşıyor. Ama değer bazen `null` geliyor (ör. limit dolunca), o yüzden yalnızca yedek.

**`codex exec --json` stdout'u kota bilgisi vermiyor**; limit dolunca sadece
`{"type":"error","message":"You’ve hit your usage limit ... try again at 12:01 PM."}`
ve `turn.failed` geliyor. Orkestratör bu hatayı da "kota bitti" sinyali saymalı.

**Güncelleme:** `claude -p /usage --output-format json` da headless çalışıyor ve
**model çağırmıyor** (maliyet 0). Metin çıktısı ("Current session: 7% used ·
resets Dec 12 at 12:20pm (Europe/London)") ayrıştırılıyor. Ana yol bu oldu;
stream-json'daki haiku çağrısı sadece `--allow-spend` ile yedek.

### Tasarıma etkisi

- Orkestratör tek bir arayüz tanımlar: `quota(provider) → {five_hour %, weekly %, resets_at}`.
  - Claude: lead'i çalıştıran süreç zaten stream-json okuyor; son `rate_limit_event`
    olayını önbellekte tutar.
  - Codex: belirli aralıklarla `account/rateLimits/read` sorgular. Daha iyisi,
    Codex agent'larını doğrudan app-server üzerinden çalıştırmak; o zaman kota da
    aynı bağlantıdan okunur.
- Eşik kontrolü **her iki pencereye** uygulanır: haftalık %98 doluysa 5 saatlik
  pencere boş olsa bile devir gerekir.
- Kota bir istek bitmeden azalabildiği için "toparla" eşiği biraz erken
  konmalı (öneri: varsayılan %90 kullanım).
- Ölçüm alanları farklı: Claude 0–1 kesir, Codex 0–100 tam sayı. Normalize et.

## Açık sorular / riskler

- **Hizmet şartları:** Abonelikleri yalnızca resmi CLI'lar üzerinden, kullanıcının
  kendi girişiyle kullanmak. Proxy / token taşıma yok.
- **Orkestratör nerede çalışır?** Ayrı bir süreç (CLI/daemon) mı, yoksa bir MCP
  sunucusu olarak lead agent'ın içinden mi?
- **Ortak çalışma alanı:** Paralel agent'lar için git worktree kullanmak. Şimdilik gerek yok: aynı
  anda tek agent yazıyor. Otomatik ara commit de yapılmıyor, çünkü kullanıcının geçmişini değiştirir.
- **Dış araçlar** (Beads, Entire, Codex eklentisi, `/goal`): bağımlılık yapılmaz. agent-hopper
  kullanıcının CLI'larını olduğu gibi açtığı için, orada kurulu olanlar zaten çalışır.
- **Maliyet ölçümü:** Hangi seviye ne kadar kota harcadı, raporlanmalı.

## Benzer projeler (araştırma, 2026-12)

İncelenmeye değer: omnitrix, agent-fleet, orchestrator-mcp, subagents-mcp,
skill-codex, ComposioHQ agent-orchestrator. Kota-tetiklemeli otomatik devir,
bunlarda gördüğümüz kadarıyla yok; ayırt edici özellik olabilir.


## Canlı durum (status line)

Resepsiyonistin CLI'ında, sohbete hiçbir şey eklemeyen bir durum satırı gösterilir
(`status.py`):

- **Ekip:** config'ten okunur.
- **Kota:** `~/.cache/agent-hopper/quota.json` önbelleğinden okunur. Resepsiyonist MCP
  sunucusu bu önbelleği arka planda 3 dakikada bir tazeler. CLI'ın kendi verdiği canlı
  limitler önbelleğin önüne geçer: Claude Code'da status line'a gelen `rate_limits`,
  Codex'te status line durumundaki `account.rate_limits`.
- **İşler:** Her `run_role` çağrısı ve her delege alt işi `.agent-hopper/jobs/<id>.json`
  dosyasına durumunu yazar: rol, agent ve son adım. Yazma saniyede en çok iki kez yapılır;
  atlanan son güncelleme bir zamanlayıcıyla sonradan yazılır.
  - Alt işler, lead'in iş kimliğini MCP sunucusunun ortamındaki `AGENT_HOPPER_PARENT_JOB`
    değişkeninden alır ve bu sayede lead'in altında gösterilir.
  - Süreci ölmüş bir "running" iş, "stopped" olarak gösterilir.

Çizim iki biçimdedir:

- **Claude Code:** `--settings` ile oturuma özel bir `statusLine` komutu
  (`agent-hopper statusline`, `refreshInterval` 2 saniye). Çıktı ANSI renkli satırlardır.
- **Codex:** Deneysel `tui_extensions_statusline` özelliği ve
  `tui.status_line_provider = {server, tool}` ayarı, ikisi de `-c` ile verilir.
  - Resepsiyonist sunucusu `statusline` aracını
    (`_meta["openai/ui"].entrypoints` ile) ve `ui://agent-hopper/status` kaynağını sunar.
  - Codex bu kaynağı saniyede bir `resources/read` ile okur.

MCP sunucusu araç çağrılarını ayrı thread'lerde çalıştırır. Böylece saatler süren bir
`dispatch` sırasında da ping'lere ve kaynak okumalarına cevap verir.


## Kaldığın yerden devam (`agent-hopper -c`)

`sessions.py` içindeki `SessionStore`, projede `.agent-hopper/session.json` dosyasını tutar. Dosyaya
birden fazla süreç yazdığı için her değişiklik bir dosya kilidi (`flock`) altında yapılır.

- `receptionist`: CLI'ın kendi konuşması.
  - Claude'da yeni oturuma `--session-id` ile kimliği agent-hopper verir. Status line'a gelen
    `session_id` de kaydedilir, böylece `/clear` sonrası yeni oturum takip edilir. `-c` ile
    `--resume <id>` kullanılır.
  - Codex'te kimlik, status line durumundaki `thread.id` alanından gelir. `-c` ile
    `codex resume [flags] <id>` kullanılır; kimlik yoksa `--last`.
- `roles.<rol>`: Her rolün birincil agent'ının oturumu. Agent oturumu bildirdiği anda yazılır,
  iş bitince de `last_session` ile güncellenir. Kapanış sırasında bu güncelleme yapılmaz,
  böylece yarıda kalan oturum korunur.
- `subtasks.<rol>`: Lead'in delege ettiği rollerin oturumları. Delegate aracında `continue` var.
- `chat`: Yerleşik sohbetin durumu (`chat -c`).

Kapanış:

- `run.shut_down()` çalışan bütün `JsonlAgentRun` süreçlerini durdurur ve yenilerinin
  başlamasını engeller.
- MCP sunucuları bunu stdin kapanınca ya da SIGTERM/SIGHUP gelince (`finally` içinde) çağırır.
  Lead'in CLI'ı durunca onun delegate sunucusu da aynı şekilde kapanır, yani durdurma alt
  işlere kadar iner.
- Bu sırada biten işler `interrupted` olarak işaretlenir. Süreci ölmüş bir `running` iş
  `stopped` sayılır.

Devam:

- `-c` ile açılışta resepsiyonistin talimatına yarıda kalan işler eklenir (`resume_notes`).
- Model `continue` ayarlamayı unutsa bile, bir rolün son işi yarıda kesildiyse ve aynı ya da
  çok benzer görev (benzerlik ≥ 0.8) tekrar gönderilirse, o oturum `RESUME_NOTE` ile sürdürülür
  (`cut_off_session`). Bu, alt işler için de geçerlidir.
