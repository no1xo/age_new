# Age New — Architecture & Engineering Charter

> **Visual overview:** [Mermaid architecture diagrams](./ARCHITECTURE_DIAGRAM.md) — start here for the concise system view. [Diagram alignment and implementation status](./docs/architecture-alignment-status.md) records the verified implementation boundary and remaining acceptance gates.

> **Belge durumu:** Dondurulmuş mimari (logical contracts frozen)  
> **Depo:** no1xo/age_new  
> **Varsayılan dal:** main  
> **Son güncelleme:** 2026-12-25  
> **Uygulama durumu:** Mimari tanımlandı; bu belge tek başına kod geliştirme yetkisi vermez.

Bu belge, Age New için üzerinde uzlaşılan mimariyi, mühendislik kısıtlarını ve aşamalı evrim planını kalıcı olarak tanımlar. Planlanan bileşenlerin bugün mevcut veya uygulanmış olduğunu iddia etmez.

## 1. Ürün vizyonu

Age New; **model/provider bağımsız, context-aware, event-driven ve uzun süreli görev yürütebilen genel amaçlı bir Agent Operating System** olarak geliştirilecektir. Browser automation bunun önemli bir giriş ve etkileşim yüzeyidir; ürün yalnızca browser otomasyonuyla sınırlı değildir.

Kullanıcı browser tab'ından bir sohbet/görev başlatabilir; görev VS Code/GitHub Codespaces, Google Colab, harita/araştırma uygulamaları, medya araçları veya başka desteklenen execution environment'larda yürütülebilir. Tab, görevin başlatıldığı/izlendiği arayüzdür; görevin yaşam alanı veya zorunlu yürütme host'u değildir.

Tab'lar Agent oluşturmadan hafifçe izlenebilir. Kullanıcı bir tab'da sohbet başlatınca o tab'a bağlı mantıksal Agent oluşturulur ve görev verilene kadar dormant kalır. Görevler Agent ve tab yaşam döngülerinden bağımsız, kalıcı Task Runtime içinde yaşar. Merkezi Supervisor; Agent'ları, uzun süreli task/workflow'ları, execution environment'ları ve bağımlılıkları event-driven biçimde koordine eder.

Local PC üzerindeki hafif karar/ML/embedding/small-LLM modelleri ile cloud modelleri ortak bir Hybrid Intelligence Runtime üzerinden birlikte kullanılabilir. Deterministik kurallar ve Policy Runtime, model tahminlerinden ayrı ve üstündür.

Core; belirli bir LLM sağlayıcısına, inference server'a, browser implementasyonuna, tool protokolüne veya retrieval backend'ine bağımlı olmamalıdır. Yeni yetenekler Core'u yeniden tasarlamadan açık contract ve adapter'larla eklenebilmelidir.

### Birincil hedefler

1. Güvenilir, güvenli, gözlemlenebilir uçtan uca browser automation.
2. Bağımsız agent/task/context lifecycle ve koordineli multi-agent execution.
3. Kanıt, provenance, nedensel sıralama ve denetlenebilir kararların korunması.
4. Context tüketiminin sınırlandırılması ve önlenebilir provider rate-limit hatalarının azaltılması.
5. Kanıta dayalı context assembly, policy enforcement ve yetersiz kanıtta abstention ile temelsiz iddiaların ve güvensiz eylemlerin azaltılması.
6. Browser, IDE/workspace, notebook, harita, medya ve diğer uygulamalarda ortak execution contract'ları üzerinden görev yürütme.
7. Agent, task ve browser tab lifecycle'larını birbirinden ayırarak yalnızca ihtiyaç duyulan kaynakları tahsis etme.
8. Saatler sürebilen görevlerde durable state, checkpoint, recovery ve güvenli devamlılık.
9. Local ve cloud modelleri donanım, gizlilik, kalite, gecikme ve maliyet koşullarına göre yönlendirme.
10. Çalışan mevcut davranışı bozmadan aşamalı evrim.

### Zorunlu hedef yetenekler ve aşamalı teslim

Aşağıdaki yetenekler Age New'in onaylanmış hedef mimarisinin zorunlu parçalarıdır; yalnızca gelecekte eklenebilecek opsiyonel extension point değildir:

1. OpenAI SDK uyumlu yerel ve uzak model endpoint'leri ile gerektiğinde native provider adapter'ları.
2. Model-native tool/function calling ve MCP üzerinden keşfedilen araçların ortak, kontrollü Tool Execution yolundan kullanılması.
3. Playwright tabanlı browser automation adapter'ı.
4. CUA-Driver tabanlı desktop/computer-use adapter'ı.
5. Mevcut Age Work Chrome extension/daemon entegrasyonunun korunması ve Age New Task/Policy sözleşmesine güvenli biçimde bağlanması.

Bu karar, tüm entegrasyonların aynı sürümde veya tek seferde uygulanmasını gerektirmez. Teslimat sırası ve her entegrasyonun kabul kriterleri faz planında belirlenir. Hedef capability'lerin zorunlu olması, bugün implement edilmiş oldukları anlamına gelmez. Web Search, RAG ve diğer retrieval/media entegrasyonları ayrı onaylanmadıkça opsiyonel extension point olarak kalır.

Açık kullanıcı onayı olmadan bu onaylı hedeflerin dışına yeni ürün hedefi veya subsystem eklenmemelidir.

## 2. Mimari ilkeler

- **Model bağımsızlığı:** Core contract'ları belirli model sağlayıcısına, model adına, inference server'a veya SDK'ya bağlı olmaz.
- **Provider bağımsızlığı:** Browser, model, tool, retrieval ve media entegrasyonları kararlı interface'lerin arkasındaki adapter'lardır.
- **Açık kimlik ayrımı:** Agent, task, tab, page, conversation, context ve model kimlikleri birbirinden ayrıdır.
- **Event-driven koordinasyon:** State değişimleri ve koordinasyon typed event/message üzerinden akar; tekrarlayan LLM polling kullanılmaz.
- **Kanıt ve provenance:** Önemli gözlemler, tool sonuçları ve türetilmiş iddialar kaynak ve nedensel referanslarını korur.
- **Execution öncesi policy:** Model/agent bir eylem önerebilir; eylemin izinli olup olmadığına policy katmanı karar verir ve kontrollü executor çalıştırır.
- **Sınırlı context:** Kalıcı memory kapsamlı olabilir; tek bir inference çağrısına yalnızca ilgili ve bütçelenmiş context verilir.
- **Aşamalı migration:** Mevcut daemon/extension davranışı mümkün olduğunca adapter ve compatibility katmanlarıyla korunur.
- **Gözlemlenebilir sınırlar:** Yalnızca gerçekten gözlemlenebilen uygulama/browser sinyalleri takip edilir. Modelin gizli iç state'ine erişim varmış gibi davranılmaz.
- **Kanıtlanmış ilerleme:** Doğruluk ve tamamlanma iddiaları, gerçekten çalıştırılmış doğrulama kanıtıyla sınırlıdır.

## 3. Hedef Core mimarisi

Aşağıdaki bileşenler birinci sınıf Core alt sistemleridir. Bunlar mantıksal sınırları tanımlar; fiziksel paket yapısı repo geliştikçe netleştirilebilir.

### 3.1 Core Runtime

Uygulama lifecycle, configuration, dependency wiring, startup/shutdown, health ve ortak runtime servislerini yönetir. Provider'a özgü iş mantığını içermez.

### 3.2 Agent Runtime

Sorumluluklar:

- Agent registration, discovery, lifecycle ve health.
- Agent identity, capabilities, scoped state ve ownership.
- Typed agent-to-agent messaging ve event subscriptions.
- Task assignment ve completion reporting.
- **Agent–Task ownership cardinality:** Bir Agent aynı anda en fazla bir non-terminal Task'ın `assigned_agent_id` sahibi olabilir. Task `WaitingExternal` veya `WaitingUser` durumuna geçtiğinde Agent `DORMANT` durumuna dönebilir; Task'ın mantıksal Agent ataması korunur ve Agent başka bir non-terminal Task'a atanamaz. `Blocked` Task da aynı assignment slot'unu tutar (Agent, Supervisor sözleşmesine göre `BLOCKED` kalır). Assignment slot'u Task terminal duruma ulaştığında veya Task kontrollü biçimde başka bir Agent'a yeniden atandığında serbest kalır. Agent'ın `DORMANT` olması tek başına Task sahipliğini bırakmaz.
- Cancellation ve failure propagation.
- Açık scope/retention kurallarına sahip agent-local working memory.

Bir agent başka bir agent'ın private state'ini doğrudan değiştiremez. Agent'lar arası koordinasyon tanımlı message/event veya Supervisor aracılığıyla yürütülür.

### 3.3 Orchestration Runtime / Supervisor

Supervisor tüm sistemi koordine eder; ancak Task Runtime'ın kalıcı state'inin sahibi değildir:

- Durable Task Runtime tarafından tutulan task graph/dependency state'ini kullanarak planlama ve koordinasyon yapar; authoritative task state'i doğrudan sahiplenmez.
- Capability ve policy koşullarına göre uygun agent'a task/alt görev önerir ve atama işlemini Task Runtime üzerinden yürütür.
- Birden fazla agent ve task'ı event-driven biçimde koordine eder.
- Progress, deadline, heartbeat, lease ve ownership sinyallerini izler; lease ve state geçişlerini Task Runtime'a uygulatır.
- Retry, timeout, cancellation ve recovery kararlarını koordine eder; attempt/state kayıtlarını Task Runtime yönetir.
- Çakışan ownership veya aynı kaynağa rakip eylemleri tespit eder; execution arbitration ve kaynak admission ilgili runtime'ların sözleşmelerine tabidir.
- Sonuçları kanıt ve provenance ile birleştirir; kabul kriterlerini bağımsız doğrulama kanıtına göre değerlendirir.
- Kendi koordinasyon kararlarını typed event/message olarak yayınlar; task state event'lerini Task Runtime üretir.

Monitoring esas olarak event-driven olmalıdır. Her agent'a sürekli LLM çağrısı yapıp çalışıp çalışmadığını sormak mimari yaklaşım değildir.

Task Runtime task lifecycle, dependency ve attempt state'inin tekil sahibidir. Supervisor planlama/koordinasyon katmanıdır. Resource Governor fiziksel/harici kaynak admission ve tahsisini yapar; Context & Token Economy yalnızca inference/provider dispatch ve token/quota scheduling'ini yönetir. Bu katmanlar aynı queue, retry veya task state'inin ikinci sahibi olamaz. Paralel execution yalnızca dependency, execution-resource lease ve policy koşulları güvenliyse kabul edilir.

### 3.4 Context Engine / Context Graph

Context Engine, çalışma varlıkları arasındaki ilişkileri ve agent'lar için gerekli context assembly işlemini yönetir. Context Graph canonical domain kayıtlarının sahibi değildir; typed node/edge ve provenance referanslarıyla yeniden oluşturulabilir bir ilişki/read projection'ıdır. Her entity türünün tek canonical owner/repository'si bulunur; graph projection kaybı canonical domain verisini kaybettirmez.

Projection rebuild, aktif graph kayıtlarını yerinde silip yeniden yazmaz. Yeni bir generation ayrı tablolar üzerinde oluşturulur; Event Store replay'i ve canlı projection tüketicilerinin dual-write işlemleri bu generation'ı tamamlar. Her canonical event için receipt bulunması doğrulanmadan aktif generation pointer değiştirilmez; source watermark ve deterministik receipt digest generation metadata'sına yazılır. Aktivasyon tek SQLite transaction'ında yapılır; önceki generation append-only olarak korunur. Event-to-graph semantiği açık ve sürümlü projection builder tarafından sağlanır; persistence katmanı event payload'larından graph anlamı tahmin etmez. Graph etkisi olmayan event'ler boş projection batch/receipt ile replay kapsamına dahil edilir.

Olası graph entity'leri:

- User, Workspace, Goal, Task
- Agent, BrowserTab, Page
- Conversation, Context, Model, Event
- Observation, ToolInvocation, MediaAsset
- Evidence, Artifact

Aşağıdaki ayrımlar zorunludur:

- agent_id bir agent instance/logical agent kimliğidir.
- task_id bir iş biriminin kimliğidir.
- tab_id browser tab kimliğidir.
- page_id page/document lifecycle kimliğidir.
- conversation_id uygulama konuşmasının kimliğidir.
- context_id gözlemlenebilir context lifecycle/snapshot lineage kimliğidir.
- model_id seçili model/provider configuration kimliğidir.

Model seçiminin değişmesi tek başına yeni conversation veya context oluşturmaz. Bir page birden fazla conversation içerebilir. Conversation ile model context aynı kavram değildir.

**Context/model gözlem ve lifecycle sözleşmesi:** Page Lifecycle Tracker ve Conversation Detector'dan gelen tab/page/conversation sinyalleri ile seçili model/provider yapılandırması Model Context Tracker tarafından birlikte ilişkilendirilir; kimlikler birbirinden bağımsız kalır. `context_id`, gözlemlenebilir context lifecycle/snapshot lineage kimliğidir; uygulamanın gizli model-internal context'ine erişildiği anlamına gelmez. Uygulama gerçek bir internal context identifier sağlıyorsa, uygulama-kaynaklı kimlik olarak provenance ile korunur. Uygulama böyle bir kimlik sağlamıyorsa sistem kendi kimliğini yalnızca `observed_context_id` olarak üretir ve uygulama-kaynaklı kimlikten ayrı provenance ile kaydeder. Bu observed identity ilk gözlemde başlar ve açık, doğrulanmış context start/reset sinyali gelene kadar aynı lineage içinde korunur. Model/provider, Page/document, Conversation, Tab veya Browser session değişikliği tek başına Context'i başlatmaz, sıfırlamaz veya sonlandırmaz. Yeni uygulama-kaynaklı context identifier açıkça sunulursa bu, yeni uygulama-kaynaklı lineage kanıtıdır; gizli model state'i hakkında çıkarım yapılmaz. Açık lifecycle sinyali yoksa sonlandırma varsayılmaz; lifecycle durumu `unknown` olarak kalır. Açık start/reset/termination sinyalleri typed domain event ve provenance ile kaydedilir. Model/provider değişikliği yalnızca `model_id` gözlemini günceller. Bir Page birden fazla Conversation içerebilir. Tracker'ın çıkardığı lifecycle değişiklikleri typed domain event olarak kaydedilir; Context Graph bu kimlikleri canonical sahiplik üstlenmeden ilişkilendirir.

Her canonical DomainEvent, Event Store ile aynı transaction içinde Context Graph'e typed `Event` node olarak dual-write edilir. `parent_event_id`, child Event'ten parent Event'e `DERIVED_FROM`; `causation_id`, child Event'ten causating Event'e `CAUSED_BY` kenarı üretir. Bu kenarlar yalnızca aynı graph scope içindeki, daha önce append edilmiş ve Event node'u bulunan referanslara kurulabilir; eksik veya scope dışı referans sessizce atlanmaz, transaction fail-closed olur. Event scope'u deterministik olarak şu öncelikle türetilir: `workspace_id` varsa Workspace; yoksa `task_id` varsa Task; yoksa `agent_id` varsa Agent-local; bunların hiçbiri yoksa Global. Bu nedenle aynı Workspace içindeki farklı Task event'leri ortak Workspace scope'unda nedensel bağ kurabilir; Workspace kimliği olmayan Task event'leri Task scope'unda kalır. Event node payload içeriğini değil, event kimliği, scope ve timestamp metadata'sını taşır. `parent_event_id` ve `causation_id` ilişkileri yalnızca aynı graph scope içinde daha önce append edilmiş Event node'larına bağlanır; eksik veya scope dışı referanslar sessizce atlanmaz ve transaction fail-closed olur. Bu transactional Event/causality projection, Event Store'dan yeniden üretilebilir. Diğer graph entity/edge ve retrieval projection'ları versioned builder'larla candidate generation üzerinde replay + live-consumer coverage kullanılarak oluşturulur; receipt, watermark ve deterministik digest doğrulanmadan active-generation pointer değiştirilmez. Outbox yalnızca dış teslimat içindir; transport ACK downstream consumer işleminin tamamlandığı anlamına gelmez.

Sistem; seçili model, görünür conversation history, page lifecycle, browser event'leri ve uygulamanın sunduğu identifier'lar gibi gözlemlenebilir sinyalleri kaydedebilir. Uygulama internal context identifier sunmuyorsa sistem kendi observed-context identity'sini açıkça bu şekilde etiketlemelidir. Bu kimlik modelin gizli internal context'iymiş gibi sunulamaz.

### 3.5 Event Runtime / Event Store

Event Runtime typed event contract'larını, dispatch, subscriptions, ordering ve persistence işlemlerini tanımlar.

Event envelope en azından şu alanları desteklemelidir:

- event_id
- event_type, schema_version
- timestamp (UTC)
- sequence (Task varsa Task-local logical timeline sırası; pozitif ve Task içinde benzersiz)
- workspace_id, task_id, agent_id
- tab_id, page_id, conversation_id, context_id
- parent_event_id, causation_id
- payload veya payload_ref

Ordering yalnızca wall-clock timestamp'e dayanamaz. Task'a bağlı event'lerde `sequence`, o Task'ın mantıksal timeline sırasını tanımlar; aynı Task içinde pozitif ve benzersizdir. Event Store'a fiziksel append sırası ile Task timeline sırası aynı olmak zorunda değildir; gecikmiş/backfill event'ler append sırasından farklı sequence ile kaydedilebilir. `parent_event_id` veya `causation_id` aynı Task içindeki bir event'e bağlanıyorsa referans verilen event'in sequence değeri child event'inkinden küçük olmalıdır. Farklı Task'lara ait sequence değerleri birbirleriyle karşılaştırılmaz; cross-Task causal ilişki yalnızca açık causal referansla ve ortak graph scope koşuluyla kurulur. Graph rebuild kanonik Event Store append sırasını izler; Task timeline sorguları sequence sırasını kullanır. Büyük DOM snapshot, media ve binary payload'lar event içine tekrar tekrar gömülmek yerine artifact olarak saklanmalı ve payload_ref ile referanslanmalıdır.

Event Store genel event/history altyapısıdır. Security audit log'larından ayrıdır; mevcut audit kontrolleri zayıflatılamaz veya sessizce başka amaçla kullanılamaz.

### 3.6 Capability Runtime / Registry

Capability'ler açık contract'lar üzerinden kaydedilir ve kontrollü execution yolundan çağrılır.

Hedef adapter interface'leri:

- ModelProvider
- ToolProvider
- RetrievalProvider
- BrowserProvider
- MediaProvider

Registry; capability identity, version, schema, availability, permission, resource requirement ve provider binding bilgisini tutar.

Zorunlu hedef entegrasyonlar:

- Model-native tool/function calling.
- MCP client ve MCP server/tool entegrasyonu.
- OpenAI SDK uyumlu local/remote ModelProvider adapter'ları (ayrıntı §3.13).
- Playwright BrowserProvider ve CUA-Driver desktop/computer-use adapter'ları (ayrıntı §3.12).
- Age Work mevcut Chrome extension/daemon yolu.

Web Search, RAG/retrieval backend'leri ve ek multimodal/media provider'ları ayrı capability extension point'leridir; bu karar onları zorunlu ilk teslimat kapsamına almaz.

**Ortak Tool Execution sözleşmesi:** Model-native tool call ve MCP tool invocation farklı protokol girişleridir; ikisi de aynı Tool Registry/Executor ve Policy Runtime sınırına bağlanır. Model çıktısındaki tool-call isteği güvenilmeyen bir öneridir. Tool adı ve sürümü, schema, normalize edilmiş argümanlar, principal, task/agent scope ve kaynak kimliği doğrulanır; policy kararı execution boundary'de yeniden doğrulanır. Yalnızca bundan sonra adapter çalıştırılır. Native tool-call ID/name/arguments ile sonuç, hata ve artifact referansları kaybolmadan korunur; MCP server kimliği, tool schema/version ve transport provenance de aynı şekilde kaydedilir. Model veya MCP server doğrudan policy'yi atlayamaz.

MCP transport bağlantısı tek başına yetki değildir. Server/tool allowlist, authentication, secret isolation, argument schema validation, timeout/cancellation, resource limits ve sonuç boyutu sınırları ToolProvider/Policy sözleşmesinin parçasıdır. Uzak MCP server'lardan gelen açıklama ve sonuçlar güvenilmeyen veri kabul edilir; talimat olarak yürütülmez.

### 3.7 Policy Runtime

Policy Runtime şu alanlarda enforcement boundary'dir:

- Action authorization ve kullanıcı onayı gereksinimleri.
- Risk classification ve action constraints.
- Tool/provider permissions.
- Browser origin/scope restrictions.
- Data minimization ve secret redaction.
- Observation freshness ve stale-state rejection.
- Önerilen action ve argument validation.
- Cancellation ve execution safety.

Policy enforcement yalnızca prompt veya agent talimatlarında değil, execution boundary'de uygulanmalıdır. Her karar; policy_version, principal/agent, capability, normalized action arguments, resource scope ve observation/version reference ile bağlanır. Executor, action'ı gerçekleştirmeden hemen önce observation freshness, tab/origin scope, resource lease/fencing token ve policy decision geçerliliğini yeniden kontrol eder. Kontrol ile eylem arasında scope/freshness değişmişse action reddedilir ve yeni observation/policy değerlendirmesi istenir; eski izin kararı başka action veya argümanlara taşınamaz. Migration sırasında mevcut güvenlik kontrolleri değişmez mimari gereksinimdir.

### 3.8 Persistence Layer

Persistence Layer kalıcı state için storage contract ve repository implementasyonlarını sağlar.

Transactional integrity, migration, concurrency ve recovery gereksinimlerini karşılaması koşuluyla ilk aşamada SQLite uygundur. Core domain logic SQLite-specific API'lerine bağımlı olmamalıdır. SQLite transaction'ları kısa tutulmalı; write contention, tek-yazar davranışı ve busy/locked retry sınırları ölçülüp yönetilmelidir. WAL tek başına çoklu eşzamanlı writer sağlamaz; foreign key enforcement, unique/check constraints, busy timeout, durability ayarı ve connection lifecycle açıkça yapılandırılmalıdır.

Schema migration'ları sıralı immutable migration ID/version ve checksum taşır. Migration transaction içinde atomik uygulanamıyorsa adımlar idempotent, checkpoint'li ve tekrar başlatılabilir olmalıdır. Uygulama schema version doğrulanmadan yazma kabul etmez; bilinmeyen ileri schema sürümünde eski binary read-only/fail-closed davranır. Expand → migrate/backfill → validate → contract sırası kullanılır; destructive removal rollback penceresi kapanmadan yapılmaz.

Backup çalışan DB dosyasını körlemesine kopyalamak değildir; SQLite online backup/API veya doğrulanmış snapshot kullanılır. Restore izole ortamda denenir; RPO/RTO ve retention deployment gereksinimine göre belirlenir. DB ile artifact store arasında atomiklik varsayılmaz: artifact immutable/content-addressed yazılır, hash doğrulanır, sonra DB referansı commit edilir. Orphan artifact cleanup gecikmeli ve referans kontrolüyle yapılır.

Büyük artifact'lar ayrı bir artifact store'da saklanabilir; kalıcı referans content hash, size, type, creation time ve retention/deletion metadata taşımalıdır.

### 3.9 Context & Token Economy Engine

Bu bileşen **zorunlu ve birinci sınıf Core alt sistemidir**; isteğe bağlı optimizasyon değildir.

Amacı; kanıtı ve doğruluğu kaybetmeden context bloat'ı, gereksiz inference maliyetini ve provider rate-limit hatalarını azaltmaktır.

Sorumluluklar:

- Request bazlı context compilation ve token budgeting.
- Hierarchical memory ve summarization.
- Token counting/tokenizer adapter'ları.
- Provider quota ve rate-limit accounting.
- Inference request dispatch ve provider/model bazlı bounded concurrency; task/workflow scheduling bu bileşenin sorumluluğu değildir.
- Retrieval ve context truncation policy'leri.
- Deduplication ve güvenli caching.
- Backoff, jitter, retry ve idempotency yönetimi.
- Cancellation propagation.
- Context/inference kullanımına yönelik metrics ve diagnostics.


### 3.10 Durable Task Runtime / Workflow Engine

Task, Agent veya browser tab'dan bağımsız birinci sınıf kalıcı domain varlığıdır. Agent yeniden oluşturulabilir veya dormant olabilir; tab kapanabilir; buna rağmen görev, yürütme ortamının desteklediği ölçüde kalıcı state'i ve recovery bilgileriyle yaşamaya devam eder.

Sorumluluklar:

- Task graph/DAG, alt görevler, dependency ve acceptance criteria yönetimi.
- Uzun süreli workflow state, deadline, priority, budget ve cancellation.
- Checkpoint oluşturma, restore, recovery ve reconciliation.
- External execution session, workspace, notebook ve artifact referanslarını izleme.
- Task owner/worker lease ve güvenli yeniden atama.
- İlerleme, bekleme nedeni, sonuç ve kanıtların kalıcılaştırılması.
- Görevlerin Agent, tab ve UI oturumlarından bağımsız gözlemlenebilmesi.

Task lifecycle için tek normatif durum ve geçiş sözleşmesi §7.1.1'de tanımlanır. Bu bölümdeki eski/özet state listeleri bağımsız geçiş kuralı oluşturmaz.

State transition'lar yalnızca Task Runtime tarafından doğrulanıp commit edilir; typed event ve kalıcı transaction aynı tutarlılık sınırında kaydedilmelidir. WaitingExternal, örneğin uzak notebook kernel'i, Codespace, uzun süren build/training veya harici işlem beklenmesini temsil edebilir. Bekleyen task için boşta LLM polling yapılmaz; event, callback, bounded polling veya tanımlı reconciliation mekanizması kullanılır.

Her task execution için monoton artan attempt_no ve benzersiz attempt_id tutulur. Worker assignment bir lease ve monoton artan fencing_token taşır. Lease süresi dolduğunda eski worker'ın geç gelen sonucu, daha yeni fencing_token ile sahiplenilmiş task state'ini veya artifact pointer'larını değiştiremez. Heartbeat lease'i yenileyebilir ancak task state'ini tek başına ilerletemez. Terminal task state'leri monotonic'tir ve terminal durumdan geri geçiş yoktur; yeniden yürütme yeni bir task oluşturur ve önceki task ile parent/supersedes ilişkisi kurar. Geç gelen event'ler idempotent biçimde işlenir ve terminal state'i geriye çeviremez.

Checkpoint en azından workflow state, tamamlanan adımlar, dependency sonuçları, execution session referansları, artifact/evidence referansları, son güvenli gözlem, idempotency/reconciliation metadata ve devam için gerekli sınırlı değişkenleri içerir. Büyük dosya ve payload'lar checkpoint içine kopyalanmaz; artifact store referansları kullanılır.

**Exactly-once external side effect varsayılmaz.** Dağıtık sistemlerde yeniden deneme çoğu zaman at-least-once teslimat anlamına gelir. Side-effecting adımlar idempotency key, operation journal ve retry öncesi remote-state reconciliation kullanmalıdır. Bir eylemin gerçekleşip gerçekleşmediği bilinmiyorsa körlemesine tekrarlanmaz; önce hedef ortamın mevcut durumu doğrulanır.

Checkpoint yalnızca Agent'ın prompt geçmişi değildir. Workflow'un yeniden başlatılabilir state'idir. Kaynak uygulama oturumu kurtarılamıyorsa Task Runtime bunu açıkça belirtir; devam edemeyen adım yeniden planlanır veya kullanıcı girdisi bekler.

### 3.11 On-Demand Tab Agent Lifecycle

Her açık tab için sürekli çalışan Agent, LLM session, thread veya process oluşturulmaz. Tab lifecycle takibi ile Agent lifecycle ayrı tutulur.

Temel davranış:

1. **TAB_IDLE:** Tab gözlemlenebilir; henüz sohbet yoktur ve Agent yoktur.
2. Kullanıcı tab'da sohbet başlatır: o tab/conversation scope'una bağlı mantıksal Agent identity ve state oluşturulur.
3. **AGENT_DORMANT:** Sohbet vardır ancak görev verilmemiştir. Agent state/context referansları korunur; sürekli inference, polling veya ağır worker tahsisi yapılmaz.
4. Kullanıcı açık bir görev verdiğinde task oluşturulur/ilişkilendirilir ve Agent **AGENT_ACTIVE** olur; gerekli worker ve capability'ler talep üzerine tahsis edilir.
5. Görev tamamlandığında, durduğunda veya beklemeye geçtiğinde Agent **AGENT_DORMANT** durumuna dönebilir; kalıcı task ise kendi lifecycle'ında devam eder.
6. Tab kapanması, Agent state'ini sonlandırabilir veya dormant/suspended duruma alabilir; ancak bağımsız Task Runtime'daki görevi otomatik olarak silmez ya da iptal etmez.

Önerilen Agent state'leri: **DORMANT, ACTIVE, BLOCKED, SUSPENDED, TERMINATED**. Tab state'i ayrı tutulur: **OPEN/CLOSED** ve page/navigation lifecycle. Agent'ın mantıksal varlığı ile fiziksel worker process/thread'i ayrıdır; dormant Agent için sürekli process zorunlu değildir.

Sohbet başlatılması görev başlatılması değildir. Basit sohbet/yanıt akışı kalıcı task yaratmadan işlenebilir veya kısa ömürlü conversation handler kullanabilir; Agent görev yürütme moduna ancak açık task intent'i oluştuğunda geçer. Intent classifier öneri sağlayabilir fakat belirsiz veya yüksek etkili durumlarda açık kullanıcı niyeti/clarification aranır. Model tahmini tek başına izin veya eylem yetkisi vermez.

Aynı tab'da birden fazla Agent ve task bulunabilir. Tab bir UI/observation scope'udur; Agent sayısını veya task sayısını belirlemez. Bir conversation için varsayılan bir primary Agent bulunabilir; Supervisor aynı tab/conversation altında farklı role/capability'lere sahip subordinate Agent'lar oluşturabilir veya mevcut Agent'ları görevlendirebilir. Her Agent'ın ayrı agent_id, private working memory ve capability scope'u; her task'ın ayrı task_id ve owner/attempt kaydı vardır. Ortak proje/workspace bilgisi yalnızca açık scope ve provenance kurallarıyla paylaşılır. Browser etkileşimleri tab-scoped lease/lock ve freshness kontrolüyle seri hale getirilir; aynı anda aynı tab üzerinde çakışan UI action'ları yürütülmez. Birbirinden bağımsız execution session'lar ve kaynakları ayrılmış işler paralel çalışabilir. Task ownership, conversation ownership, agent ownership ve tab ownership aynı kimlik olarak modellenemez.

### 3.12 Execution Environment Runtime / Application Adapters

Task Runtime, görevi belirli bir browser tab'ına veya UI oturumuna kilitlemeden farklı execution environment'lara yönlendirebilmelidir. Task lifecycle, state transition, attempt ve lease kayıtlarının tekil authoritative sahibidir; Supervisor bu state'i yalnızca tanımlı Task Runtime komutlarıyla değiştirebilir.

Hedef adapter aileleri:

- **Playwright Browser Adapter (zorunlu):** Age New tarafından yönetilen browser context/session'larında browser automation; navigation, DOM/accessibility observation, locator tabanlı etkileşim, download/upload ve browser lifecycle. Playwright'in gerçek desteklediği capability'ler registry'de bildirilir.
- **CUA-Driver Adapter (zorunlu):** Desktop/computer-use kontrolü; ekran gözlemi ve pointer/keyboard gibi OS/UI etkileşimleri. Browser DOM semantiği varmış gibi davranmaz; Playwright'in yerine geçmez.
- **Age Work Chrome Adapter (mevcut entegrasyon, korunacak):** Kullanıcının mevcut Chrome oturumu, extension ve daemon üzerinden gözlem/etkileşim. Bu yol Playwright veya CUA ile aynı provider değildir; mevcut kullanıcı kontrollü Context lifecycle ve tab attachment davranışı korunur.
- **Remote Development Adapter:** GitHub Codespaces ve benzeri uzak workspace'ler; dosya, terminal, build, test ve session lifecycle.
- **Notebook/Compute Adapter:** Google Colab ve benzeri notebook/kernel/compute ortamları; notebook state, cell execution, runtime disconnect ve artifact yönetimi.
- **Local Runtime Adapter:** Kullanıcı onayı ve açık izin kapsamıyla yerel filesystem/process/model kaynakları.
- **Research/Maps Adapter:** Harita, adres/yer arama ve araştırma uygulamaları; mümkün olduğunda resmi/izinli API veya yapılandırılmış veri kaynakları.
- **Media Adapter:** Video/audio metadata, erişilebilir transcript/caption, OCR/ASR ve medya artifact işleme.

Adapter'lar capability contract, permission, session identity, supported operation, cancellation, timeout, observation freshness, recovery semantics ve resource requirements bildirmelidir. Ortak execution contract en azından discover_capabilities, open_or_attach_session, execute, inspect, cancel, close_or_release ve destekleniyorsa recover/reconcile semantiğini tanımlamalıdır. Her operation; operation_id/idempotency_key, task_id, agent_id, execution_session_id, deadline, cancellation token ve policy decision reference taşımalıdır. Adapter desteklemediği capability'yi açıkça unsupported bildirir; sahte no-op başarı döndüremez. Hatalar retryable, permanent, policy_denied, timeout, session_lost, conflict ve outcome_unknown gibi makinece ayrıştırılabilir sınıflara ayrılır. outcome_unknown durumunda side-effecting operation otomatik tekrar edilmez; önce remote state reconcile edilir. UI automation tek entegrasyon yolu değildir: uygun, izinli ve daha kararlı bir API varsa önceliklendirilebilir; API yoksa veya kullanıcı UI etkileşimi istiyorsa UI adapter kullanılabilir.

VS Code Web/GitHub.dev gibi yalnızca editör deneyimi sunan ortamlar ile Codespaces gibi terminal/compute sağlayan ortamlar aynı capability'lere sahipmiş gibi ele alınamaz. Adapter gerçek yetenekleri keşfetmeli ve doğrulamalıdır. Local PC runtime zorunlu değildir; remote environment görevi karşılıyorsa remote execution tercih edilebilir. Yerel erişim gerektiğinde ayrı ve least-privilege Local Runtime/Bridge gerekir.

Execution session, browser tab, task ve Agent'tan ayrı kimliğe sahip olmalıdır. Tab yalnızca görev başlatma/izleme noktasıysa tab kapansa da remote task devam edebilir. Harici runtime'ın yaşam döngüsü ve maliyeti Resource Governor/Policy Runtime tarafından izlenir.

**Browser ve desktop controller arbitration:** Playwright, CUA-Driver ve Age Work aynı browser/desktop oturumunu eşzamanlı kontrol edemez. Her gerçek execution resource için Task/Resource lease ve fencing token ile tek aktif controller sahipliği sağlanır. Bir controller'dan diğerine geçiş, önceki controller'ın güvenli biçimde bırakılması ve yeni session/observation state'inin doğrulanmasıyla yapılır. Playwright'in yönettiği izole browser context ile Age Work'un kullanıcının mevcut Chrome oturumu farklı kaynaklardır; birinin varlığı diğerine erişim yetkisi vermez. CUA-Driver ekran/OS kapsamı nedeniyle daha geniş etki alanına sahiptir ve Policy Runtime tarafından ayrı capability/risk scope olarak değerlendirilir.

Age Work daemon'ının mevcut advice-bound action authorization'ı, Age New Task Runtime tarafından başlatılan bir eylem için Age New Policy Runtime kararının yerine geçmez. Age Work'un DOM execution yeteneği korunur; Age New'e bağlanırken native tool/provider çağrıları sentetik DOM işlemlerine indirgenmez.

### 3.13 Hybrid Intelligence Runtime

Local PC ve remote/cloud inference tek bir model bağımsız contract üzerinden sunulur. Agent'lar doğrudan belirli bir model server'ına veya SDK'ya bağlanmaz; **Model Registry, Inference Router ve ModelProvider adapter'ları** üzerinden çağrı yapar.

**OpenAI SDK uyumlu provider'lar zorunlu entegrasyon sınıfıdır.** Yerel ve uzak endpoint'ler, OpenAI Python SDK'sının desteklediği uyumlu API yüzeyleri üzerinden adapter olarak bağlanabilmelidir. OpenAI SDK uyumluluğu tek başına tüm endpoint'lerin aynı özellikleri sunduğu anlamına gelmez: Chat Completions, Responses API, streaming, structured output, vision ve tool calling desteği provider/model capability profile'ında ayrı ayrı keşfedilir ve doğrulanır. Router yalnızca istenen operation için gerekli capability'leri sağlayan provider/model kombinasyonunu seçer; desteklenmeyen özellikler sessizce taklit edilmez.

Provider adapter; request/response normalization yaparken native tool-call kimliklerini, tool adlarını, argümanları, finish/error durumlarını, usage/token metadata'sını ve varsa artifact/provenance referanslarını kaybetmez. Retry ve fallback yalnızca idempotent veya sonucu reconcile edilmiş isteklerde uygulanır. Model/provider seçimi ve capability profili, model confidence veya provider beyanı üzerinden Policy Runtime yetkisi oluşturmaz.

Desteklenmesi hedeflenen model/işlem sınıfları:

- Deterministic rules/state machines: kesin iş kuralları, izin ve lifecycle geçişleri.
- Small classifiers/intent models: sohbet-görev ayrımı, intent, event sınıflandırma ve routing sinyalleri.
- Embedding models: semantic retrieval, memory/document indexing.
- Rerankers: aday retrieval sonuçlarının yeniden sıralanması.
- Small local LLMs: sınırlı extraction, normalization, kısa özet ve yapılandırılmış alt görevler.
- Larger hosted/local LLMs: karmaşık planlama, belirsiz akıl yürütme ve çok adımlı sentez.
- Vision/OCR, ASR ve multimodal modeller: yalnızca ilgili görev capability'si gerektiğinde.

Bu liste model veya runtime seçimini sabitlemez. Model Registry her model için modality, task capability, context/token limitleri, tokenizer, quantization, artifact/version/hash, license, hardware requirements, memory footprint, latency profile, privacy classification ve provider availability metadata'sını tutabilmelidir.

Inference Router; görev türü ve karmaşıklığı, kalite/güven gereksinimi, gizlilik/policy, model capability, context window, local CPU/RAM/VRAM uygunluğu, cloud quota, latency, maliyet ve mevcut queue yüküne göre seçim yapar. Küçük model güvenilir biçimde çözemediğinde daha güçlü modele escalation; kanıt veya güven yeterli değilse abstention/clarification uygulanır. Model confidence tek başına doğruluk garantisi değildir ve authorization yerine geçmez.

Local model server ve framework seçimi (ör. llama.cpp, ONNX Runtime, Ollama veya Sentence Transformers tabanlı çalışma) adapter/benchmark değerlendirmesidir; bu mimari belge belirli bir ürünü zorunlu kılmaz. Hafif modellerin her zaman local çalışacağı da varsayılmaz: donanım ve kaynak bütçesi uygun değilse remote route veya capability-unavailable sonucu seçilebilir.

Embedding modeli değiştiğinde embedding space uyumsuzluğu dikkate alınmalıdır. Model/version/dimension/normalization metadata'sı saklanmalı; uyumsuz vektörler aynı index'te karıştırılmamalı. Model değişimi gerekiyorsa yeniden embedding/index migration stratejisi tanımlanmalıdır.

### 3.14 Resource Governor, Backpressure ve Failure Isolation

Ready-task admission için `age_new.fair_scheduler.FairTaskScheduler` uygulanmıştır:
- Kuyruk kapasitesi açıkça sınırlandırılır; dolu kuyruk `SchedulerQueueFull` ile backpressure uygular.
- `CRITICAL`, `HIGH`, `NORMAL`, `BACKGROUND` öncelik sınıfları desteklenir.
- Aynı etkin öncelikte workspace'ler round-robin seçilir; her workspace içinde FIFO korunur.
- Aging, bekleme süresine göre her yapılandırılmış aralıkta bir sınıf yükseltir ve `CRITICAL` seviyesinde sınırlandırılır.
- Duplicate Task enqueue reddedilir; iptal idempotent'tir.
- Scheduler process-local ve yeniden oluşturulabilir bir admission bileşenidir; Task state'in canonical sahibi değildir. Restart sonrası bekleme listesi durable READY/QUEUED Task kayıtlarından yeniden kurulur. Bu sürüm cross-process fairness veya kalıcı kuyruk sırası iddiasında bulunmaz.


Resource Governor, Context & Token Economy ve Task/Inference Scheduler ile birlikte tüm yerel ve uzak kaynakların tahsisini koordine eder. Yalnızca LLM token'ları değil CPU, RAM, VRAM, disk, network, browser tab, remote compute/session, provider quota ve concurrency de ortak bütçe kapsamındadır.

Zorunlu mekanizmalar:

- Bounded queue ve admission control; kapasite yoksa yeni iş kabulünü erteleme/reject etme.
- Per-task, per-agent, per-tab, per-provider ve per-workspace quota/budget.
- Fair scheduling, priority class ve starvation önleme/aging.
- Bulkhead isolation: bir task/provider/runtime arızasının diğer task'ları tüketmesini engelleme.
- Backpressure: event producer, browser observer, model inference ve task scheduler arasında yük yayılımını kontrol etme.
- Circuit breaker ve provider/runtime health state.
- Deadline propagation, timeout ve cancellation.
- Resource-aware model loading/eviction; kullanılmayan local model ve worker kaynaklarını serbest bırakma.
- Snapshot/checkpoint, restart/recovery ve remote session reconciliation.
- Graceful degradation: düşük kaynakta düşük frekanslı observation, daha küçük model, ertelenmiş task veya kullanıcıya açık bekleme durumu.

Supervisor her event için LLM çağırmamalı ve tüm event'leri tek bir seri karar döngüsünde işlemek zorunda kalmamalıdır. Deterministik state transition ve aggregation mümkün olduğunda LLM'siz yapılır. Kritik kontrol düzlemi ile yüksek hacimli observation/data plane ayrıştırılmalı; coalescing/batching yalnızca semantik kayıp yaratmadığında uygulanmalıdır.

Resource Governor izin/policy kararlarını vermez; kaynak uygunluğunu hesaplar. Policy Runtime hangi eylemin izinli olduğunu belirler. Bu iki sorumluluk birbirine karıştırılmaz.

## 4. Context ve memory politikası

### 4.1 Tüm bilgi, tüm prompt demek değildir

Context Graph ve durable store'lar geniş proje/workspace bilgisini tutabilir. Bu, her model çağrısına tüm graph'ın, tüm history'nin veya tüm observation'ların gönderilmesini haklı çıkarmaz.

Her inference request; ilgili agent, task, amaç ve permission'lara göre oluşturulmalıdır.

### 4.2 Hiyerarşik context assembly

Katmanlı context modeli:

- **L0 — Runtime/agent contract:** role, operating rules, permissions, output contract.
- **L1 — Task context:** task goal, acceptance criteria, dependencies ve ilgili kısıtlar.
- **L2 — Working context:** yakın tarihli ilgili observation'lar, aktif kararlar ve mevcut execution state.
- **L3 — Retrieved evidence/memory:** seçilmiş geçmiş bilgiler, artifact'lar, summary'ler ve provenance referansları.

Context Compiler bu katmanlardan içeriği seçer ve request budget'ı içinde sıralar. Conversation history'yi körlemesine eklemez.

### 4.3 Memory scope'ları

Memory scope'ları ayrılmalıdır:

- Global/project memory
- Workspace memory
- Task memory
- Agent-local working memory

Memory read/write işlemleri scope, access policy, provenance ve retention kurallarına uymalıdır. Agent-local memory sessizce global memory'ye dönüşemez.

### 4.4 Summarization ve evidence retention

Summary, kaynak kanıtın yerine geçen veri değil, türetilmiş temsildir. Orijinal event, observation, artifact ve provenance bağlantıları korunmalıdır. Summary; gözlemlenen gerçekleri, çıkarımları, çözümlenmemiş belirsizlikleri ve kararları birbirinden ayırmalıdır.

Truncation gerektiğinde açık relevance/priority policy kullanılmalıdır. Kritik kısıtlar, güvenlik policy'leri veya evidence referansları sessizce atılamaz.

## 5. Token bütçesi, provider limitleri ve scheduling

### 5.1 Dinamik bütçeleme

Token limitleri aktif provider/model configuration ve gerçek request kısıtlarından belirlenmelidir. Evrensel context window değeri hardcode edilmemelidir.

Her request için hesaba katılacaklar:

- System ve agent instructions.
- Task ve memory context.
- Tool definitions ve schema'ları.
- Retrieved evidence ve citations.
- Conversation/observation içeriği.
- Provider'ın belgelediği veya bildirdiği image/audio/video ve diğer modality maliyetleri.
- Ayrılmış output token miktarı.
- Estimation error ve provider-side formatting için safety margin.

Budgeter context'i doldurmadan önce output kapasitesini ayırmalıdır. Mümkünse provider ile uyumlu tokenizer adapter kullanılmalıdır. Yalnızca yaklaşık tahmin yapılabiliyorsa bu açıkça işaretlenmeli ve ayarlanabilir safety margin uygulanmalıdır.

### 5.2 Rate Limit Manager

Provider'ın sunduğu ölçüde şu limitler izlenmelidir:

- Requests per minute (RPM)
- Tokens per minute (TPM)
- Requests/tokens per day (RPD/TPD)
- Maximum concurrent requests
- Context-window ve per-request limitleri

Scheduler provider/model ve paylaşılan credential limitlerini hesaba katmalıdır. Limitler yapılandırılabilir olmalı; mevcutsa provider response/header bilgileriyle güncellenmelidir.

### 5.3 Scheduling ve failure handling

Zorunlu mekanizmalar:

- Token-aware admission control.
- Provider ve model bazlı concurrency limitleri.
- Kritik operasyonlar için priority class ve ayrılmış kapasite.
- Retry edilebilir throttling/transient failure için exponential backoff + jitter.
- Idempotency-aware retry ve request deduplication.
- Scheduler, provider adapter ve task runtime boyunca cancellation propagation.
- Deadline-aware scheduling ve bounded queueing.
- Tekrarlayan arızalarda gerekçeli circuit-breaking veya provider'ı geçici devre dışı bırakma.

Non-idempotent action'lar körlemesine retry edilemez. Retry; browser action, external side effect veya tool invocation'ı çoğaltmamalıdır. Provider inference retry ile action execution retry birbirinden ayrılmalıdır.

### 5.4 Caching ve deduplication

Yalnızca semantik ve freshness koşulları uygunsa cache kullanılmalıdır. Cache key; ilgili provider/model/version, task scope, input ve policy boyutlarını içermelidir.

Stale browser observation güncelmiş gibi tekrar kullanılamaz. Privacy-sensitive sonuçlar açık authorization olmadan kullanıcı/workspace'ler arasında paylaşılamaz. Cache invalidation ve expiry tanımlanmalıdır.

### 5.5 Local model kaynak kontrolü

Local inference da resource management kapsamındadır. RAM/VRAM, gözlemlenebilen CPU/GPU kullanımı, inference concurrency, queue length ve execution time izlenip sınırlandırılmalıdır. API quota olmaması local modelin kaynakları tüketemeyeceği anlamına gelmez.

### 5.6 Gerekli telemetry

Aşağıdaki metrikleri teşhis etmeye yetecek structured telemetry sağlanmalıdır:

- Input/output token tahminleri ve provider-reported usage.
- Layer ve source bazında context boyutu.
- Truncation ve summarization event'leri.
- Cache hit/miss ve deduplication.
- Queue wait ve inference latency.
- Provider throttling ve retry sayıları.
- Active concurrency ve cancellation.
- Context compilation failure ve budget overrun.

Telemetry secret veya gereksiz sensitive content kaydetmemelidir. Kalıcı diagnostic retention gerekmiyorsa geçici diagnostics tercih edilmelidir.

## 6. Multi-tab ve Tab Agent modeli

Tab tracking, conversation lifecycle, Agent lifecycle ve Task lifecycle birbirinden ayrıdır. Her açık tab için sürekli çalışan Agent veya model process'i bulunmaz.

- Tab açıldığında yalnızca hafif lifecycle/observation metadata'sı izlenebilir; kullanıcı sohbet başlatmadıysa Agent oluşturulmaz.
- Kullanıcı tab'da sohbet başlatınca o tab/conversation scope'una bağlı mantıksal Agent oluşturulur.
- Kullanıcı henüz görev vermediyse Agent DORMANT kalır; ağır worker, sürekli polling veya gereksiz inference çalışmaz.
- Açık görev talimatı geldiğinde task oluşturulur/bağlanır, gerekli capability ve execution worker'ları talep üzerine tahsis edilir.
- Task tamamlanınca Agent dormant duruma dönebilir. Task beklemeye alınmış veya uzak ortamda devam ediyorsa Agent'ın aktif tutulması gerekmez.
- Tab kapanması, task'ın otomatik iptali anlamına gelmez. Task'ın tab'a bağımlılığı ve execution session durumu kontrol edilir; bağımsız remote task devam edebilir.
- Kullanıcı açıkça iptal ettiğinde cancellation Task Runtime'a propagate edilir; dış ortamın gerçekten durduğu ayrıca doğrulanır.

Tab Agent yalnızca yetkilendirilmiş tab/session scope'unda gözlem ve eylem yapabilir. Bir tab üzerindeki UI eylemleri tab lease/lock ve observation freshness kontrolü kullanır. Aynı tab üzerinde çakışan eylemler engellenir; farklı execution environment'lardaki bağımsız işler paralel yürütülebilir.

Tek bir model runtime birden fazla mantıksal Agent'a hizmet verebilir. Dormant Agent için ayrı thread/process/LLM session gerekmez. Multi-tab çalışma browser permission, origin restriction, user approval ve mevcut extension security boundary'lerine uymalıdır. Tüm tab'lara erişim izni sessizce genişletilemez.

## 7. Event ve task coordination contract'ları

Agent'lar ve runtime bileşenleri versioned, typed message/event contract'larıyla iletişim kurar. Task lifecycle kalıcıdır ve Agent/tab lifecycle'ından bağımsızdır.

Task kaydı en azından şu alanları desteklemelidir: task_id, parent_task_id, workflow_id, goal, acceptance_criteria, state, priority, deadline, resource_budget, required_capabilities, dependency references, assigned worker/agent, execution_session_id, checkpoint_ref, idempotency metadata, cancellation state, result/artifact/evidence references ve created/updated timestamps.

Task state machine en azından Created, Planned, Ready, Queued, Assigned, Running, WaitingExternal, WaitingUser, Blocked, Checkpointing, Recovering, Succeeded, Failed, Cancelled ve TimedOut durumlarını temsil edebilmelidir. Geçişler tanımlı olmalı; terminal state'ten yeniden açma açık recovery/new-attempt semantiği gerektirir.

Coordination şu özellikleri desteklemelidir:

- Dependency-aware workflow/DAG scheduling.
- Heartbeat/lease expiry ve worker reassignment.
- Durable checkpoint ve restart recovery.
- Deadline, priority, fair scheduling ve resource admission.
- Cancellation propagation ve external execution reconciliation.
- Bounded retry, timeout, circuit breaker ve failure isolation.
- Side-effecting operation'lar için idempotency key ve operation journal.
- UI/browser tab ile remote execution session ownership ayrımı.
- Conflict detection ve resolution.
- Provenance içeren result/artifact aggregation.

Event schema'ları versioned olmalıdır. Event teslimatı ve dış sistem yan etkileri için exactly-once varsayılmaz; deduplication, idempotency ve reconciliation uygulanır. Değişiklikler compatibility'yi korumalı veya açık migration/adapter içermelidir.

**Task Event sıralaması (normatif):** task_id taşıyan her Event için sequence, ilgili Task'ın Event Store geçmişinde 1'den başlayan, kesintisiz ve monoton artan mantıksal sıra numarasıdır. Append işlemi aynı SQLite write transaction içinde mevcut MAX(sequence) + 1 değerini zorunlu kılar; boşluk, tekrar veya geriye gidiş reddedilir. Bu değer Task timeline devam imleçleri ile checkpoint/operation event referanslarının ortak sırasıdır. Aynı Task içindeki parent_event_id ve causation_id hedefleri daha küçük sequence taşımalıdır. Farklı Task'lar arasındaki causal ilişkilerde Task-local sequence değerleri karşılaştırılmaz; açık causal referans ve Event Store append sırası kullanılır. Task dışı Event sequence alanları bu Task-local sözleşmeye tabi değildir.

### 7.1 Harness: uçtan uca görev yürütme sözleşmesi

Harness, yeni bir bağımsız subsystem değildir. Agent Runtime, Supervisor, Durable Task Runtime, Execution Environment Runtime, Policy Runtime, Resource Governor, Context Engine ve Event Store'un uçtan uca çalışma sözleşmesidir. Amacı bir hedefi planlanabilir, sınırlandırılmış, yürütülebilir, kurtarılabilir ve kanıtla doğrulanabilir iş akışına dönüştürmektir.

Normatif akış:

1. **Task contract:** Kullanıcı hedefi, kapsam/non-goals, acceptance criteria, izinler/onay gereksinimleri, deadline ve resource budget kaydedilir. Belirsiz veya yüksek etkili eylem kullanıcı netleştirmesi/onayı olmadan yürütülmez.
2. **Plan:** Supervisor bağımlılıkları ve paralelleştirilebilir işleri önerir. Plan, Task Runtime tarafından doğrulanıp durable workflow/task graph olarak kaydedilmeden yürütmeye alınmaz.
3. **Admission:** Policy Runtime yetkiyi; Resource Governor kaynak kapasitesini; Task Runtime dependency/lease koşullarını ayrı ayrı değerlendirir. Birinin olumlu sonucu diğerinin yerine geçmez.
4. **Assignment:** Task Runtime task/attempt/worker ownership kaydeder. Agent Runtime uygun mantıksal Agent ve on-demand worker'ı sağlar. Aynı tab'da birden fazla Agent bulunabilir; ortak kaynaklar ayrıca arbitration gerektirir.
5. **Execution:** Agent yalnızca kendisine atanmış task, capability, workspace ve resource scope içinde çalışır. Bütün dış etkiler Execution Adapter ve Policy Runtime sınırından geçer.
6. **Evidence:** Tool/test/build sonuçları, exit status, artifact hash/ref, source/provenance, operation_id ve ilgili task/attempt kimlikleriyle kaydedilir.
7. **Independent verification:** İşin yazarı olan Agent kendi çıktısını tek başına onaylayamaz. Kabul kriterleri, mümkün olduğunda ayrı verifier/test runner ve gerçek execution evidence ile kontrol edilir. Test çalıştırılamadıysa sonuç not_verified; test başarısızsa failed; kanıt yetersizse inconclusive olarak kalır.
8. **Commit/recovery:** Task Runtime yalnızca sözleşmede izin verilen ve precondition koşulları karşılanan state geçişlerini commit eder. Başarısızlıkta önce operation ve remote state reconcile edilir; güvenli ise checkpoint'ten devam edilir, değilse kullanıcıya/escalation'a gidilir.

Harness'ın tamamlandı demesi için tüm zorunlu acceptance criteria karşılanmalı, gerekli doğrulama kanıtı mevcut olmalı, bekleyen side-effect veya bilinmeyen execution sonucu kalmamalı ve task terminal state'i Task Runtime tarafından commit edilmiş olmalıdır. Agent'ın doğal dildeki 'bitti' beyanı kanıt değildir.

### 7.1.1 Task lifecycle ve verification outcome sözleşmesi

Task lifecycle ile kabul kriterlerinin doğrulama sonucu ayrı domain alanlarıdır; birbirinin yerine kullanılamaz. Task Runtime yalnızca task state'inin, Verification sonucu ise her acceptance criterion için kaydedilen doğrulama kaydının sahibidir. Her criterion kaydı en az criterion_id, status, evidence_refs, verifier_id, checked_at ve gerekirse reason/error_code taşır.

**Task state geçişleri (normatif):**

| Mevcut state | İzin verilen sonraki state'ler |
|---|---|
| Created | Planned, Cancelled |
| Planned | Ready, Blocked, Cancelled |
| Ready | Queued, Blocked, Cancelled, TimedOut |
| Queued | Assigned, Blocked, Cancelled, TimedOut |
| Assigned | Running, Queued, Blocked, Cancelled, TimedOut |
| Running | WaitingExternal, WaitingUser, Blocked, Checkpointing, Recovering, Succeeded, Failed, Cancelled, TimedOut |
| WaitingExternal / WaitingUser | Ready, Running, Blocked, Cancelled, TimedOut |
| Blocked | Ready, Failed, Cancelled, TimedOut |
| Checkpointing | Running, Recovering, Failed, Cancelled, TimedOut |
| Recovering | Ready, Running, Blocked, Failed, Cancelled, TimedOut |
| Succeeded / Failed / Cancelled / TimedOut | Geçiş yok; terminal |

Her geçiş Task Runtime tarafından mevcut state, attempt/lease/fencing token, deadline, dependency ve policy precondition'ları doğrulanarak commit edilir. Geçersiz veya stale transition reddedilir ve domain state'i değiştirmez. Transient attempt hatası task'ı terminal Failed yapmak zorunda değildir; güvenli reconciliation sonrası Recovering → Ready/Running akışıyla yeni attempt başlatılabilir. Kalıcı hata veya tüketilmiş retry/deadline bütçesi terminal Failed/TimedOut sonucuna götürür. Terminal task yeniden açılmaz; yeni task önceki task'a açık ilişki taşır.

**Verification outcome (task state'inden bağımsız):**

- `not_started`: Doğrulama henüz başlatılmadı.
- `pending`: Doğrulama sürüyor.
- `passed`: İlgili zorunlu criterion için beklenen evidence elde edildi ve kontrol geçti.
- `failed`: Criterion kontrolü çalıştırıldı ve başarısız oldu.
- `inconclusive`: Kontrol/evidence belirsiz veya yetersiz; başarı ya da başarısızlık kanıtlanamadı.
- `not_run`: Kontrol çalıştırılmadı; gerekçe zorunludur.

Status hem criterion seviyesinde hem task aggregate seviyesinde tutulur. Aggregate `passed` ancak bütün zorunlu criterion'lar `passed` ise verilebilir. `inconclusive` veya `not_run`, `passed` olarak yükseltilemez. `blocked` bir task lifecycle state'idir; verification status değildir. Execution başarısızlığı task'ı Failed yapabilir ancak verification sonucu ayrıca kaydedilir.

Task yalnızca bütün zorunlu acceptance criteria bağımsız/uygun evidence ile `passed` olduğunda, side-effect'ler reconcile edildiğinde ve bilinmeyen execution sonucu kalmadığında `Succeeded` olabilir. Testin çalıştırılamaması, atlanması veya ortamın erişilememesi başarı değildir; ilgili criterion `not_run` veya `inconclusive` kalır ve task tamamlanma koşulunu karşılamaz. Agent assertion tek başına verification evidence değildir.

### 7.2 Tekil state sahipliği ve geçiş kuralları

| Veri / karar | Tekil sahibi | Diğer bileşenlerin rolü |
|---|---|---|
| Task/workflow state, DAG, attempt, lease, checkpoint | Durable Task Runtime | Supervisor komut/koordinasyon yapar; Agent state'i doğrudan değiştiremez |
| Agent identity/lifecycle/private memory | Agent Runtime | Supervisor assignment ve lifecycle komutlarını koordine eder |
| Kaynak admission, reservation ve release | Resource Governor | Task Runtime admission sonucunu uygular; Governor policy izni vermez |
| Inference dispatch, provider quota ve token budget | Context & Token Economy / Inference Scheduler | Resource Governor donanım/harici kaynak kapasitesi sağlar |
| Authorization ve risk kararı | Policy Runtime | Hiçbir Agent/Supervisor bu kararı override edemez |
| Execution session ve adapter operation sonucu | İlgili Execution Adapter, Task Runtime tarafından journal edilir | Supervisor sonuçları koordine eder; Event Store kayıt/dağıtım sağlar |
| Event ordering ve durable event history | Event Runtime / Event Store | Domain owner state transition event'ini üretir |

Bir domain state için iki authoritative writer bulunamaz. Supervisor, Agent veya adapter Task Runtime repository'sine doğrudan yazamaz; komut/contract üzerinden talepte bulunur. Resource reservation, task lease ve browser tab lease farklı kaynakların farklı kilitleridir; birbirinin yerine kullanılamaz.

### 7.3 Event ve persistence tutarlılığı

Her domain state değişikliği, onu açıklayan immutable domain event ve gerekiyorsa outbox delivery kaydı aynı transactional consistency boundary içinde commit edilmelidir. Aynı SQLite/database kullanıldığında tek transaction; bu transaction içinde (1) domain owner's state update, (2) Event Store'un append-only event history kaydı ve (3) ayrı transport gerekiyorsa outbox delivery row bulunur. Böylece state commit olup event kaydının eksik kalması veya event kaydı olup state'in commit olmaması engellenir.

**Event Store ile Outbox farklı sorumluluklardır:** Event Store kalıcı domain event geçmişidir; Outbox yalnızca bu commit edilmiş event'in harici broker/transport'a güvenilir teslimatını takip eder. Outbox event history'nin ikinci kopyası veya yeni bir authoritative event store değildir. Dispatcher outbox kaydını en az bir kez yayınlar; broker acknowledgment sonrasında delivery durumunu günceller. Consumer'lar event_id ve aggregate sequence/cursor ile deduplicate ve ordering kontrolü yapar. Outbox kaydı delivery ve tanımlı retention koşulları sağlanmadan silinmez. Harici transport yoksa yalnızca Event Store kullanılabilir; gereksiz outbox zorunlu değildir.

Event consumer'ları duplicate ve out-of-order teslimatı tolere etmelidir; ordering yalnızca tanımlı aggregate/task sequence ve causation metadata üzerinden değerlendirilir. Event Store task state'ini ikinci kez sahiplenmez; event projection'ları yeniden üretilebilir read model'dir. Transaction başarısızsa state, event ve outbox kaydı birlikte görünmez. Yayın başarısızsa outbox'tan tekrar denenir; side-effecting execution yeniden çalıştırılmaz. Consumer projection güncellemesi kendi idempotent transaction/cursor sınırında commit edilir.

### 7.4 Multi-agent koordinasyonu ve ortak kaynak arbitration

Agent-to-agent mesajları versioned typed envelope taşır: message_id, sender_agent_id, recipient/route, task_id, correlation_id, causation_id, schema_version, expiry/deadline ve payload_ref/payload. Mesaj teslimatı en az bir kez olabilir; receiver deduplication yapar. Agent'lar birbirlerinin private memory veya mutable state'ini doğrudan değiştiremez.

Paralel görevler açık dependency DAG ile ilişkilendirilir. Aynı dosya/worktree, terminal, browser tab, notebook kernel veya execution session üzerinde çakışan write/action riskinde exclusive lease; güvenli read-only erişimde paylaşımlı lease kullanılabilir. Lease; resource_id, owner, fencing_token, expiry ve scope taşır. Dosya değişiklikleri mümkünse ayrı worktree/branch veya staging alanında izole edilir; ortak alana entegrasyon kontrollü merge/review adımıdır. Browser tab UI action'ları aynı tab lease'i altında serialize edilir; salt gözlem bile freshness/version kontrolüne tabidir.

Kilit alınamıyorsa Agent bekler, başka bağımsız task seçilir veya plan yeniden düzenlenir; kilit atlanmaz. Lease kaybı sonrası eski worker'ın gecikmiş write/action'ı fencing token ile reddedilir. Deadlock önlemek için çoklu resource acquisition sıralaması deterministik olmalı; deadline/lease expiry ve bounded wait uygulanmalıdır.

### 7.5 Execution Adapter operation ve failure sözleşmesi

Her adapter operation sonucu en az şu ayrımı sunmalıdır: succeeded, failed, rejected, timed_out, cancelled, session_lost, conflict, outcome_unknown, unsupported. Sonuç; operation_id, idempotency_key (uygunsa), session/resource version, start/end time, exit status, artifact/evidence refs ve structured error ile ilişkilendirilir.

cancel isteği, dış sistemin gerçekten durduğunu kanıtlamaz. Adapter stop confirmation veya reconcile sonucu sağlamadıkça task cancellation_pending/beklemede kalır. Session kaybında adapter önce attach/reconcile kabiliyetini kullanır; execution sonucu bilinmiyorsa side-effecting operation tekrar başlatılmaz. Capability keşfi çalışma zamanında doğrulanır; VS Code Web ile Codespaces gibi farklı ortamlara aynı terminal/build/test kabiliyeti varsayılmaz.

### 7.6 Verification ve evidence seviyeleri

Evidence sınıfları birbirinden ayrılır:

- **Agent assertion:** Agent'ın yaptığı açıklama; tek başına doğrulama değildir.
- **Inspection evidence:** Diff, dosya hash'i, yapılandırma veya statik inceleme çıktısı.
- **Execution evidence:** Gerçek komut/tool/test çalıştırma sonucu, exit status ve runtime kimliği.
- **Independent verification:** Ayrı test/verifier sürecinin acceptance criteria'ya göre sonucu.
- **Human approval:** Yalnızca kullanıcı onayı gereken karar/eylemler için açık onay kaydı.

Her acceptance criterion için beklenen evidence türü önceden belirtilmelidir. Mock/simülasyon gerçek browser/provider/remote runtime davranışının kanıtı değildir. Testin atlanması, timeout veya ortamın erişilememesi başarıya çevrilemez. Criterion ve aggregate verification status'ları §7.1.1'deki enum ve kurallara uyar; task lifecycle state'ine dönüştürülmez. Nihai task state'i Task Runtime'a, verification outcome'u ise criterion/evidence kayıtlarına aittir.

### 7.7 Policy freshness ve execution fencing

Policy kararı immutable decision reference olarak kaydedilir; decision, principal, action schema/version, normalize edilmiş argument hash'i, resource scope, observation version/hash'i ve policy version'a bağlıdır. Execution boundary'de bu değerler güncel resource lease/fencing token ve son observation ile karşılaştırılır. Tab navigation, origin değişimi, DOM/accessible-tree version değişimi, workspace revision değişimi veya lease devri action'ı stale yapabilir. Stale action reddedilir; yeniden observe → validate → authorize döngüsü gerekir. Kullanıcı onayı belirli action/argument/scope için geçerlidir; başka action'a genellenemez.

### 7.8 Retry, deadline ve recovery kararları

Retry policy hata sınıfı ve operation semantics'e göre belirlenir. Validation/policy denial, unsupported capability ve kalıcı input hataları otomatik retry edilmez. Transient provider/transport hataları bounded exponential backoff + jitter kullanabilir. Her task için max_attempts, absolute deadline ve toplam retry budget birlikte uygulanır; tek tek timeout'lar toplam deadline'ı aşamaz. Provider inference retry, task retry ve external side-effect retry ayrı politikadır.

Worker/Agent yeniden atandığında eski attempt fencing token'ı geçersizleşir. Recovery sırası: durable checkpoint'i oku → operation journal'daki belirsiz işlemleri bul → remote state reconcile et → güvenli devam noktası belirle → yeni attempt/lease oluştur → devam et. Reconciliation mümkün değilse veya side-effect sonucu güvenle belirlenemiyorsa otomatik tekrar yerine outcome_unknown/blocked ve insan kararı kullanılır. Tab kapanması bağımsız task'ı iptal etmez; task'ın tab'a bağımlı adımı için geçerli execution session/authorization yoksa güvenli beklemeye alınır.

### 7.9 Context Graph canonical model ve edge semantics

Graph node türleri typed registry ile yönetilir. Çekirdek türler: User, Workspace, Goal, Task, Agent, BrowserTab, Page, Conversation, Context, Model, Observation, ToolInvocation, ExecutionSession, Evidence, Artifact ve MemoryRecord. Her node node_id, node_type, schema_version, canonical_ref, scope ve lifecycle metadata taşır. canonical_ref ilgili domain repository'deki authoritative kayda gider.

Edge'ler yönlü ve typed'dır; edge_id, edge_type, from_node, to_node, scope, valid_from/valid_to, observed_at, source_ref, evidence_grade, schema_version ve gerektiğinde supersedes_edge_id taşır. belongs_to, derived_from, observed_in, assigned_to, depends_on, caused_by, supports, contradicts, references ve produced farklı semantiklere sahiptir. Her edge türü yön, cardinality, cycle allowance ve deletion davranışı tanımlar. observed_at sistemin ilişkiyi öğrendiği zamanı; valid_from/valid_to ilişkinin geçerli olduğu aralığı ifade eder. Bilinmeyen zaman null kalır; timestamp event causal ordering yerine geçmez.

Graph projection event/domain değişikliklerinden idempotent consumer'larla güncellenir. Projection checkpoint'i son aggregate sequence/event cursor'ını tutar; duplicate event duplicate edge/node üretmez. Sequence gap varsa ilgili projection stale/incomplete işaretlenir; eski event yeni durumu overwrite edemez. Rebuild canonical repository ve retained events/artifacts'tan deterministik yapılabilir. Graph query read model/snapshot version döndürür; kritik policy/execution kararı canonical owner'dan güncel doğrulama alır.

Scope/permission filtresi graph query planının zorunlu parçasıdır. Traversal depth, result count, time budget ve edge fanout sınırlandırılır; cycle için visited-set/depth limit kullanılır. Retrieval node/edge provenance ve canonical reference döndürür. Provenance olmayan graph fact güvenilir evidence sayılmaz.

### 7.10 Memory consistency ve derived-data invalidation

Memory record'ları immutable version'lanır; her kayıt memory_id, scope_type/scope_id, record_version, record_type, normalized claim/content, source/evidence refs, created_at, observed_at, biliniyorsa valid_from/valid_until, evidence grade, status, created_by ve supersedes/retracts ilişkilerini taşır. observed_fact, user_instruction/preference, decision, hypothesis/inference ve summary ayrılır; çıkarım gözlem gibi saklanamaz.

Write path: scope/permission doğrula → source/evidence doğrula → normalize et → idempotency ile deduplicate et → immutable version ekle → memory event'i aynı persistence consistency boundary içinde yaz → graph/search/summary/embedding projection'larını invalidate/queue et. Önceki kayıt sessizce overwrite edilmez; düzeltme supersede/retract ilişkisiyle yazılır. Aynı idempotency key duplicate üretmez.

Aynı scope/subject/predicate için çelişkili aktif claim'ler conflict set'e alınır. Çözüm authority/directness, explicit user correction, evidence quality, scope match ve freshness üzerinden değerlendirilir; yalnızca en yeni timestamp kazanmaz. Güvenli çözülemeyen çelişki conflicted/uncertain kalır ve clarification/abstention gerektirir. Scope hiyerarşisi agent-local → task → workspace/project → global şeklindedir; üst scope'a promotion açık policy/provenance kontrolü gerektirir. Read, write, share ve delete ayrı authorization kararlarıdır.

Retention record type, scope ve policy'ye göre belirlenir; tek evrensel TTL yoktur. Silme isteği ayrı authorization kontrolünden geçer. Kabul edildiğinde önce memory_id/version/scope ve deletion policy referansını içeren, içerik veya secret taşımayan tombstone commit edilir; tombstone read path'te derhal deny/filtered sonucu doğurur. Ardından canonical aktif içerik, summary, graph/search/cache projection ve referanssız artifact'lar deletion workflow ile temizlenir. Projection temizliği tamamlanana kadar tombstone filtresi zorunludur; asenkron temizlik eski içeriği sorgulanabilir hale getiremez. Normal düzeltmeler immutable version ekler; silme ise açıkça yetkilendirilmiş lifecycle exception'ıdır: içerik/payload silinebilir veya tanımlı crypto-erasure mekanizmasıyla erişilemez kılınabilir, ancak içerik taşımayan minimal tombstone ve gerekli denetim kaydı korunur.

Backup'lar immutable olabilir ve içeriği anında fiziksel olarak değiştirmek mümkün olmayabilir. Bu nedenle deployment, backup retention için sonlu azami süre ve silme talebinden backup setlerinin sona ermesine kadar izin verilen azami gecikmeyi açıkça belirlemelidir. Restore edilen backup, tombstone replay ve deletion reconciliation tamamlanmadan hiçbir read/write trafiğine açılmaz. Sıkı/derhal fiziksel silme gereksinimi varsa, bunu sağlayacak backup imhası veya doğrulanabilir crypto-erasure tasarımı deployment öncesinde seçilip kanıtlanmalıdır; yalnızca tombstone bulunması backup içindeki byte'ların fiziksel silindiği anlamına gelmez. Tombstone'lar, içeriği barındırabilecek bütün backup setleri sona erene kadar korunur.

Summary ve embedding canonical memory değildir; kaynak record version'ına bağlı derived data'dır. Kaynak değiştiğinde/silindiğinde dependent projection invalidated/refresh queue'ya alınır; stale projection güncel gerçek gibi sunulamaz.

### 7.11 Observability ve distributed tracing

Her kullanıcı isteği/workflow trace_id, her işlem span_id taşır. correlation_id business workflow ilişkilendirmesi; causation_id tetikleyen event/command; parent_span_id teknik trace hiyerarşisidir. Task, attempt, agent, execution_session, operation ve event ID'leri ayrı domain kimlikleridir; birbirinin yerine kullanılmaz. Trace context event, queue, agent handoff ve adapter sınırlarında propagate edilir; bir workflow birden fazla trace içerebilir.

Structured log alanları timestamp, severity, component, event_name, trace_id, span_id, correlation_id, causation_id, task_id, attempt_id, agent_id, execution_session_id, operation_id, outcome ve stable error_code'u destekler. Prompt, conversation, DOM, source file, credential, cookie, authorization header ve kişisel içerik varsayılan olarak loglanmaz. Metrics düşük cardinality'li olmalıdır; task_id, agent_id, URL ve dosya yolu metric label olamaz.

Temel sinyaller: queue depth/age, task state transition, lease expiry/reassignment, adapter latency/error/outcome_unknown, cancellation latency, event/outbox lag, persistence busy/transaction latency, migration/backup/restore failure, graph projection lag/query latency, memory conflict/stale rate, context/token budget ve resource saturation. SLO eşikleri baseline ölçümünden sonra belirlenir; keyfi hedef konmaz.

OpenTelemetry uyumlu semantic contract tercih edilebilir; collector/backend zorunlu değildir. Üretim exporter'ı veya dış telemetry hedefi onaysız eklenmez. Diagnostics varsayılan olarak geçici, session-scoped/in-memory olmalıdır; kalıcı retention ancak süre, erişim, redaction ve deletion policy ile ayrıca tanımlanır. Security audit ayrı ve bütünlük korumalı kalır; normal telemetry audit yerine geçmez. Telemetry pipeline arızası task state veya authorization'ı bozmaz.

### 7.12 Persistence schema evolution, backup ve recovery

Her migration monotonik version/ID, checksum, precondition ve postcondition taşır. Migration runner tekrar çalıştırmayı güvenle destekler veya yarım kalmış migration'ı tespit edip fail closed olur. Migration ancak postcondition doğrulandıktan sonra applied işaretlenir.

Expand-contract: önce uyumlu yeni yapı ekle; eski/yeni sürümün birlikte çalışabildiği ara sürüm kullan; backfill'i küçük, checkpoint'li, idempotent batch'lerle yap; row count/hash/invariant doğrula; okumayı yeni yapıya geçir; eski alanı rollback penceresi kapandıktan sonra kaldır. Geri döndürülemez transform öncesi doğrulanmış backup/restore planı gerekir. Schema uyumsuzluğunda read-only/fail-closed davran; sessiz veri kaybı kabul edilmez.

Backup metadata DB snapshot ID, schema version, timestamp, integrity hash, artifact manifest ve retention class taşır. Her deployment sonlu backup retention süresi, deletion propagation için azami gecikme ve uygulanacak fiziksel/cryptographic erasure yöntemini tanımlamalıdır; bu değerler mimari geneli için keyfi sabitlenmez. Restore sırası: izole restore → schema/integrity validation → artifact reference verification → tombstone replay ve backup'tan geri gelen silinmiş içeriklerin yeniden silinmesi → projection rebuild/watermark verification → deletion completion check → read/write enablement. Backup alınmış olması restore edilebilirlik kanıtı değildir; restore drill gerekir. RPO/RTO deployment gereksinimi ve ölçümle belirlenir. DB/artifact store atomik değildir: immutable artifact hash doğrulaması sonrası DB referansı commit edilir; orphan cleanup gecikmeli reference scan ile yapılır.

## 8. Güvenlik, reliability ve correctness invariants

Aşağıdaki mimari invariants kolaylık veya performans için zayıflatılamaz:

1. Model tarafından üretilen action authorization değildir.
2. Tool execution her zaman schema validation ve policy enforcement'tan geçer.
3. Browser action'ları yetkili tab/origin scope'una ve yeterince güncel observation'a bağlıdır.
4. Agent'lar arası iletişim typed contract kullanır; sınırsız shared-state mutation yoktur.
5. Event ve türetilmiş artifact'lar uygun provenance ve causal reference'ları korur.
6. Secret ve sensitive content log/telemetry'den redakte edilir.
7. Retry idempotency ve side-effect sınırlarına uyar.
8. Cancellation execution chain boyunca propagate edilir.
9. Bilinmeyen veya erişilemeyen internal state gerçekmiş gibi çıkarılamaz; unknown olarak raporlanır.
10. Başarısız veya tamamlanmamış işlem başarılı raporlanamaz.
11. Açıkça onaylanmadıkça migration sırasında çalışan mevcut davranış ve backward compatibility korunur.
12. Security audit mekanizmaları genel event history'den ayrı tutulur.
13. Task/workflow state için tek authoritative writer Durable Task Runtime'dır; Supervisor koordinasyon yapar, state sahipliğini çoğaltmaz.
14. State + domain event aynı transaction/outbox garantisiyle tutarlı yayımlanır; consumer duplicate teslimata dayanıklıdır.
15. Worker lease/fencing token olmadan stale worker sonucu task veya ortak resource state'ini değiştiremez.
16. Execution boundary'de policy, observation freshness ve resource ownership yeniden doğrulanır.
17. Harness başarısı Agent assertion'ına değil, acceptance criteria'ya bağlı gerçek evidence ve bağımsız doğrulamaya dayanır.
18. Aynı tab içindeki Agent'lar ortak UI kaynaklarını kontrolsüz eşzamanlı kullanamaz; kaynak arbitration zorunludur.
19. Context Graph canonical domain state'in sahibi değildir; graph projection rebuildable ve provenance taşıyan read model'dir.
20. Memory write immutable/versioned, scope-authorized ve evidence-linked olmalıdır; unresolved conflict gizlenemez.
21. Summary, embedding ve graph/search index derived data'dır; kaynak version ve deletion lifecycle'ına bağlıdır.
22. Trace/correlation/domain ID'leri ayrıdır; metrics cardinality ve telemetry data minimization kuralları uygulanır.
23. Telemetry core authorization/task state'in authoritative kaynağı değildir; telemetry arızası domain state'i bozmaz.
24. Schema migration versioned, checksum'li, idempotent/restart-safe ve expand-contract uyumlu olmalıdır.
25. Backup başarı iddiası restore/integrity doğrulaması olmadan yapılamaz; deletion tombstone'ları restore sonrasında da uygulanır.
26. DB ile artifact store arasında atomiklik varsayılmaz; immutable artifact + verified reference protokolü kullanılır.
27. Task lifecycle state ile verification outcome ayrı tutulur; Succeeded yalnızca zorunlu criterion'ların tümü passed ve side-effect reconciliation tamam ise commit edilir.
28. Domain state, Event Store kaydı ve gerekiyorsa outbox kaydı tek transaction boundary içinde commit edilir; Outbox Event Store'un ikinci kopyası değildir.
29. Memory deletion tombstone'u read path'te derhal erişimi engeller; backup retention ve restore sonrası deletion replay tamamlanmadan veri yeniden açılmaz.

## 9. Önerilen mantıksal paket yapısı

Bu bir hedef yönelimidir; tüm dosyaları hemen oluşturma veya boş scaffolding ekleme talimatı değildir.

```text
core/
  domain/
    ids.py
    entities.py
    events.py
    tasks.py
    contexts.py
    observations.py
    artifacts.py
  contracts/
    agent.py
    model.py
    tool.py
    retrieval.py
    browser.py
    media.py
    event_store.py
    context_store.py
  runtime/
    core_runtime.py
    agent_runtime.py
    task_runtime.py
    workflow_runtime.py
    execution_session.py
    event_runtime.py
    lifecycle.py
  orchestration/
    supervisor.py
    scheduler.py
    task_graph.py
    coordination.py
    recovery.py
    checkpoint_manager.py
  context/
    context_engine.py
    graph.py
    compiler.py
    memory.py
    provenance.py
  capabilities/
    registry.py
    invocation.py
    executor.py
  execution/
    environment.py
    sessions.py
    adapters/
      browser.py
      remote_workspace.py
      notebook.py
      local_runtime.py
      maps_research.py
      media.py
  intelligence/
    model_registry.py
    inference_router.py
    local_runtime.py
    cloud_adapter.py
    classifiers.py
    embeddings.py
    rerankers.py
  resources/
    governor.py
    admission.py
    backpressure.py
    fairness.py
    bulkheads.py
  policy/
    authorization.py
    risk.py
    validation.py
  persistence/
    sqlite.py
    migrations/
    repositories/
  economy/
    token_budgeter.py
    token_counter.py
    rate_limiter.py
    inference_scheduler.py
    cache_manager.py
    retry_policy.py
    concurrency_manager.py
```

Paket isimleri ve dile özgü yapı repository incelemesinden sonra değişebilir; mimari sınırlar ve gereksinimler korunmalıdır.

## 10. Aşamalı uygulama stratejisi

Uygulama dependency sırasına göre ilerlemelidir. Büyük rewrite yapılmamalı ve gelecekteki her subsystem için hemen boş dosyalar oluşturulmamalıdır.

### Phase 0 — Repository ve compatibility assessment

- Gerçek age_new repository, mevcut kod, testler, runtime sınırları ve güvenlik davranışları incelenir.
- Mevcut bileşenlerin hangilerinin korunacağı, adapter ile taşınacağı veya değiştirileceği belirlenir.
- Baseline test ve gözlemlenebilir davranış kaydedilir.
- Mevcut bileşenlerden hedef contract'lara migration map çıkarılır.

**Çıkış kriteri:** Repository baseline ve migration riskleri belgelenmiştir; hiçbir mevcut davranış kanıtsız varsayılmaz.

### Phase 1 — Domain model ve contracts

- Stable identifier ve entity sınırları tanımlanır.
- Typed event/task/context model'leri tanımlanır.
- Agent, model, tool, browser, retrieval ve persistence contract'ları tanımlanır.
- Schema/versioning ve serialization kuralları tanımlanır.

**Çıkış kriteri:** Domain/contracts odaklı unit testlere ve validation kurallarına sahiptir; gereksiz provider dependency içermez.

### Phase 2 — Event ve persistence foundation

- Event envelope ve ordering semantics uygulanır.
- Durable event, task/workflow state ve domain repository'leri uygulanır.
- Checkpoint, operation journal, migration, transaction boundary ve recovery/reconciliation davranışı eklenir.
- Security audit ayrı tutulur.

**Çıkış kriteri:** Persistence ve event ordering test edilmiştir; restart/recovery ve compatibility davranışı kanıtlanmıştır.

### Phase 3 — Context Engine ve provenance

- Context identity ve graph ilişkileri uygulanır.
- Scoped memory interface'leri eklenir.
- Evidence/provenance referansları eklenir.
- Context retrieval ve assembly contract'ları uygulanır.

**Çıkış kriteri:** Context scope, identity ayrımları, provenance ve retrieval davranışları hedefli testlerden geçer.

### Phase 4 — Context & Token Economy

- Context compiler ve budgeter uygulanır.
- Tokenizer/provider usage adapter'ları eklenir.
- Model Registry, local/cloud ModelProvider adapter'ları ve capability metadata'sı tanımlanır.
- Resource Governor ile CPU/RAM/VRAM ve inference concurrency bütçeleri bağlanır.
- Rate-limit-aware scheduling ve concurrency control uygulanır.
- Güvenli cache/deduplication ve idempotent retry eklenir.
- Cancellation ve telemetry eklenir.

**Çıkış kriteri:** Request başına budget enforce edilir; throttling, cancellation, retry ve cache davranışları deterministik testlerle kapsanır.

### Phase 5 — Agent Runtime ve Supervisor

- On-demand Agent lifecycle (TAB_IDLE → conversation ile DORMANT → task ile ACTIVE) uygulanır.
- Durable Task/Workflow Runtime, task graph, checkpoint ve recovery scheduler'ı uygulanır.
- Event-driven Supervisor coordination eklenir.
- Lease, ownership, deadline ve cancellation propagation eklenir.

**Çıkış kriteri:** Birden fazla agent shared-state corruption, duplicate ownership veya unbounded polling olmadan koordine edilebilir.

### Phase 6 — Browser/daemon integration ve Tab Agent'lar

- Mevcut browser ve daemon bileşenleri adapter üzerinden entegre edilir.
- Tab lifecycle tracking ile on-demand Tab Agent lifecycle ayrıştırılır.
- Tab'ın görev başlatma/izleme arayüzü olduğu, task'ın ise bağımsız yaşadığı doğrulanır.
- Permission, origin, freshness ve audit sınırları korunur.
- Compatibility testleriyle aşamalı migration yapılır.

**Çıkış kriteri:** Desteklenen mevcut workflow'lar çalışmaya devam eder; tab isolation ve policy enforcement doğrulanır.

### Phase 7 — Genişletilebilir capability entegrasyonları

Somut ve onaylanmış kullanım ihtiyacı olduğunda eklenir:

- Model-native tool calling
- Web Search
- MCP
- RAG/retrieval provider'ları
- Multimodal provider'lar
- Remote workspace/IDE (ör. Codespaces), notebook/compute (ör. Colab), maps/research ve media execution adapter'ları
- Local model backend'leri, classifier/embedding/reranker ve küçük LLM capability'leri
- Ek browser/model backend'leri

**Çıkış kriteri:** Her entegrasyon Core contract'larına uyar ve Policy Runtime veya Tool Executor'ı atlayamaz.

### Final validation stage

Software phase'leri tamamlandıktan sonra geniş integration, performance, stress, resource ve reliability validation yapılır. İlgili olduğunda fiziksel cihaz veya insan tarafından gerçekleştirilecek testler de bu final aşamaya bırakılır.

Açıkça istenmedikçe normal geliştirme sırasında çok büyük veya uzun süreli benchmark çalıştırılmaz. Final validation'a kadar hedefli unit/regression test ve kısa CI kontrolleri tercih edilir.

## 11. Engineering workflow ve change control

- Bu proje bundan sonra yalnızca **no1xo/age_new** deposunda geliştirilir.
- Her implementation task öncesinde en güncel repository state ve commit doğrulanır.
- Local checkout, remote branch veya önceki commit state'inin güncel olduğu varsayılmaz.
- Tamamlanmış işler ve kanıtlar korunur; gerekçesiz tekrar edilmez.
- Bounded task'lar dependency sırasına göre uygulanır.
- Her aşama için açık acceptance criteria tanımlanır ve kesin test kanıtı raporlanır.
- Gerçekten çalıştırılmamış test başarılı olarak raporlanmaz.
- Açık kullanıcı onayı olmadan kapsam genişletilmez, onaylı mimari değiştirilmez, güvenlik zayıflatılmaz veya yeni ürün hedefi eklenmez.
- Implementation öncesinde bounded değişiklik ve kabul kriterleri açıklanır; kullanıcı yetkisi olmadan kod değiştirilmez.
- Documentation gerçek implementation ile senkron tutulur. Planned, implemented ve validated durumları birbirinden ayrılır.

### 11.1 Model ve coding-agent talimatları

Kodlama disiplininin tüm modellerde tutarlı uygulanması için aşağıdaki dosyalar normatiftir:

- [INSTRUCTIONS.md](./INSTRUCTIONS.md): Tüm modeller ve katkıda bulunanlar için tekil, model-bağımsız mühendislik politikası ve coding workflow.
- [CLAUDE.md](./CLAUDE.md): Claude Code giriş talimatı; ortak kuralları INSTRUCTIONS.md dosyasından devralır.
- [AGENTS.md](./AGENTS.md): AGENTS.md standardını kullanan coding agent'lar için giriş talimatı; ortak kuralları INSTRUCTIONS.md dosyasından devralır.

Bu dosyalar arasında kural kopyalanmamalıdır. Ortak disiplin değişiklikleri INSTRUCTIONS.md içinde yapılır. Model/IDE özel dosyaları yalnızca keşif ve yönlendirme katmanıdır; mimari veya güvenlik kurallarını gevşetemez.

## 12. Mevcut mimari kararlar

| Karar | Durum |
|---|---|
| Yeni canonical repository no1xo/age_new | Onaylandı |
| Model/provider bağımsız Core | Onaylandı |
| Agent Runtime ve Supervisor | Onaylandı |
| Event-driven multi-agent coordination | Onaylandı |
| Tek tab/conversation altında birden fazla mantıksal Agent ve bağımsız Task | Onaylandı (hedef mimari) |
| Harness: task contract → plan → admission → execute → evidence → independent verification → recovery | Onaylandı (mevcut bileşenlerin uçtan uca sözleşmesi) |
| Task/workflow state için Durable Task Runtime tek authoritative owner | Onaylandı |
| Task state + event transaction/outbox tutarlılığı ve consumer deduplication | Onaylandı (gereksinim) |
| Attempt ID, lease expiry ve fencing token ile stale worker koruması | Onaylandı (gereksinim) |
| Execution Adapter ortak operation/failure/recovery sözleşmesi | Onaylandı (gereksinim) |
| Policy decision'ın observation/resource version'a bağlanması ve execution öncesi revalidation | Onaylandı (gereksinim) |
| Ortak dosya/tab/session kaynakları için lease ve arbitration | Onaylandı (gereksinim) |
| Agent assertion'dan bağımsız evidence ve verification | Onaylandı (gereksinim) |
| Context Graph typed node/edge projection; canonical domain owner ayrımı | Onaylandı (gereksinim) |
| Graph temporal/provenance metadata, bounded traversal ve rebuildable projection | Onaylandı (gereksinim) |
| Memory immutable versioning, scope authorization ve conflict preservation | Onaylandı (gereksinim) |
| Summary/embedding invalidation ve deletion/tombstone propagation | Onaylandı (gereksinim) |
| Distributed trace/correlation propagation ve low-cardinality metrics | Onaylandı (gereksinim) |
| Session-scoped diagnostics by default; separate security audit | Onaylandı (gereksinim) |
| SQLite schema migration checksum, expand-contract, backup/restore validation | Onaylandı (gereksinim) |
| DB-artifact consistency via immutable artifact and verified reference protocol | Onaylandı (gereksinim) |
| Task lifecycle state ile criterion-level verification outcome ayrımı; normatif transition tablosu | Onaylandı |
| Event Store append-only history ile transactional outbox delivery sorumluluğunun ayrılması | Onaylandı |
| Memory deletion tombstone, active-data purge, bounded backup retention ve restore sonrası replay | Onaylandı |
| Mimari freeze: onaylı logical contracts ve scope donduruldu; implementation/deployment parametreleri faz bazında belirlenir | Donduruldu |
| Yönetilen her tab için bağımsız Tab Agent | Onaylandı |
| Context Engine / Context Graph | Onaylandı |
| Event Runtime / Event Store | Onaylandı |
| Capability Registry ve provider adapter'ları | Onaylandı |
| Policy Runtime ve ayrı authorization boundary | Onaylandı |
| Persistence abstraction; başlangıçta SQLite uygun | Onaylandı |
| Context & Token Economy birinci sınıf subsystem | Onaylandı |
| Hierarchical memory ve request başına context compilation | Onaylandı |
| Token-aware scheduling, rate-limit control, güvenli retry | Onaylandı |
| OpenAI SDK uyumlu local/remote ModelProvider adapter'ları | Onaylandı (zorunlu hedef capability; provider/model capability profili ayrı doğrulanır) |
| Model-native tool calling ve MCP tool entegrasyonu; ortak Tool Executor + Policy Runtime sınırı | Onaylandı (zorunlu hedef capability) |
| Playwright Browser Adapter ve CUA-Driver desktop adapter | Onaylandı (zorunlu hedef capability; ayrı execution adapter'ları) |
| Mevcut Age Work Chrome extension/daemon entegrasyonunun korunması | Onaylandı (mevcut yol; Age New Task/Policy handoff ayrıca doğrulanır) |
| Web Search, RAG ve ek retrieval/media entegrasyonları | Opsiyonel extension point; ayrıca kapsamlandırılır |
| On-demand Tab Agent lifecycle: sohbet başlatılınca mantıksal Agent, görev gelene kadar dormant | Onaylandı |
| Agent, Task, Tab ve Execution Session lifecycle'larının ayrılması | Onaylandı |
| Durable Task Runtime: uzun süreli task, checkpoint, recovery ve tab'dan bağımsız devam | Onaylandı |
| Ortak Execution Environment/Adapter modeli; browser, IDE/workspace, notebook, maps/research ve media | Onaylandı (hedef mimari) |
| VS Code/GitHub Codespaces ve Google Colab gibi remote execution ortamlarını destekleme | Onaylandı (hedef capability; entegrasyon sırası ayrıca belirlenir) |
| Local + cloud modeller için Hybrid Intelligence Runtime | Onaylandı (hedef mimari) |
| Local classifier, embedding, reranker ve small LLM kullanımı; model seçimini registry/router üzerinden yapma | Onaylandı (model/framework seçimi sabit değil) |
| Deterministic policy/rules ile ML/LLM tahminlerinin ayrılması | Onaylandı |
| Resource Governor, bounded queues, backpressure, fair scheduling ve bulkhead isolation | Onaylandı (gereksinim) |
| Belirli bir local inference framework veya model ailesini zorunlu seçmek | Onaylanmadı |
| Hemen full rewrite veya tüm hedef paketleri oluşturmak | Onaylanmadı |

## 13. Definition of done

Bir bileşen yalnızca kodu yazıldığı için tamamlanmış sayılmaz. Tamamlanma için:

1. Hedef contract ve davranış açıktır.
2. İlgili unit/regression testleri geçmiştir.
3. Security, provenance, cancellation ve compatibility etkileri ele alınmıştır.
4. Failure mode ve resource bound'lar değerlendirilmiştir.
5. Gözlemlenen validation kanıtı kaydedilmiştir.
6. Documentation neyin implement edildiğini ve neyin planlandığını doğru anlatır.

Reliable multi-agent coordination, hallucination reduction veya rate-limit resilience gibi sistem düzeyi iddialar sistem düzeyi kanıt gerektirir. Mimari niyet, elde edilmiş davranışın kanıtı değildir.

---

**Bu belge Age New için dondurulmuş mimari sözleşmedir.** Dondurma; onaylı hedef mimariyi, sorumluluk sınırlarını, state/event/memory/persistence contract'larını kapsar. Yeni subsystem, ürün hedefi veya mimari kapsam değişikliği ancak somut uygulama kanıtı ve açık kullanıcı onayıyla yapılabilir. Implementation ayrıntıları ile deployment'a özgü retention, RPO/RTO, limit ve provider seçimleri ilgili fazda belirlenebilir; bunlar mevcut kodun var olduğu veya doğrulandığı anlamına gelmez.
