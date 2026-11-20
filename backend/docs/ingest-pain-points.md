# 摄取链路编码难点记录

范围：`upload → 解析 → 切分 → 向量化 → 入库` 这条流水线。目录即边界：跨服务契约在
`common/core/ingest_contract.py`，四阶段实现分属三个服务包——`chunk_service/{parsers,splitters,ocr,processor}`、
`vector_service/{embedding,vector_store,indexer,processor}`，api 侧只触发不干活。

写法约定：每条难点标注**状态**（已落地 / 已修复 / 未实施 / 挂账），并尽量带上判据、代价数字与被否
方案。数字都有出处——实测值注明测法，常数注明字段名，避免"注释写死数字与配置漂移"这类老问题。

---

## 一、失败落库与状态机（最难的一类：报错处理自己也会报错）

摄取是四段式，每段流转后立刻独立 commit（前端轮询与崩溃现场都要能看到中间态）。难点全在
"某段炸了之后，怎么把炸这件事本身写进数据库"。

### 1.1 ④ 审计列 NOT NULL 撞 1048 —— 已修复（2026-11-18）

- **bug 类别**：`IntegrityError: (1048, "Column 'create_user_id' cannot be null")`，位置
  `vector_service/indexer.py` 构造 `KbChunk` 后 flush。日志里 4 次"摄取失败"同因。
- **根因**：`AuditMixin.create_user_id/create_by` 非空且无默认（`del_flag/version` 有
  server_default，很容易误以为整族都有）；而 indexer 造行时不填，也没有任何 before_insert 钩子。
  切片行确实没有独立的操作人上下文——它既不是"当前登录用户"（后台作业里没有），也不该是常量。
- **修复方式**：沿仓库既有约定（`kb_service`/`auth_service` 在构造对象时**显式赋值**，不上钩子），
  把审计归属从文档继承下来：`VectorIndexer.index(..., create_user_id, create_by)` 由编排层从
  `doc` 传入。`kb_documents` 这两列同样 NOT NULL，所以已提交行必有值，继承即成立。
- **可复用教训 + 边界**：挂了 `AuditMixin` 的模型，**新增构造点必须同时补审计字段**；本轮已把
  全部 6 个 AuditMixin 模型的构造点扫过一遍（User/RefreshToken/KnowledgeBase/KbDocument/
  SystemSetting/KbChunk）。当前无 ORM 级兜底，故第七次漏填会以同样的方式炸——若嫌不够，
  正解是加 `before_insert` 填系统账号并打 warning，但那会掩盖真实归属，暂不做。

### 1.2 poisoned 会话让 `status=failed` 与 `error_message` 双双丢失 —— 已修复

- **bug 类别**：`_mark_failed` 里 `commit()` 抛 `PendingRollbackError`，被自己的 `except` 吞掉并
  rollback，于是"失败"这件事从来没写进库。
- **根因（关键）**：任一阶段的 SQL 异常会把会话打成 **pending-rollback** 态——此后 commit 一律抛错，
  且 rollback 会**丢弃未提交的赋值**（真 ORM 把对象整体过期）。旧写法"先赋值 → commit → 失败才
  rollback"在坏会话上必然两头空。
- **修复方式**：改为 **先 rollback 清坏态，再重新赋值，再 commit**。顺序不可反：赋值放回滚之前等于
  白赋。健康会话上多这一次 rollback 只是空操作，不伤已提交的中间态。
- **可复用教训**：写"失败处理"代码时，要假定触发它的异常已经污染了事务/连接/全局状态；
  清理动作必须排在补救动作之前。

### 1.3 上面两条叠加的后果链（为什么它比"一篇文档没摄进来"严重）

`failed` 没落库 → 文档停在最后一次成功提交的在途态（`chunking`/`embedding`）→
`IN_FLIGHT_STATUSES` 含这三态 → `prepare_ingest` 恒 409、`ingest_document` 也自认"别的作业在跑"而
静默跳过 → **这篇文档再也无法被重摄**，除非手工改库。本轮已把受害的 doc 14 复位并跑通
（status=ready、9 行 kb_chunks、`create_user_id=5/create_by='admin'`）。

### 1.4 进程被打断时没人来写 failed —— 已修复（2026-11-18）

OOM / 部署重启会随进程一起死，`_mark_failed` 没机会执行，文档同样停在在途态、同样被 409 焊死。

- **落点**：`common/core/ingest_contract.reset_interrupted_ingests(session, statuses, *, reason)` 无条件 bulk
  update `自己的在途集 → failed`，服务 lifespan 启动时调用并用 `try/except` 包住——复位只是清理，
  不该让 DB 故障挡住服务启动。（当初签名只收 session、扫全集、挂在 api `main.lifespan`；
  2026-11-19 拆分后改成必传归属状态集，挂在两个内部服务的 lifespan，api 侧不再复位，见六。）
- **判据**：进程刚起时不可能有**本进程**的在途作业，任何中间态都是上一代留下的尸体。这比"对账后再
  决定"省，且不需要新状态；而带心跳/持有者票条的方案要改状态机，当前量级不值。
- **已知代价（不藏）**：多 worker 下重启其中一个，会把**别的 worker 正在跑**的作业也误标 failed。
  不区分归属：误标只影响状态展示，作业收尾 `_advance` 会把它覆盖回 ready；且没有自动重摄，
  不会因此双跑同一篇。
- **实测**：dev 库把 doc 5 置 `embedding` → 走真实 lifespan → 日志 `启动复位：1 篇在途文档置为 failed`，
  行变 failed + 上述原因；无在途时再调一次返回 0（可重复调用）。

---

## 二、断点续跑（"② 后落行 + 边嵌边落"）—— 已落地（2026-11-18）

**诉求原话**：把解析切分后的数据、向量化后的数据分别存下来，避免中间报错导致重复解析与重复向量化。

**落地形态**（与当初结论一致：方向对、不存文件）：

- ② 切分完整批落行（`vector_id` 留 NULL），同一事务写 `chunk_count` 与 `chunks_fingerprint` 后
  `commit()` = **检查点一**。落行原本在 `indexer.persist_chunks`，2026-11-19 拆分后归
  `KbChunkRepository.replace_from_drafts`（只写 MySQL），旧向量清理改成触发时显式下发 `purge_vectors`；
  检查点一同时把 `status` 写成 `chunked`（跨服务交接的稳定停点，见六）；
- ③ `embedder.embed_batches(...)` 逐批产出向量，每批 `indexer.attach_vectors(...)` 写 Milvus（upsert）
  并回填 `vector_id` 后 `commit()` = **检查点二**；
- 指纹 = `v{INGEST_PIPELINE_VERSION}:{file_hash}`（`kb_documents.chunks_fingerprint`，可空，迁移
  `9f00a19d92db`）。一致 → 跳过 ①②，只取 `vector_id IS NULL` 的行；不一致（版本 bump / 换文件 /
  首次跑这套代码）→ 整篇重建。可空即安全默认：NULL = 无产物可复用 = 全量重建。

原表八条难点的归属：

| # | 难点 | 落地结果 |
| --- | --- | --- |
| 1 | **② 后落行是前置依赖，不是自由选择** | 已按此实现：落行返回按 drafts 顺序的 id（现为 `replace_from_drafts`），编排层拿它配向量 |
| 2 | **检查点粒度必须是"批"** | 已落地：`embed_batches` 逐批产出，每批一次 commit（`embedding_batch_size=10` ⇒ 每 10 片一停） |
| 3 | **缓存键要 `file_hash` + `pipeline_version`** | 已落地：`INGEST_PIPELINE_VERSION=1`，注释写明"改 parsers/splitters 产出语义就 +1" |
| 4 | **向量的落盘格式** | 作废：产物落 MySQL + Milvus，没有中间文件（当初"不建议存文件"的结论成立） |
| 5 | **检索侧要先加过滤** | 仍挂账：目前没有读 kb_chunks 的检索路径，实现时必须 `vector_id IS NOT NULL` |
| 6 | **失败分型决定检查点值不值** | 已写进 docstring：检查点只救瞬时失败，确定性错误重跑照样失败，只是快一点 |
| 7 | **100MB 文档今天走不到"API 失败"那一步** | 同批解决：向量流式产出后峰值只剩当前批（见 3.3） |
| 8 | **闸门按 `file_size` 判大文档是错配口径** | 未改：行数现在已可得（`len(drafts)` / `COUNT`），但闸门仍围整条作业 |

**编码时新撞上的七条（当初没列进表）**：

1. **`insert` 必须换成 `upsert`，否则检查点模型自己不安全**。续跑的定义就是"同一批重放"：上一轮可能
   已把这批 id 写进 Milvus、却没来得及回填 MySQL 的 `vector_id`。`chunk_id` 复用 `kb_chunks.id`
   （主键非自增），upsert 让重放天然幂等；因此**写失败时不再反向清整篇**（旧 `index()` 的自愈清理会
   把已付账批次一并销毁）。取证：deploy 锁 `milvusdb/milvus:v2.5.27`，pymilvus 2.6.18 的
   `MilvusClient.upsert` 走单个 `upsert_rows` RPC，无客户端 load 前置；也因此不必每批预删（省 ~4100 次往返）。
2. **指纹刻意不含行数，但另有一句 count==0 护栏**。“指纹还在而 kb_chunks 被外力清走”不能靠把行数
   塞进指纹来防（行数是状态不是身份，伪造成身份只会让缓存键自己变得会被改坏）；真正 cheap 的防线是
   续跑侧顺手 COUNT：非空文档不可能切成 0 行，`count==0 且 file_size>0` 就判为僵尸指纹转全量重建
   （空文件不触发，否则每轮都重解一个空文件）。**部分行**被清仍然照不出来，那是对账脚本的活。
3. **`chunk_count` 必须由续跑侧从 `COUNT` 取回**：`prepare_ingest` 会把它复位成 0，而续跑不重切分，
   不重取就永久停在 0。
4. **多了一个"带写库的 commit"报错口**：检查点一的 commit 本身可能在坏会话上抛 `PendingRollbackError`。
   为此把替身测试拆成两条：一条盯 ② 落行抛错（回滚顺序），一条盯检查点 commit 自己炸。
5. **`_resume_todo` 用 `None` 与 `[]` 区分两种"什么都不做"**：None=不可续跑（走全量重建），
   `[]`=可续跑且已无欠账（直接 ready）。混成一个 falsy 值就会把"跳过解析"与"重新解析"弄反。
6. **回填退化成一条语句**：`update(KbChunk).where(id.in_(ids)).values(vector_id=KbChunk.id)`。
   MySQL 8.4 实测接受带表名限定的 `SET vector_id = kb_chunks.id`（零行探针 `WHERE id IN (0)`）。
7. **indexer 不 commit**：行必须与 `chunks_fingerprint`/`chunk_count` 同批提交，否则会出现"有行没指纹"
   的中间态——那是续跑判据里最坏的一种（旧行挡住新解析）。提交权统一在编排层。

---

## 三、内存契约（已落地部分，改动前必读）

### 3.1 解析入参是"文件在哪"，不是"文件是什么"

`parse(source: DocumentSource)`（`key`/`raw` 恰有其一）取代 `parse(raw=bytes)`。收益实测：61MB txt
旧链峰值 128.2MB（聚合 bytes + decode str 双份同活）→ 新链 68.4MB。

难点在于**各库取用形态不一致**：`python-docx/pptx/openpyxl` 只收 `str|IO[bytes]`（不收裸 bytes），
`PyMuPDF` 两者都收；转换口统一在 `_util.as_library_arg`，PDF 侧按 `isinstance(str)` 分流。文本类经
`_util.read_text` 嗅探首 64KB 定编码后按路径直读 str，只留一份副本。

### 3.2 收益边界要如实记录

OOXML 的峰值由 XML 树 + 块流决定：120k 段落的 docx，**递路径与递字节 tracemalloc 同为 30.3MB**，
递路径只省掉压缩包本体。别把"路径优先"当成万能药写进注释。同理，OSS 后端必须重写
`local_path`（下到临时文件、用完删），否则自动退回全量字节——这条是抽象默认值的坑，不是显式错误。

### 3.3 向量列表是 100MB 文件的真墙（本轮实测）

编排层默认 `chunk_size=800`（`ChunkProcessor.__init__`，拆分前叫 `DocumentProcessor`）⇒ 100MB 中文文本约 **41k chunks**；`list[float]` 每条 **33,432B**
（列表 8,856 + 1024 个 PyFloat 24,576）⇒ 约 **1307MB**，超过容器 `mem_limit: 1g`；
换 `array('f')` 每条 **4,176B** ⇒ 约 163MB（8× 省）。

*现状注记*：预算真值后来上移成了 `Settings.chunk_size`（现默认 **1500** 字、`chunk_overlap` 200），
上面那笔 41k/1307MB 是当时 800 的实测，**不改数**——篡改实测账面比账面过期更难查。按 1500 字同口径
重算约 **2.2 万 chunks / ≈700MB**：降了近三成，但量级结论一个字都不变（vector-svc 如今的
`mem_limit` 只有 384m，一次性攒整篇向量照样爆）。

**已落地的解法**：`Embedder.embed_batches` 逐批产出，整篇向量列不再一次性存活——峰值退化到
"当前批"（默认实现仍是整篇一批，所以新接入的 embedder 应尽量覆盖它）。`array('f')` 那条 8× 红利
属另一条路线，未做。

### 3.4 PDF 中间产物的生命周期（本轮收尾，判据要与字节解耦）

`_extract` 额外返回 `routed`（整页路由页号集合）；扫描页**仅在注入视觉提取器时**才渲染整页 PNG，
`parse` 逐页 `pngs.pop`、候选图按 `cid` `clips.pop`（每 cid 在 pairs/tail 二分中恰好消费一次）。
生产装配是"注 OCR、不注视觉提取器"，旧行为等于先把整页 PNG 全烧出来再抛 `ScannedPageError`，
那笔字节无人消费。

*现状注记*（2026-11-20 视觉链路接通后）：提取器现在**会**被注入——实现体在 `vector_service/vision.py`
（凭据与 cryptography 都在那侧），chunk 经内部 REST 递图；判定条件是 `vector_service_url` 非空
**且**对端登记过至少一条 VLM 端点（`has_any_endpoint`，只看行在不在、不解密）。没登记时行为
逐字不变。代价随之从纸面变成真的：`with_extractor=True` 下 `_extract` 会把**所有**路由页一次性
渲染驻留，上百页扫描件对着 chunk-svc 的 1g 是新风险（挂账清单已记，与 OCR 时代“无人消费的字节”
是同一笔账的两头）。

**最容易被忽略的约束**：`page_no in pngs` 原本同时充当"路由页判据"和"整页图数据源"。直接删渲染
会让 `ScannedPageError` 语义漂移——扫描页被静默当文本页，那是**行为改变**而不是省内存。

本轮实测印证：doc 14（10 页）日志 `路由循环=0.03s(整页渲染=0.00s)`，解析总 2.23s / OCR 5 次。
剩余全量存活项只有 `chunks`（逐页 Markdown，量级远小于图），属分批实测门未过的一项。

---

## 四、并发、进程与配置一致性

1. **信号量按事件循环分桶**：3.10+ 的锁类在首次 await 时绑定 loop，跨 loop 用会报
   "attached to a different loop"；而测试里每个 `asyncio.run` 都是新 loop。用
   `WeakKeyDictionary[loop] -> (limit, sem)`，loop 回收闸门随之消失。
2. **并发上限热变更**：`_large_gate()` 发现 limit 变了就重建，但旧许可由在途任务自行归还——
   只在变化时打 warning，不强行回收。
3. **进程级闸门的多 worker 真相**：`UVICORN_WORKERS=2` 下全局大文档并发上限 = `n × limit`，
   要真隔离得独立 worker。
4. **排队得在日志里看得见**：等待 > 0.1s 打 INFO，否则一篇文档只是"格外慢"，无从归因。
5. **一个上限散在 5 处**：`upload_max_bytes` 同时存在于 config.py 默认、两处 `.env`、两处
   `.env.example`、compose 回退值。本轮已全量对齐 100MB（注释改为引用 settings，不写死数字）。
6. **compose 的 `environment:` 是显式映射表**：没列进去的变量即使写进根 `.env` 也进不了容器。
   所以"把新参数记进 `.env.example`"必须同时补 compose 注入，否则是死变量；验证手法是
   `docker compose config` 看渲染结果，而不是只看文件。
7. **comment-only 迁移**：只改列注释也要一条 alembic revision，否则 `autogenerate` 会把它当漂移
   反复重生成（`server_default` 与注释都属这类噪声源）。

---

## 五、测试与测量自身的坑

1. **替身证明不了真实假设**：`RecordingIndexer` 能证明"编排层传了审计字段"，证明不了"MySQL 接受
   这一行"。所以坏会话那条替身必须复刻 SQLAlchemy 的两条契约（poisoned 期间 commit 必抛 +
   rollback 丢弃赋值），否则测不出"回滚要在赋值之前"；而 1048 的最终确证靠真跑一遍 doc 14。
   本轮又多一个同类口：检查点一的 commit 自己也会炸，故拆成两条替身测试（盯落行抛错 / 盯提交报错）；
   而 `unvectorized`、`count_by_document`、启动复位三条只能断到 **SQL 形状**（列、过滤、排序、绑定值），
   它们的真库语义同样只在实跑里得证。
2. **测量脚本会自骗**（本轮两处实测教训）：
   - `[one for _ in range(41000)]` 复用同一 list 对象，向量内存测成 **0MB**；必须逐条独立构造。
   - `array('f')` 用 tracemalloc 测成"和 list 一样"，因为 tracemalloc 看不见 array 内部 malloc；
     得用 `sys.getsizeof` 复核才拿到 4,176B vs 33,432B。
3. **延迟 import 让 patch 打空**：装配期 import 在函数内（core↔services 载入期环依赖的既定解法），
   `monkeypatch` 打 `dp.vector_store` 之类会不存在，必须打源模块属性。
4. **中文注释错字需固定流程**：编辑工具会注入形近错字（本轮出现 `摎取→摄取`、`绠不→绝不`、
   `跳页→跨页`、`改変→改变`、`一遗→一遍`）。流程=读 diff 回显 → 脚本定点 replace → 残留字符扫描归零
   （命中要先辨是不是本文自己列的错字清单，否则会把记录当事故）。
5. **回归不带 slow**：`python -m pytest tests/ -q -m "not slow"`（本轮 216 → 220 → 223 → 242 passed）。
6. **续跑的实测判据是"行 id 不变"**：落行（现 `replace_from_drafts`）先硬删再插，自增 id 必换；所以
   `GROUP_CONCAT(id ORDER BY chunk_index)` 前后一致就是"①② 真没跑"的硬证，比看日志可靠。
   本轮在 dev 库跑过四条路径：全量重建（1..9 → 10..18）、指纹一致续跑（id 不动、chunk_count 从
   COUNT 取回）、启动复位后重摄（failed → 续跑 → ready）、僵尸指纹（把 9 行软删后重摄 → 又解析又重插，
   10..18 → 19..27）。降级路径（MILVUS_URI 为空）下 `vector_id` 全 NULL，走的正是"配好向量层后只补
   向量"那条续跑分支。

---

## 六、三服务拆分（api / chunk / vector）—— 已落地（2026-11-19）

**诉求原话**：解析切分 OOM 不该影响向量化入库；对话与后台 CRUD 留 api，摄取按阶段拆两个服务，
切分完成后用 REST 触发向量化，那个调用发完就返回。

**拓扑与归属**（2026-11-20 由"单镜像多角色"改为**三个镜像、三份 requirements**，`SERVICE_ROLE` 固化进各自
Dockerfile；目录按服务分开：`backend/{api_service,chunk_service,vector_service,common}`）：

| 服务 | 端口 | 干什么 | 依赖子集 | mem_limit |
| --- | --- | --- | --- | --- |
| api | 8000 | 对话 + 后台 CRUD + 鉴权；上传后触发摄取，删库/删文档的向量清理转调 vector | alembic + PyJWT / argon2-cffi / email-validator / cryptography；**无 pymilvus、无解析族** | 512m |
| chunk-svc | 8001 | ① 解析 + ② 切分落行 → `chunked` → HTTP 触发 vector | 解析族（docx / pptx / openpyxl / pymupdf4llm / rapidocr）；**无 pymilvus、无 cryptography**（它不读任何密文） | 1g |
| vector-svc | 8002 | ③ 逐批嵌入 + 写 Milvus + 回填 `vector_id` → `ready`；**Milvus 唯一出口** | pymilvus + httpx + cryptography（解嵌入端点 api_key）；**无解析族** | 384m |

**为什么不再是一个镜像三种角色**：单镜像下"谁不装什么"只是注释里的自觉，谁都拦不住有人给 chunk 加一行
顶层 import 就把 pymilvus 拖进内存大户的镜像。三镜像后这句话由 `pip install` 与构建本身强制：装漏了
import 期就崩，比静默多背 300MB 好查得多。共享的那一份（models / repositories / schemas / alembic / 契约）
集中在 `common/`，由三份 Dockerfile 各自 COPY —— alembic 与 SQLAlchemy 模型必须全库唯一一份，否则
schema 漂移不可避免，"只有 api 跑迁移"这条约束也会作废。

**跨服务契约（改一边必须改另一边，`chunk_service/routes.py`、`vector_service/routes.py` 与
`common/core/ingest_client.py` 同源）**：

- 交接物走 MySQL，**HTTP 只传 ID**：切片正文已经在库里，跨进程再搬一遍几十 MB JSON 等于把刚隔离掉的
  内存问题原样搬到对端；而且只传 ID 才可能"接收即 202"。选 REST 不选 gRPC：这里"传几个 ID、发完就走、
  低频、内网"，gRPC 的三项收益（流式 / 强 schema / 高 QPS）一项都用不上，代价是 protobuf 链路 + 新运行时。
- 在途态按归属分家：`CHUNK_IN_FLIGHT={parsing, chunking}`、`VECTOR_IN_FLIGHT={embedding}`；api 的"拒在途/
  拒删"仍用全集 `IN_FLIGHT_STATUSES`。启动复位把 statuses 设成**必填位参**，就是为了把"拿全集扫对端正在
  跑的作业"这个错写成调用方写不出来的错。api 的 lifespan 因此不再有复位——它手上没有任何在途作业。
- **`chunked` 是稳定停点，刻意不在任何在途集内**：唤醒是 fire-and-forget 的 HTTP 调用，会丢（对端重启 /
  网络抖动 / 超时）；丢了之后文档必须停在"用户能重摄"的状态，停在 `chunking` 就是永返 409。
  **本轮真实踩点**：`ChunkProcessor` 检查点一提交后状态仍留在 `chunking`，从没落到 `chunked`——与模块
  自己声明的设计矛盾，后果正是上面那条 409。判据（"停点必须不在途"）在写测试时把它照了出来，现并入
  检查点一同一事务提交（行 + 行数 + 指纹 + 停点四样一起成立，比额外多一次 `_advance` 更原子）。
- `purge_vectors` 只在**真的重切过**时为真：重切后 chunk_id 全变、旧向量成孤儿，必须先清再写；续跑绝不能
  清（那会销毁已经付过账的批次）。这条语义跨进程下发，两侧各有用例钉住（chunk 侧断触发参数，vector 侧
  断调用顺序）。
- 内部鉴权 `X-Internal-Token`（共享 secret，比较用 `hmac.compare_digest`）：两个服务不映射宿主机端口、
  不经 Nginx，仍然要鉴权——vector 入口被误调烧的是真金白银的 embedding 配额，不是可回滚的读操作。
  刻意不做 JWT / 用户上下文：这些调用没有"当前登录用户"，文档的审计归属早在建档时定好了。
  未配置密钥时放行（本地零配置），生产由 compose 的 `${INTERNAL_API_TOKEN:?}` 强制注入。
- vector-svc 必须与 api 同一个 `SECRET_KEY`：嵌入端点的 api_key 是 Fernet 密文存 `system_settings`，密钥
  派生自 SECRET_KEY。不一致的表现是"能连上库但解不开密钥"。chunk-svc 不读密文，所以不注入 SECRET_KEY、
  不挂 `keys/`。
- alembic 没有跨进程锁 → **只有 api 角色跑迁移**（三服务共用一个库，同时 upgrade 会互踩）。
- **契约在 common、实现各归其服务**：跨服务只共享 `ingest_contract`（DTO + 四端口 + 在途状态 + 复位），
  实现侧的顶层 import 一旦跨过服务包，对端镜像直接 ImportError。装配函数保留"委托函数内延迟 import
  实现"的形态（测试的 monkeypatch 缝依赖它），但它委托的目标现在只在本服务包内。
- 边界不再靠注释自觉：`tests/test_service_boundaries.py` 静态扫三个服务目录的 import、核对三份
  requirements 的成员、再在子进程里分别加载三个入口断 `sys.modules` 没有对端重依赖。

**被否方案**：轮询抢活 / CAS / 租约心跳 / Redis 队列 / Celery。当前量级下"唤醒丢失"的代价是用户多点一次
重摄（只补向量、不重解析切分），而队列的成本是新组件 + 新失败面。这条判断已写进 `_handoff` 的注释。

**实测**：全量回归 `python -m pytest tests/ -q -m "not slow"` → **321 passed**（编排用例按服务重写：
chunk 侧断到 `chunked` + 触发参数，vector 侧从 `_ready_doc` 起独立跑；新增
`tests/test_ingest_services.py` 覆盖触发 URL/失败显式/内部鉴权/复位归属/api 侧尽力而为包装）。
2026-11-20 目录按服务重排 + 三镜像后仍是这 298 条一条没动（只换 import 前缀，断言语义不许改），
外加新增的 23 条 `tests/test_service_boundaries.py`：静态跨服务 import 禁令、三份 requirements 的
成员归属、子进程分别加载三个入口验 `sys.modules`、三份 Dockerfile↔compose↔入口脚本的角色一致性。
三镜像构建冒烟（2026-11-20）：`docker compose build backend chunk-svc vector-svc` 三份镜像各自建成，
容器内 `ls /app` 恰好只有 `common/` + 本服务包（api 另带 alembic），逐份 import 本服务入口与装配模块
（parsers/splitters/processor、embedding/vector_store/indexer/processor、routes/services/tasks）全通过；
反向探测「不该装却装了的包」为空——chunk 里没有 pymilvus/cryptography/jwt/argon2，vector 里没有解析族，
api 里两样都没有。部署侧以 `docker compose config` 渲染验证——顺带踩到两条 YAML 真坑：同一个 mapping 里写两次 `<<:`
合并键，后者静默覆盖前者（会丢 `DATABASE_URL`），故多锚点必须写成 `<<: [*db-env, *log-env]`；
`SPLIT_MIN_CHUNK_RATIO_OVERRIDES` 的默认值含 `": "`，不整体加引号就不是字符串而是解析错误。

---

## 七、挂账清单

| 项 | 状态 | 触发条件 / 下一步 |
| --- | --- | --- |
| 进程被打断的在途态复位 | 已按服务归属分组（见六） | 同服务开多 worker 时仍会互扫同一组在途态，真要做到 worker 级得加租约/持有者票，当前量级不值 |
| ② 后落行 + 边嵌边落 | 已落地（二） | — |
| `pipeline_version` 缓存键 | 已落地（二.3） | 改 parsers/splitters 产出语义时 `INGEST_PIPELINE_VERSION` +1；忘了就等于把质变腌在缓存里 |
| 解析变更后的全量重摄 | 半落地 | 版本 bump 会让**下次重摄**走全量；但没有"bump 后自动批量重摄存量文档"的运维入口 |
| 对账脚本（部分行被外力清走） | 未做 | 整批全无已能自愈（count==0 护栏，见 二.2）；部分行被清仍需一条 `COUNT(kb_chunks)` 与 `chunk_count` 的比对 |
| 检索侧 `vector_id IS NOT NULL` 过滤 | 未做 | 落检索代码时必须加，否则半成品切片进召回（见 二.5） |
| PDF 逐批喂版面引擎 | 留实测门 | `to_markdown(pages=[...])` 签名已核实可行；损失跨页版面判断 |
| 独立 worker / Celery | 已按阶段拆进程（见六） | 队列仍不做；触发条件：批量重摄成常态，或唤醒丢失的用户投诉频率超过运维改一次扫尾循环的成本 |
| 闸门按预估 chunk 数/token | 未改 | 见 二.8；行数现在已可得，改造不再需要新前置 |
| 唤醒丢失的扫尾循环 | 刻意不做（见六） | 触发条件：停在 `chunked`/`failed` 等用户点重摄的频率超过写一条扫尾循环的成本；真做也是低频定时扫 `chunked`，不是队列 |
| chunk / vector 拆成独立镜像 | 已落地（见六） | 三镜像三份 requirements，`SERVICE_ROLE` 固化进各自 Dockerfile；目录同步按服务分开，共享层唯一一份在 `common/` |
| 跨 worker 的全局摄取闸门 | 未做 | 闸门只在**本进程本事件循环**内生效，n 个 worker 就是 n×limit；真要不超卖得引 Redis（见 四.3） |
| VLM 转写结果缓存 | 刻意不做 | 转写发生在阶段①、而切片指纹的复用判断在②之后，所以**重摄会重付全部 VLM**（upsert 幂等只覆盖向量）。要省这笔得按 (file_hash, 页, dpi, 提示词版本) 缓存转写文本；触发条件：扫描件重摄成常态，或 VLM 账单已经看得见 |
| 注入后整页 PNG 一次性驻留 | 未做 | 见 3.4 现状注记：`with_extractor=True` 时 `_extract` 先把全部路由页渲染完，消费却在后面逐页 `pop`。改法是渲染与转写交错（逐页消费已就位，缺的是“别提前烧”） |
