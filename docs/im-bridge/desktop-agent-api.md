# 桌面异步接待与工程状态

v1.13.0 源码候选新增[通用文件接收与读取](file-attachments.md)，该增量已随本地 App 1.13.0（28）启用，完整平台验收待完成；以下为此前基线契约。

候选 v1.12.0 / P6。接口位于回环 Desktop API，所有路由均需现有 `X-Desktop-Token`。默认旧后端不启用异步接待；客户端先读取 `/capabilities`，再选择调用方式。来源与权限沿用 [P0 契约](../plans/deep-agents-p0-contracts.md)、[工程边界](engineering-handoff.md)及[异步送达](async-delivery.md)。

## 能力与接口

显式 deepagents 提供 `async_turns`、`task_status`、`agent_events`、`multiple_activities`、`task_cancel`，以及既有图片能力。普通查询使用短 HTTP 请求，后台模型或工程运行不占用一个长连接。

| 接口 | 行为 |
|---|---|
| `POST /conversations/{cid}/turns` | 必需 `client_message_id` 与有序非空 `parts`；首次持久接受返回 202，同内容重传返回 200 |
| `GET /conversations/{cid}/turns/{tid}` | 接待状态、结果消息 key、工程 job ID、错误码及更新时间 |
| `GET /conversations/{cid}/tasks/{jid}` | 工程状态、公开步骤、结果、独立送达状态、是否可取消 |
| `POST /conversations/{cid}/tasks/{jid}/cancel` | 必需稳定 `request_id`；只取消尚未领取/启动的 queued 任务；运行或待核对返回 409 |
| `GET /conversations/{cid}/events?after_seq=0&limit=100` | 本会话公开事件按全局序号升序分页；返回 `next_seq` 和 `has_more`，最大 100 项 |
| `GET /activities` | 有界活动列表及 `has_more`，不含消息正文、命令或工具参数 |

请求示例：

```json
{"client_message_id":"local-message-001","parts":[{"type":"text","text":"比较这两张图"},{"type":"image","attachment_id":"本会话上传返回的引用"}]}
```

服务端不接受本地路径或其他会话的附件 ID。幂等键与内容冲突返回 409；不存在与跨会话访问统一返回 404。无绑定工程身份、无效输入、超限、队列繁忙各自明确报错，错误不回显模型/平台原始响应。返回的 URL 是本机相对查询地址，仍需鉴权。

提交成功表示原文、附件关联和 turn 已保存，不表示模型答复或工程执行成功。队列满时返回 429 与 `accepted=true` 及原 turn 身份；客户端保留原 ID 查询，也可使用完全相同的请求继续排队。Desktop 生命周期内的有界恢复扫描会在容量释放后推进已接受但未调度的桌面回合；不补发 IM，不以短暂 lease 超时接管活 owner。

## 状态展示与用户输入

接待区分已接收、正在接待、等待补充、已回复、工程已提交、失败和待核对。工程单独区分排队、运行、成功、失败、已取消与待核对；`delivery_status` 的 pending/sending/sent/failed/unknown 不覆盖工程终态。平台 `sent` 只表示已被接受，不表示用户已读。

历史响应附加可选接待/任务引用，旧字段保持。任务步骤通过详情读取，避免在每条历史中重复携带长进度。工作状态始终按 conversation/turn/job 身份更新；当前选中会话不是后台结果的归属依据。旧的等待补充记录不会在后续回合已接待后永久占用全局活动。

正文草稿、图片选择、历史缓存和滚动位置按会话保存。收到已接受回执时，只清除与该请求仍匹配的草稿，不能清空用户后来输入的内容。网络结果不明时保留稳定消息 ID 和请求内容；不自动换 ID 重发。取消不乐观显示成功，等待服务端权威结果；重复取消同一请求不重复生成结果或 outbox。

## 旧客户端与回退

旧 `POST /messages` 保留 `{saved:true}`，在接待答复持久化后返回，不等待工程结束。总等待上限 60 秒含排队，超时返回 504 和原消息身份，后台继续执行；旧 `/activity` 保持原单活动结构可解码。新 App 连接无异步能力的旧后端时使用旧接口。

P6 取消幂等沿用 `agent_events` 的稳定 event ID，没有增加 schema 版本；工程终态、结果、结果事件和 outbox 同事务。只允许 queued 且尚无执行意图的任务取消，不能用此接口清理未知工程槽或 unknown 发送。

回退旧模式保留新表、图片和增量历史，不用升级前数据库覆盖后续消息。候选运行时需要线程安全的 SQLite ≥ 3.51.3；依赖和 App 构建见 [P6 验收工具](../../scripts/deep_agents_p6/README.md)。真实数据库迁移、安装替换和平台联调属于 P7；本阶段仅隔离演练。

## 独立记忆状态（候选 deferred 模式）

沿用桌面令牌鉴权及会话边界：`GET /conversations/{cid}/memory-status` 返回已验证版本、seq、turn_id、pending/running/succeeded/failed、尝试次数和安全调用计数，不返回模型原始错误。`POST /conversations/{cid}/memory/{seq}/retry` 仅重置本会话失败记录的两次自动尝试预算，保留事件和原文；不存在的队列项或非失败记录返回 409；不存在的会话或未启用该模式返回 404。工程不会因人工重试绕过记忆验证。详情见[提交与恢复契约](../architecture/versions/v1.12.0-p7-memory.md)。

## 原生客户端回合展示（本地候选 v1.12.1）

接口不变。客户端按消息键、turn/job 关联把同一问题的接待和工程结果放在一个 SAM 头像行下，默认收起公开处理过程；点击头像行展开。旧 Codex 的 `:reply` 关联继续支持，分页缺少问题时仍保留答复与可用过程；未知关联不按相邻行推断。状态、耗时和箭头同行，正文及附件保持可见。任务完成与送达状态仍独立，详情保留取消、继续排队和进度查询操作。验证与限制见 [v1.12.1 迭代](../architecture/iterations/v1.12.1.md)。

### 源码候选 v1.15.0 会话恢复

`operator_recovery` 表示支持本机操作者核对，`memory_retry` 表示该实例启用独立记忆。Swift 在会话详情和展开的处理详情中提供入口。记忆沿用 memory-status 和原 seq 的 retry；可识别的临时服务错误在两次尝试间至少等待 5 秒，来源校验和受控重试仍使用原来的队列顺序。

令牌鉴权的 `GET /conversations/{cid}/recovery` 返回工程/送达待核对对象与最近人工记录。`POST` 同一路径需提供请求 ID、对象类型/标识、读取时的 updated_at、操作及核对依据。同编号同内容重入幂等。送达 unknown 可登记依据、确认收到、确认未收到；已人工确认未收到的项目可以再次显式排队。关闭中断工程须取得执行锁、确认旧 owner 和可能已启动的子进程退出、核对两类执行槽。关闭会保存人工来源的失败终态、释放槽并按原会话报告，保留之前的执行记录。缺少进程身份时仍可登记依据。

## v1.16.0 会话列表、历史同步与附件空间

`GET /capabilities` 返回 `history_contract=paged-v1`。以 `GET /conversations/page` 打开列表，默认 50 条，最大 100 条。下一页同时传入上一页末项的 `before_time` 和 `before_id`。服务支持关键字 `q` 和来源 `source=all|desktop|group|direct`，返回 `items`、`has_more`、各来源的全局 `counts`。原列表及消息页接口继续可用。


v1.25.0 的桌面列表和分页结果在 `title` 返回可读标题。搜索支持该标题、保留的原始标题及 `chat_id`，会话 ID 和分页游标沿用原字段。

v1.26.0 的 `GET /conversations/{cid}/document-link` 沿用桌面令牌鉴权。根据已保存评论的文档标识查询飞书元数据，并返回 `url`。普通会话返回 404，查不到有效地址时返回 502。客户端可按历史中的 Docx 标识打开飞书默认地址。

v1.27.0 的消息页和历史增量为用户消息提供可选展示字段 `sender_display_name`，原发送者字段仍可用于定位身份。旧版 `files` 图像记录由客户端按原本地文件读取，结构化附件沿用已有的预览和原图接口。

首次读取 `GET /conversations/{cid}/history-sync` 返回最新 100 条和本会话游标。随后传 `cursor` 及客户端已加载的最早消息行号 `oldest`，按消息 ID 合并增量。空增量表示本页没有变化。游标过期、跨会话或变更量过大，服务返回 `reset=true` 和最新页，更早的历史可按 `/messages?before=行号` 重新加载。桌面按连接与选中会话丢弃迟到的响应。

启用 `attachment_archives` 的后端还提供受桌面令牌保护的容量与归档路由。在设置的「会话详情」打开「附件空间」。查看容量、生成、导出、释放、恢复和修复的顺序及 HTTP 契约见[附件空间操作](file-attachments.md#附件空间与归档)。

### 按入口选择 Agent

桌面控制端在能力清单中提供 `entry_agent_permissions`。用 `GET /entry-agent-permissions` 读取六行配置，每行包含候选 Agent、允许的模型、默认回复者和当前修订号。用 `PUT /entry-agent-permissions/{entry_id}` 传入当前 `revision` 和 `rule` 保存选定入口。传入 `rule: null` 恢复继承。并发修改返回 409。

可配置的入口是桌面聊天、飞书私聊、飞书群聊、钉钉私聊、钉钉群聊和钉钉群内本人待回。桌面读取飞书聊天记录时，回复在对应的飞书会话中发起。
