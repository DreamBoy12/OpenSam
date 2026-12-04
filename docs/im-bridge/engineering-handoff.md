# Deep Agents 工程交接与本地只读执行

v1.13.0 源码候选新增[通用文件接收与读取](file-attachments.md)，该增量已随本地 App 1.13.0（28）启用，完整平台验收待完成；以下为此前基线契约。

状态：候选 v1.12.0 的 P4–P6 工程交接、后台调度、异步结果送达与桌面任务状态已实现；验证见 [P6 报告](../plans/deep-agents-p6-validation.md)。正式架构仍为 v1.11.4，未改运行配置、迁移运行库、实发平台消息或部署。历史 P4 证据保留于 [P4 报告](../plans/deep-agents-p4-validation.md)。

## 1. 实际执行范围

显式 `agent.type: deepagents` 的接待流程可以将工程需求提交为持久任务，由本机 Codex CLI 进行**本地只读检查与分析**。闲聊、图文理解和需求追问仍由主 Agent 完成；个人身份回复禁止工程。默认后端和旧 Codex 路径保留，P4 的严格参数只作用于新工程入口。

工程执行器不开放修改文件、提交、部署、发布或任意外部写操作；P5 服务端结果发送器只能按原来源投递已保存公开结果。原有确认机制只读取原始用户文字与可信发送者，确认不会提高 P4 权限。模型摘要、模型验收条目和图片文字不能作为审批依据。

新接待按 conversation 串行、不同 conversation 并行；工程由独立 worker 领取，全局工程并发为 1。回执保存后请求即可返回，工程结果稍后进入原历史与 outbox。旧同步 API 总等待最多 60 秒（含排队），超时返回稳定消息身份及状态查询 URL，不能据此重复创建任务。详见 [P5 快照](../architecture/versions/v1.12.0-p5.md)。

## 2. 提交、查询与续接

| 入口 | 当前行为 |
|---|---|
| 普通工程需求或 `/to <会话> <需求>` | 主 Agent 判断需求是否明确、上下文是否充分，再调用受限提交工具；服务端解析目标 |
| `/task <job_id>` | 只查询本 conversation 的任务、已保存结果、送达与补充状态，不启动或重跑 Codex |
| `/continue <job_id> <需求>` | 保存同 conversation、同目标的显式补充；原工程/前一补充结束且线程核对后，创建新 job 复用原 session/thread |

普通新任务创建独立工程 session，native 初始为空，**不继承原目标会话的 Codex thread**。仅说“继续”不隐式复用任意旧线程；对象有歧义时由接待追问。模型参数不包含 job ID、发送者、审批者、工作目录或 native thread。

工程专属 session 不参与默认目标选择，不能通过普通 `/to` 或原会话执行路径调用。跨会话任务、个人会话、归档目标、非 Codex 目标和明确离线目标被拒；unknown/无 heartbeat 沿用原本地会话规则，不被误判成离线。新建默认工程目标标记为 Codex，既有非 Codex 目标不能直接改作执行器。

目标工作目录必须是存在的绝对目录，canonical 路径位于登记项目入口内且不指向敏感目录。提交和启动均复核当前 ACL、原目标、专属 session、目录和 thread 绑定；恢复执行重新读取原回合持久保存的发起者，不采用重传时变化的身份元数据。

## 3. 服务端构建交接

主模型只能提供 `goal`、`context`、`acceptance` 与可选 `attachment_ids`。服务端生成交接资料和独立的可信 `ExecutionBinding`：

- 保留本轮 `original_text` 和有序 `original_parts`，不以模型改写替代原文。
- 只选当前主题有效的 `user_stated` 事实、目标、约束、验收；逐字核验来源用户消息及事实 ID/类别。图片观察不能混入用户确认事实。
- 模型目标、上下文、验收项放入独立 `model_summary`，仅供辅助理解。
- 身份、目标、路径和 thread 从服务端上下文及 registry 取得；交接 JSON 不接受这些审批/执行字段。

P5 的显式补充只携带本轮原文和图片，不携带后来新话题的工作记忆；原工程上下文由核对后的 native thread 保留。补充队列不改运行 job、不给进程注入 stdin，多个补充按接收顺序串联；未满足核对条件时保持待处理。

交接 JSON 最多 64 KiB，不截断原需求后冒充完整交接。确认事实最多 64 条，每条最多 500 字符；超过整体预算明确拒绝并要求缩小需求。原文、parts 文字、确认事实及辅助文本均经过原有显式路径预检。

路径预检是消息层规则，不是 OS 读取白名单；可读也不代表可修改或发布。来源核验保证引用存在且属于本会话，不保证模型对语义的分类永远正确。Codex 仍需核对项目原规范、需求及最新已接受决定。

## 4. 原图交接

当前消息的图片自动加入，主 Agent 可额外选择本会话历史图片；必须有真实消息绑定且来源不晚于本轮消息。本轮图片优先按当前 `part_index` 排列，补充历史图随后按历史消息与图序排列，不采用模型数组顺序或旧绑定顺序覆盖本轮“第一张”。同一 attachment ID 只暂存一份原件，原始 parts 中的重复引用保持；工程提示明确每个引用与图片文件的映射，重复 ID 表示同一图。

引用冻结 attachment ID、来源消息、图序、SHA-256、MIME 与大小。提交和启动都读取 original，验证同会话归属、ready 状态、文件和 hash；不接受用户 URL、模型路径或原文件名作为本地读取位置。跨会话、未绑定、未来消息、失效或损坏图片失败关闭。

| 限制 | 当前值 |
|---|---|
| 当前与历史图合计 | 最多 4 个不同附件 |
| 单张 / 总原件 | 最多 10 MiB / 20 MiB |
| 格式 | 受控存储的 PNG、JPEG、WebP |
| 暂存 | 私有目录 0700、文件 0600；随机目录和固定序号文件名 |

工程使用保存的原件，不以接待 2048 px 预览替代；通过 CLI 图片参数传入。交接 JSON 和主 Agent checkpoint 不保存服务端附件存储/暂存路径、图片 Base64 或临时下载 URL。原件交付不等于无损 OCR 保证，识别质量仍由 Codex 决定。

暂存前重复检查权限，写入时再次比对冻结 hash。正常返回和异常退出均清理本轮文件；强制终止可能留下私有残留，当前没有后台暂存回收器。回退不能误删仍需核对的输入证据或附件原件。

## 5. 权威状态、回执与结果

| 数据 | 职责 |
|---|---|
| `engineering_jobs` | 执行权威：来源回合、幂等键、可信绑定、owner/epoch、启动意图、进程身份、thread 观察与结果引用 |
| `engineering_results` | 有界且经安全过滤的原工程结果、hash 和公开投影 |
| `agent_turns.job_id`、`agent_events` | 接待回合与工程提交、结果和待核对事件的关联 |
| registry 专属 session | 工程身份及原生 thread；原项目和目标会话继续保留 |
| registry `tasks` | 按同 job ID、递增 revision 幂等同步的兼容视图，不能驱动执行 |

提交在同一业务事务内创建 queued job、写 `job.queued` 并绑定 turn。每 source turn 最多一个 job；模型重试、变更 tool_call_id 或 checkpoint 重放都取回原任务。

主 Agent 得到的是权威提交回执。后续模型响应失败也不能把已创建任务说成“未提交”；接待使用服务端静态回执，不能采用模型声称的测试或部署成功。外层 checkpoint 可以保存 `engineering_queued`，业务完成仍须验证对应 job 属于该 turn/conversation。

接待回执完成后才启动工程。实际结果独立写入原 conversation；结果、终态、固定 key 的历史消息、事件、outbox 与执行槽释放同事务保存，不再交给主模型重写。公开正文带 job ID 和协议状态，超长标记截断。保存的是经过安全检查和预算限制的结果，不是完整 stdout/stderr、内部推理或凭证归档。

`succeeded` 只表示 Codex 回合明确完成，不等于测试全部通过、代码已修改或已经部署；正文中的测试与失败记录保持原义。缺失明确协议终态、进程身份或 thread 不一致时，不能靠退出码或自然语言“完成”判成功。

## 6. 启动窗口与恢复

正常状态为 `queued → dispatching → running → succeeded/failed`。执行器取得原全局锁，并以数据库全局槽及 session 槽阻止多个新工程同时启动；`needs_reconciliation` 也占槽，不能因等待较久便清除。

领取记录 owner、PID/启动身份、epoch 和 30 秒 lease，每 5 秒续约。进度和终态按 epoch 校验；失败停止本进程拥有的子进程组。权限、原图和 CLI 参数预检完成后，**先持久写入 launch_intent，再创建进程**。PID/启动身份及 native thread 经回调保存；thread 先落工程权威库，再按“不覆盖不同 thread”的规则同步 registry。

- 启动意图前的确定失败记录为 failed，并明确未启动 Codex。
- 领取后、启动意图前失联，须取得锁且确认旧拥有者死亡后才能重新领取；lease 超时本身不授予接管权。
- 启动意图已存在后失联、缺失终态或 thread 冲突，保持 `needs_reconciliation`，不自动重启。
- registry 视图失败不撤销 job/结果；修复只更新兼容投影，不再次执行 Codex。

外层 checkpoint 恢复完整接待及提交回执，不是 Codex 中途 checkpoint。后台 worker 扫描已提交的工程、失联 owner、终态投影和 outbox；未知执行保槽，不能自动重跑。明确补充持久排队，仍没有运行中 stdin 注入；P6 仅允许通过[桌面 API](desktop-agent-api.md)取消尚未领取/启动的 queued 任务，运行/未知状态拒绝取消。接待与工程退出顺序、双进程保护见 P5 快照；送达未知、原身份和回执规则见 [异步送达](async-delivery.md)。

## 7. CLI 与机器边界

新工程入口仅支持本机 CLI。严格预检只允许必要 JSON 标志及模型/推理/输出长度配置，拒绝任意 profile、目录、输出目标、thread 和绕过沙箱参数。调用指定只读文件系统 profile、设置工具执行环境 `network.enabled=false`，并加 `--ignore-user-config`；项目目录及祖先存在额外 `.codex/config.toml` 时拒绝启动。

网络设置针对受控工具执行环境，不阻断模型服务通信。忽略用户配置也不等于隔离机器/组织管理层配置、MCP、skills、认证提供方和继承环境；消息读取策略没有变成 OS 读取隔离。**任意机器级扩展工具的隔离尚未验收**，不能宣称所有环境的外部写能力都被物理封锁。上线前仍须按指定机器完成后续验收。

## 8. schema、验收与回退

业务库升级 `engineering:2`，新增双执行槽、补充队列和 turn.context_update_id；`delivery:1` 登记结果 outbox，保留 P4 已占用槽；registry 专属 session/投影元数据登记 `engineering_projection:1`。接待增加 `engineering_queued`，需升至 `reception:2`：SQLite 不能原地扩展 CHECK，迁移在单事务内核对预期旧约束、重建 `agent_turns`、复制全部原列和数据、恢复已知索引并核对外键。原聊天、附件和独立 checkpoint 历史不改写；失败回滚、漂移/未来版本拒绝。业务连接继续启用外键。

P5 的离线、真实只读调度与限制统一见 P5 报告。运行库未迁移，未实发平台消息或发布服务；P6 客户端验证见 P6 报告；P7 上线未开始，用户明确真实收发留 P7。

回退原后端或旧客户端时保留工程表、投影、新聊天、附件与 checkpoint；不能用旧库覆盖或清空 launch_intent 促使重跑。旧 P4 工程实现不支持 engineering:2，旧 P3 接待实现不支持 reception:2，不能伪造版本号降级；本阶段无逆向 schema 迁移。旧模式不执行这些新 job。

源码：[交接](../../im_bridge/engineering_handoff.py)、[工程库](../../im_bridge/engineering_store.py)、[协调](../../im_bridge/engineering_service.py)、[执行器](../../im_bridge/engineering_runner.py)、[Codex](../../im_bridge/codex_client.py)、[进程协议](../../im_bridge/codex_stream.py)。
