# Changelog

本文件记录 HitMind 的版本变更，遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 与 [语义化版本](https://semver.org/lang/zh-CN/)。条目按版本倒序排列，每类变更按 Added / Changed / Deprecated / Removed / Fixed / Security 归类。

## [0.3.1] - 2026-12-14

0.3.1 是 0.3.0 的补丁：抽取/聚类/复核提示词精简重写、Hermes 会话边界钩子修正（on_session_finalize），以及 0.3.0 后的文档对齐。

### Changed
- **提示词精简重写（记忆抽取 / 聚类定稿 / 复核）**：`adapters/hermes/llm.py` 的五个常量（`_SYS`/`_SEG_SYS`/`_DELTA_SYS`/`_MSG_SYS`/`_REVIEW_SYS`）改为更短、更明确的指令版（同义合并、只提新增或状态变化、按"同一具体事物"判 same_matter 等），JSON 输出结构与接口签名不变；`HostClusterLLM._sys()` 的共用后缀改为「约束」块（kind 分类定义 / 准入 / 原子化与自包含），`memory_max_chars>0` 时追加长度句、否则用短表达句。

### Fixed
- **Hermes 适配层把 `on_session_end` 钩子当成会话边界 → 每轮结束都 flush，静默封口永不生效**：Hermes 的 `on_session_end` 插件钩子其实是**每轮结束**就触发的（turn_finalizer），适配器原样把它接到 `flush_session()`，导致每轮对话结束都立即 seal + 排空（`chat_batch committed` 总在 Turn ended 后数秒内出现，`sealed` 恒 0），`chat_quiet_seconds=3600` 的 60 分钟静默封口永远轮不到。修：`on_session_end` 钩子的注册改到真正的会话边界钩子 **`on_session_finalize`**（/new、/reset、压缩、进程退出时触发），新增 `HitMindMemoryProvider.on_session_finalize()` 做 `flush_session()`；`on_session_end`（MemoryProvider ABC 方法）保持原语义不动。

## [0.3.0] - 2026-12-14

0.3.0 是一次捕获与抽取模型的重构：chat 批次改为「游标 + 静默封口 + 回合边界」，轮次以 **user + Assistant-Final** 确定性计数（不再按 user 消息或 2× 触发线）；Episode 改为「每 session 多行」并新增**规范化原始消息快照 `message`**（chat/work 都存，工具输出仅截断、其余完整）；记忆抽取改为按 `sync_roles`（4 档）/长度门槛**选择性喂给 LLM**、且所有抽取提示要求三条记忆质量硬性标准；同时调整默认值并默认所有平台走 chat。

### Added
- **`episodes.message` 规范化原始消息快照 + `core/canonical.py`**：每条 episode（chat 每批一行、work 每次压缩一行）保存规范化原始消息 JSON——保留 user 消息、assistant 最终回复、有价值的工具调用与结果、消息顺序/时间/原始 id；丢弃系统提示词、内部运行元数据、超大/二进制工具输出（**唯一尺寸限制**：单条工具结果截断到 2000 字，user/assistant/tool_call args 均完整保存）。`canonical_entries()` 返回条目列表（供抽取输入过滤复用），`canonicalize()` 返回其 JSON。

### Changed
- **`sync_roles` 扩展为 4 档、且只作用于「抽取对象」不影响 `message` / 轮次**：`sync_roles` 现支持 `user` / `user,assistant` / `user,assistant,tool_call` / `user,assistant,tool_call,tool_result`（`tool_result` 为规范条目 role `tool` 的别名）——它只决定**喂给抽取 LLM 的角色范围**；Episode 保存的 `message` 永远是完整规范化快照（不受影响），轮次计数仍由 user+Assistant-Final 驱动（不受影响）。`sync_user_min`/`sync_assistant_min` 也从「捕获门」改为「抽取门槛」：不再决定是否触发批次，只在把条目喂给 LLM 前过滤过短条目。实现：`settings_spec` 将三者升为 engine_arg（`sync_roles` 4 选项）；`Engine` 新增 `sync_roles/sync_user_min/sync_assistant_min` 并新增 `_extraction_input()` 对 `canonical_entries()` 结果做角色/长度过滤（`message` 仍用 `canonicalize()` 全量）；`process_chat_batch` 先算 `entries`（存 message + 作抽取来源），抽取输入为空时以 0 条消费该批（推进游标、不死循环）。`capture_policy.parse_roles` 支持四种 role 及 `tool_result→tool` 别名。
- **捕获阶段不再按 role/长度丢弃（message 恒完整）**：Hermes `sync_turn` 的捕获门只保留「是否真实 user 回合」（`user_min/assistant_min` 传 0，不再丢弃短消息）；DSH `daemon.append_turn` 不再按 role/长度 `skipped: policy`，改为**存全部 role**（仅 `skip_contexts` 仍然拦截），`host_messages` 落原始 role；DSH `index.js` 捕获处同样改为「只按 skip_contexts 过滤、按真实 role 存储」并透传 `finishReason/displayKind`。role/长度过滤统一在抽取层做，DSH 的 `message` 因此不再缺 assistant。
- **「一轮」= user 消息 + Assistant-Final（确定性判定，改批次计数与切窗锚点）**：一轮不再以 user 消息为结束标志，而是以其后的 **Assistant-Final** 为结束标志。判定用 Hermes 标准字段 `finish_reason`：`role='assistant'` 且 `finish_reason='stop'`（历史行 `NULL` 亦视作 final），排除 `display_kind` 为 `failed_turn`/`hidden`、无 `tool_calls`、内容非空；工具驱动的中间 assistant 行 `finish_reason='tool_calls'` **不算 final**。影响：`count_turns_after` 改为数「已完成轮」（数 Assistant-Final），悬空 user（已发问未回复）不再计入 `consolidate_every_turns`、也不会被切窗切在中途；`rows_after_turn_batch` 切在第 N 个 Assistant-Final 之后（窗口总以完整轮结束）；新增 `has_full_batch_after` 做就绪快判（避免长积压每 tick 全量计数）；`count_turns_after(..., up_to_id=)` 支持把"剩余轮数"限定在已切出窗口内，避免反复重封已消费的尾巴。DSH 侧 `host_messages` 新增 `finish_reason`/`display_kind` 列（含旧库幂等迁移），`append` 支持传入二者；`DaemonTurnStore` 同步该口径。批次节奏仍由 user 回合（`sync_turn`）驱动。
- **默认值调整**：`sync_roles` 默认 `user` → **`user,assistant`**（默认同时捕获用户消息与助手回复）；`sync_assistant_min` 默认 `10` → **`0`**（不限制 assistant 长度）；`embedding_model` 默认 `embeddinggemma-2` → **空**；`rerank_model` 默认 `temsa/…qint8` → **空**；`rerank_pool` 默认 `30` → **15**。同步单一来源 `settings_spec`、Hermes 适配器/daemon 的兜底、DSH `index.js`（Schema+CFG_ENV）。
- **默认所有平台都用 chat 模式（`work_platforms` 默认清空）**：`work_platforms` / `HITMIND_WORK_PLATFORMS` 默认值由 `desktop,cli,tui,local` 改为**空**——即默认没有任何平台走 work（压缩驱动）模式，全部按 chat（游标+静默封口+批次抽取）处理。work 模式仍可通过配置显式指定平台启用。同步更新适配器默认、settings_spec 文案、配置基线文档与测试。
- **episode 改为「每 session 多行」+ 新增规范化原始消息快照 `message`**：放弃「一 session 一 episode」的 UNIQUE 约束（原 upsert 会让 chat 批次行与压缩摘要互相覆盖/横跳）；`add_episode` 改为每条 INSERT（chat 每批一行、work 每次压缩一行），`episode` 保留 `id`(PK) 与 `session_id`(普通索引)。新增 `episodes.message` 字段，chat 与 work 都存**规范化原始消息 JSON**（`core/canonical.py`：保留 user 消息、assistant 最终回复、有价值的工具调用与结果、顺序、原始 id、时间戳；丢弃系统提示词、内部元数据、超大/二进制工具输出）。work 的原始消息从 state.db 读取（含 active=0 归档行）。schema 升 v2，含 v1→v2 就地重建迁移（保留旧行、message 占位）。
- **chat 批次改为「游标 + 静默封口」模型（修短会话漏记 / 修未按轮数切分 / 去 400 行上限）**：`note_activity` 只刷 `last_activity` 并重开尾巴，不再置单一 `pending_batch`；就绪状态改由 `cursor_id` 实时派生——满 `consolidate_every_turns`（默认 10）个真实 user 回合即一个固定批次（随时可抽、可累积多个），不足一批的尾巴在会话静默满 `chat_quiet_seconds`（新增，默认 3600s）或 `on_session_end` 时**封口**后抽取；后台执行器仍以 `idle_consolidate_seconds`（默认 300s）为起跑延迟，每轮排空一个 session 的整队列（所有满批 + 已封口尾巴）。新增 `sessions.committed/committed_at` 表示封口（替代单一 pending 标志、支持多个已封存批次）。读取改为**回合边界 + 分页**（`rows_after_turn_batch`，`StateDBSource`/`DaemonTurnStore`），彻底去掉固定 400 行上限，重工具扇出不再被截断；一个批次 = 一次 LLM 调用。文档 `§` 记号统一改为 `#`。
- **抽取提示词新增三条记忆质量硬要求**：`HostClusterLLM._sys()` 为所有记忆抽取提示（chat 对话窗口 `_MSG_SYS`、压缩摘要全量 `_SEG_SYS`、增量 `_DELTA_SYS`）统一追加——每条新增记忆必须同时满足：① 在未来仍然有用；② 脱离当前对话依然能够理解（自包含）；③ 提供已有记忆库中没有的信息（不重复已知）。三条为常开要求（与 `memory_max_chars` 长度指令相互独立）。仅作用于"抽取记忆"提示，不改 topic 聚合与 review 提示。
- **chat 批次触发线 = `consolidate_every_turns`（不再 ×2）**：`consolidate_every_turns` 现在同时是批大小和触发线——未处理的真实 user 回合数达到此值（默认 10）即标记待抽取批次，不再等到 `2×此值`（原默认触发线 20）。默认值仍为 10。同步更新 `settings_spec` 描述、DSH 面板提示、架构文档与相关测试（`engine.note_activity` 阈值改为 `max(1, consolidate_every_turns)`）。

## [0.2.1] - 2026-11-22

统一、隐私安全的日志系统，并修复导致 chat 批次在网关中长期不产出记忆的两处问题（跨线程读取 + 短消息被过滤）。

### Added
- **统一日志系统**（`hitmind/logging_setup.py`，纯标准库）：统一格式 `YYYY-MM-DD HH:MM:SS.mmm [组件] [级别] 内容`，五级 `DEBUG/INFO/WARNING/ERROR/CRITICAL`，组件标签区分 `hitmind-core` / `hitmind-hermes` / `hitmind-mcp` / `hitmind-dsh`。
- **优先接入宿主日志系统**：Hermes 场景只设 `hitmind` logger 级别并开启传播，日志经宿主既有的根 handler（如 `agent.log`）输出、沿用宿主格式；**不改根 logger 级别、不挂 handler、零全局副作用**（`use_host_logging()`）。
- **独立进程本地落盘**：MCP server / stdio daemon 使用 `RotatingFileHandler`（默认库同级 `logs/hitmind.log`，按大小轮转；daemon 另镜像 stderr），**从不写 stdout**（协议通道）。
- **后台任务与关键路径审计**：chat 批次 / topic / review 的每轮结果、`ingest_compaction` 摘要、启动配置快照（version/platform/关键参数）；`note_activity` 的阈值判定、capture-policy 跳过原因、chat 批次各跳过原因均带 **per-session 原因**（仅计数与 id，绝不含正文）。
- 新增配置分组「日志」：`log_level`（五级，默认 `INFO`）、`log_file`（`auto`/`stderr`/路径），同步到 DSH 插件；`.env.example` 补充 `LOG_*` 变量。
- 文档：`06` 增「#6 日志与可观测性」与「排查指南（临时开 DEBUG + 症状→日志行对照）」。

### Changed
- `sync_user_min` 默认由 `5` 改为 `0`（不再按长度丢弃短 user 消息；空消息仍被清洗），避免连续短回复（如「已重启」）绕过 `note_activity`、致 chat 批次迟迟不触发。

### Fixed
- **chat 批次抽取在网关中长期不产出记忆**：`StateDBSource` 的 SQLite 连接改为 `check_same_thread=False` 并加锁——`note_activity` 在回合线程、`process_chat_batch` 在闲时后台线程，原线程亲和连接跨线程读取被静默吞成空结果，导致每批读 0 行；同时**批阈值改按真实 user 回合计数**（`count_turns_after`，不再按 assistant/tool 翻倍的行数），修复阈值被工具调用行数撑大而失真。
- Hermes 宿主日志接入不再污染网关根 logger（修正早先“探测 `ctx.logger`→回退 stderr 并改根级别/挂 handler”的全局副作用）。

### Security
- 日志隐私红线：绝不记录记忆正文、原始对话、Episode 摘要、LLM Prompt、API Key；仅记结构 / 状态 / 计数 / 错误，并带超长截断与密钥 `[REDACTED]` 兜底。

## [0.2.0] - 2026-11-19

DSH（DeepSeek Harness）原生插件首次发布（npm），并把配置与工具定义收敛为单一事实源。

### Added
- **DeepSeek Harness 原生插件**：`dsh-hitmind`（JS adapter，`defineTool` 11 工具 + 每轮自动注入 + 会话/压缩捕获 + 浏览器配置卡），Python core 以自包含 `hitmind-daemon` stdio sidecar 运行——用户无需安装 Python。
- **多平台 runtime 分包**：`dsh-hitmind-runtime-<os>-<arch>`（linux-x64/arm64、darwin-arm64/x64、win32-x64），adapter 经 `optionalDependencies` + `os`/`cpu` 自动选装；GitHub Actions runner 矩阵原生构建并**以 Trusted Publishing（OIDC）+ provenance 发布**到 npm。
- `hitmind/daemon.py`：宿主无关的 stdio JSON-RPC sidecar（含 `DaemonTurnStore` 会话/压缩去重、`ingest_compaction` 幂等全量抽取）。
- `hitmind/settings_spec.py`：配置**单一事实源**（56 项），同时驱动 Hermes `config_schema`、Hermes 适配器与 DSH daemon 的引擎参数，杜绝默认值漂移。
- `hitmind/tools.py`：11 个工具 schema + dispatch 的**单一事实源**，Hermes、MCP、DSH 三端一致。
- `hitmind/capture_policy.py`：捕获决策唯一实现（`should_capture`），Hermes 与 DSH 共用。
- DSH 插件页本地化元数据（`locale/en.json`、`locale/zh.json`）。
- README：MCP 服务章节（启动/自检/客户端配置片段）、开源协议小节。

### Changed
- 配置与工具定义从各端各自维护改为单一事实源生成（行为不变，消除漂移）。
- 移除 Hermes 适配器中重复的工具/配置定义，改由 `settings_spec` / `tools` 驱动。

### Fixed
- 记忆库文件权限收紧为**仅所有者可访问**（目录 `0700`、库文件 `0600`，`core/db.py`）。
- DSH daemon 默认库路径父目录自动创建（多层嵌套亦可）。
- 跨平台构建：Windows venv 解释器（`Scripts/python.exe`）识别、锁定 CPython 3.12（产物 ~12MB）、macOS ad-hoc 签名。

## [0.1.2] - 2026-11-14

### Added
- 工具改为**渐进式披露（按需加载）**：全部工具通过宿主 registry 以 `toolset="hitmind"` 注册，默认不常驻提示词，由宿主的 `tool_search` / `tool_describe` / `tool_call` 桥按需检索与加载（Hermes）。常驻工具面近乎为零；未提供 `register_tool` 的宿主自动回退到原 `get_tool_schemas` 暴露。

### Changed
- 工具集统一为 **11 个**：`hitmind_export` / `hitmind_import` 并入主工具集，与其余 9 个核心工具同一套注册与派发；**MCP 与 Hermes 插件工具集保持一致**（9 核心 + export/import）。

### Removed
- 移除 `HITMIND_EXPOSE_IMPORT_EXPORT` 环境变量（改为按需加载后，export/import 不再需要单独开关）。

## [0.1.1] - 2026-11-14

### Changed
- 记忆 ID 由 30 字符的 `mem_<26>` 缩短为 `m_` + 8 位 base32（约 40 bit，共 10 字符）；episode ID 同步缩短。
- 召回注入格式统一为 `[id] (kind)[@创建日期]：正文`（此前为 `- [id] (kind) 标题` 标题卡）；正文取原文，归一文本不再注入作答。
- 时间戳改为秒级精度、`T` 分隔、带本地时区偏移，如 `2026-11-12T15:22:48+08:00`（此前为微秒级 UTC）。
- 时间归一化：裸「周X / 星期X」统一按本周（周一为周首）解析，消除同一句「周一」在不同基准日算出两个日期的问题。
- `normalized_text` 明确定位为仅检索索引：参与向量 / FTS 索引、使绝对日期可检索，不再进入作答上下文。

### Added
- 新增配置 `tz_hours`：默认 `auto` 读取系统时区（零配置），也可手填 `8` / `5.5` / `5:30` 等，支持半点与刻钟时区（`+05:30`、`+05:45`）。
- 新增文档 `docs/architecture/07-benchmark-experiments.md` 的当前成绩：chat-memory-benchmark 1.0 六人物 714 题，开 rerank 660/714（92.4%）、无 rerank 631/714（88.4%）。

### Fixed
- 记忆 ID 主键碰撞不再可能导致覆盖或写入失败：冲突时自动换号重试（最多 8 次），原记忆始终不受影响。

## [0.1.0] - 2026-11-13

首个版本：本地优先、轻量、可被多个 Agent 共同读写的长期记忆服务。

### Added
- 宿主无关 Core：纯 Python + 单文件 SQLite，core 零第三方依赖；多个 Agent 共享同一份记忆（单一真相），有钩子的宿主走原生绑定，无钩子的宿主走 MCP。
- 写入与整理：写时确定性判定（零 LLM）完成去重 / 冲突 / 版本化，拿不准的进入复核队列（拒写不丢文本）；由压缩摘要驱动增量抽取、chat 游标批次抽取，以及可插拔的闲时 LLM 整理。
- 分层记忆：episode（上下文锚点）+ memory（可检索记忆单元）两层，原文不作为记忆体系的一层。
- 检索：Dense + BM25 混合 + RRF 融合，可配向量余弦门槛；二级 cross-encoder 精排（可降级）；同主题召回扩展；写入时相对日期归一化。
- 生命周期：按 kind 差异化衰减与 TTL，重要性与新鲜度参与排序；容量只告警不删，记忆不硬删、只归档。
- 接口与配置：Hermes 原生绑定 + MCP（stdio）；桌面配置页全量参数化；JSON 记忆导出 / 导入。
- 工程保障：外部调用（LLM / embedding / rerank）超时与连续失败熔断、自动降级；提交前敏感信息检查（pre-commit）。

[Unreleased]: https://github.com/Fishskys/hitmind/compare/v0.3.1...HEAD
[0.3.1]: https://github.com/Fishskys/hitmind/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/Fishskys/hitmind/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/Fishskys/hitmind/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/Fishskys/hitmind/compare/v0.1.3...v0.2.0
[0.1.2]: https://github.com/Fishskys/hitmind/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/Fishskys/hitmind/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/Fishskys/hitmind/releases/tag/v0.1.0
