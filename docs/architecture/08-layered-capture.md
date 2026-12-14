# 08 · 分层记忆、压缩驱动与闲时整理

> 模块文档 · HitMind 架构文档集（索引见 [README](README.md)）。

**范围**：两层记忆模型、两条捕获路径（work 压缩驱动 / chat 游标批次）、闲时可扩展任务、相关表

## 1. 分层模型（两层：episode + memory）

```
原文/转录     宿主 state.db（messages）—— 外部、可选的"尽力而为"来源，非 HitMind 的一层
                 │  work：压缩时只读取"累积压缩摘要"；chat：按游标读取"未处理轮次"
                 ▼
L1 episode    每个 session 多行（每批/每次压缩一行）；work 存压缩摘要+规范化消息，chat 存窗口批次(range)+规范化消息
                 │  抽取记忆
                 ▼
L2 memory     最终记忆（kind ∈ persona/fact/event/procedure），episode_id 指回 L1
```

**核心原则**
- **原文不属于记忆体系**：不复制逐轮原文；`state.db` 只是"能读到就用"的外部来源，读不到时 episode/L2 仍成立。
- **写时不调 LLM**：热路径（`sync_turn`）只记账/打标记；LLM 抽取只在**闲时后台线程**里做。
- **episode 可 TTL 物理删除**（宿主转录镜像、可重建）；L2 记忆不硬删，只归档/过期。
- **每条 L2 记忆带 `episode_id`**。

## 2. 两条捕获路径

### A. work 模式 —— 压缩驱动（first vs delta）
`post_compaction` 钩子 → 读该 session 最新累积摘要 `S_new` → **新增一条 episode 行**（存 summary + 从 state.db 读到的规范化原始消息 `message`）→ LLM：与**上一条 compaction 摘要**比，`prev=None` 全抽 / 否则只抽增量 → 写 memories（挂 `episode_id`）。
> 为什么 delta：宿主摘要是**累积 + 预算内滚动**（有损），整体重抽会重复；比"这次 vs 上次"只抽增量。

### B. chat 模式 —— 游标 + 静默封口（满批随时抽、尾巴静默后封口抽）
```
sync_turn（热路径，零 LLM）：note_activity(session)
   → 仅刷 last_activity + 重开尾巴(committed=0)；不置任何 pending 标志
后台派生（按 cursor 实时计算，无需每轮记账）：
   · 满批：未处理完整回合（user 消息 + Assistant-Final 记为一轮）>= consolidate_every_turns → 一个固定批次（随时可抽）
   · 尾巴：不足一批 → 仅当“已封口”才可抽（封口条件见下）
闲时后台线程醒来 → process_pending（仅 when now-last_activity >= idle_consolidate_seconds）：
   · 若未封口且未处理 < 一批 且 静默 >= chat_quiet_seconds → 封口(committed=1)
   · 逐批排空：process_chat_batch 取“从 cursor 起、以 Assistant-Final 收尾的 ≤N 个完整回合”的窗口 → 一次 LLM
       成功（含 0 条）→ add_episode(window) + remember×k → 推进 cursor；排空且尾巴已消费则清封口
       失败/无LLM     → 保留 cursor，fails+1（冷却后重试）
on_session_finalize → flush_session：立即封口 + 就地排空（不留尾巴）
```
- **多批封存无单标志**：满 N 轮的批次随对话推进、可累积任意多个（cursor 之后都是待抽的满批）；用 `cursor_id + committed/committed_at` 表示，不再依赖单一 `pending_batch`。
- **短会话也能进记忆**：不足一批的尾巴在静默满 `chat_quiet_seconds`（默认 3600s）后自动封口抽取——这是相对旧模型的**关键变化**。
- **不遗漏**：游标只进不退；成功才推进；`on_session_finalize` 立即封口+排空兜底；读取用稳定 `id` 作锚并按**回合边界**分页读取（不再有固定 400 行上限，重工具扇出不被截断）。
- **不重复**：游标之后才处理 + 成功才前进 + `remember` 写闸门去重 + 每批/每次压缩各成一个独立 episode 行。
- **一次 LLM = 一个批次**：单批 = 一段回合边界窗口；topic/review 则每簇/每对候选各一次（见 #3）。
- **空闲判定**：`now - last_activity >= idle_consolidate_seconds`（默认 300s；0=关闭闲时整理）。

## 3. 闲时可扩展任务（适配器侧轮询线程）

宿主**没有** idle/定时钩子（钩子均为事件驱动）。HitMind 在**适配器侧**自建一个 daemon 轮询线程：每 `idle_poll_seconds`（默认 60）或 `wake()` 时调 `Engine.run_pending_pass()`。

- **可扩展**：任务用 `register_pending_task(name, fn)` 注册，`run_pending_pass` 逐个跑、单个异常不影响其它。当前三个：`chat_batch`（`process_pending`）、`topic`（`run_topic_task`）、`review`（`run_review_task`）。
- **串行/单飞**：进程级 `_PASS_LOCK` 保证同一时刻只有一个 pass。
- **不碰热路径**：线程独立、daemon、随 `shutdown()` 停止。

Topic 聚类定稿的拉取式双阈值逻辑见 [05 #3](05-topic-clustering.md)。

## 4. `episodes` 表（每 session 多行：每个批次 / 每次压缩各一行）

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | TEXT PK | `ep_<ULID>` |
| `agent_id` / `scope` | TEXT | provenance / 共享域 |
| `session_id` | TEXT（索引） | 每 session **多行**（chat 每批一行、work 每次压缩一行）；不再唯一 |
| `mode` | TEXT | work / chat |
| `trigger` | TEXT | compaction / chat_batch / manual |
| `summary` | TEXT | work=该次压缩摘要；chat=""（窗口无摘要） |
| `message` | TEXT(JSON) | **规范化原始消息快照**（chat 与 work 都存）：user 消息、assistant 最终回复、有价值的工具调用(name+args)/工具结果、seq 顺序、原始 id、时间戳；不含系统提示词/内部元数据/超大工具输出 |
| `summary_kind` | TEXT | compaction / window |
| `message_id_range` | TEXT(JSON) | 处理的 state.db 消息 id 范围 `[first,last]`（chat 窗口用） |
| `revision` | INTEGER | 信息性（每条自成一行的批次/压缩，默认 1） |
| `status` | TEXT | active / archived / expired |
| `created_at` / `updated_at` | TEXT | 建立 / 最近更新 |
| `valid_until` | TEXT | updated_at + `episode_ttl_days`；到期**物理删除** |

## 5. `sessions` 表（每会话处理状态）

| 字段 | 说明 |
|---|---|
| `session_id` PK | 会话 |
| `cursor_id` | 已处理到的 state.db 消息 rowid（只进不退；成功才推进；水位线） |
| `last_activity` | 最近活动时间（ISO）；驱动 idle 与静默封口两个计时 |
| `committed` / `committed_at` | 尾巴是否已封口（1=已封口）/ 封口时刻；封口后不足一批的尾巴才可抽 |
| `pending_batch` | **已废弃**（保留列、不再使用；就绪状态改由 cursor 派生） |
| `batch_start` | 冷却截止（epoch 秒）/ 调试 |
| `fails` | 连续抽取失败次数（达上限进 cooldown） |
| `updated_at` | 行更新时间 |

## 6. `topic_tasks` 表（topic 定稿的"已处理"记录）

拉取式模型下它不是待办队列，而是记录"这个簇上次定稿时的成员数/状态"，用于避免重复定稿、以及"增长后才重新定稿"。

| 字段 | 说明 |
|---|---|
| `cluster_id` PK | 一簇一行（天然去重） |
| `size` | 上次 `done` 时该簇的 active 成员数（用于"增长后才重新定稿"判定） |
| `cached_members` | 旧缓存字段，拉取式下不再使用（保留列，恒 NULL） |
| `status` | done（已定稿）/ dropped（放弃或非同主题） |
| `fails` | 连续 LLM 失败次数（达上限 → dropped） |
| `created_at` / `updated_at` | 时间戳 |

## 7. kind 与 TTL

| kind | 半衰 | 默认 TTL |
|---|---|---|
| persona / fact | 180 d | 无 |
| procedure | 60 d | 无 |
| event | 14 d | 90 d |
| episode 层 | — | `episode_ttl_days`（默认 90 d）物理删除 |

> **刷新语义**：召回或更新一条有时限 TTL 的记忆时 `valid_until` 顺延 `now+TTL`；`freshness` 的 age 基准 = `max(updated_at, last_recalled_at)`（召回也回鲜）。

## 8. 相关参数

`idle_consolidate_seconds`（默认 300，0 关闭闲时整理）、`idle_poll_seconds`（默认 60）、`chat_quiet_seconds`（默认 3600，静默封口：会话静默满此值后把不足一批的尾巴封口抽取，0=关闭）、`consolidate_every_turns`（默认 10；chat **单批回合数**——每个固定批次包含的完整回合（user 消息 + Assistant-Final 记为一轮）数上限，满此数切一批=一次 LLM，不足一批的尾巴靠 `chat_quiet_seconds` 封口；`sync_roles`/`sync_user_min` 只过滤喂给抽取的输入，不影响回合计数）、`cluster_min_size`（默认 10，全局 backlog 门槛）、`topic_min_cluster`（默认 2，每簇够格线）、`episode_ttl_days`（默认 90）。详见 [06 #4](06-engineering.md)。
