# 工程结果异步送达（候选 v1.12.0-p5）

本页描述 P5 本地实现。正式版本仍为 v1.11.4；阶段验收以 [P5 验证报告](../plans/deep-agents-p5-validation.md) 为准。本阶段只进行合成数据库、模拟平台响应和本地子进程故障测试，没有读取真实聊天、发送真实 IM 消息或修改运行配置。平台账号权限、实际引用效果、限流及用户是否收到消息尚未验收。

## 结果与送达分别记录

`EngineeringStore.complete` 在同一个 `desktop.sqlite3` 事务中保存工程终态、`engineering_results`、原会话结果消息、`job.result` 事件和 `delivery_outbox`。任一写入失败会回滚整个事务；同一结果重放不会新增发送记录。`delivery:1` 是新增 schema 版本，工程任务仍由 `engineering_jobs` 管理，送达失败不改写工程成功或失败。

`OutboxStore.enqueue_tx` 核对结果、结果事件与原接待 turn 的可信 metadata。目的会话、原消息、发送者、群/私聊类型均来自已接受消息，身份引用来自接收时的配置快照；模型不能提供新的账号或收件人。outbox 不保存应用密钥、bearer token、sessionWebhook 或用户输入 URL。

公开正文按固定 3000 UTF-8 字节分段，最多 32 段，保留顺序和稳定幂等键。每段持久化正文、hash、序号、总段数及结果引用；发送前重新与权威结果比对。前段 `sent` 后才可领取下一段，前段 `failed` 或 `unknown` 会阻止后段发送。这里不复用旧长回复“上传 Markdown 失败后再分段”的路径，以免前面已经发送后整段重复。旧同步接待回复的长文本规则没有改变。

当前工程输出附件 `files` 非空时，送达记录明确为 `failed / output_attachments_unsupported`，不会静默丢掉附件继续称全部送达；P4/P5 只读工程协议通常输出文本及用户传入原图的分析。此限制不影响 P2/P3 的输入图文识别。

## 状态与恢复

| 状态 | 含义与允许的后续动作 |
|---|---|
| `pending` | 等待领取；确认未调用发送或有明确未发出证据的失败可退避回到这里 |
| `sending` | 已原子领取，保存 owner ID、PID、启动身份、epoch 和尝试次数；调用写接口之前另外持久化 `invoked_at` |
| `sent` | 本地历史已保存，或收到了该平台路径的明确接受回执；不表示用户已读 |
| `failed` | 配置/ACL/身份/路由不满足要求，或明确未发出重试已耗尽；不自动切换账号、目标或接口 |
| `unknown` | 调用后超时、非零退出但无明确拒绝证据、回执不完整，或进程在发送调用后丢失；禁止自动重发 |

多个进程以 SQLite 原子事务竞争同一条 `pending`。恢复只在旧 owner 的 PID 不存在，或同 PID 的启动身份明确改变时进行；超时本身不授予接管仍活着进程的权限。旧 owner 确认死亡且 `invoked_at` 为空时可重新排队；已记录调用时收敛为 `unknown`。旧 epoch 不能继续写回。

`DeliveryWorker` 由运行时管理独立线程，不自行建后台线程。HTTP 和 CLI 调用放在受控子进程中，单次发送及其认证/原消息查询共享 30 秒绝对期限；停止信号终止本 worker 的进程组。HTTP 禁止自动重定向、忽略环境代理，响应 JSON 有体积上限；CLI 标准输出和错误有体积上限，原始诊断不入 outbox。凭据仅用于当前调用，不进入日志或送达记录。

只有尚未调用发送的认证/查询传输失败，或子进程明确未启动等证据，才能自动重试，最多 3 次并退避。调用后超时不能被当成“肯定失败”。如果平台响应已经拿到而本地 SQLite 暂时写入失败，同一 worker 的下一轮仅重试保存该回执，不重新调用平台；进程随后死亡则按持久化的调用标记保守处理。无法安全保存的平台回执转为静态 `unknown`，不回显其中的异常诊断。

桌面结果已经在原会话历史内，outbox 直接保存 `sent` 和 `local_history` 回执，不触发网络发送。IM 不可送达时，结果仍可通过同会话 `/task <job_id>` 查询；查询显示任务状态与送达状态，两者不能混淆。

## 身份、引用与平台回执

每次发送都重新核对当前启用状态、配置身份快照和 `DesktopStore.allows` ACL；配置身份变化、权限撤回或个人回复入口不能继续发送。`dws-personal:` 指定群个人回复始终不进入工程链路。

CLI 异步路径要求显式 `profile`；使用环境默认账号的旧消息没有足够稳定的身份依据，结果保留在本地，送达失败。profile 字符串是本机配置引用，不是远端账号所有权的密码学证明；同名 profile 在外部被重新配置的情况仍需要平台环境验收。

| 路径 | 身份与原消息 | `sent` 所需证据 | 当前限制 |
|---|---|---|---|
| 钉钉 Stream 群 | 固定 robotCode/app key、显式 DWS profile；先按原消息 ID mget，核对原群并取得原作者，再 `send-by-bot --reply --ref-sender` | CLI `success=true` 且有 `processQueryKey` | 是平台接受请求，不是已读；原消息查不到时不降级 |
| 钉钉 Stream 私聊 | 当前企业应用获取 token，固定原 sender ID；`oToMessages/batchSend` | HTTP 200、有 `processQueryKey`，且没有无效、流控或被过滤收件人列表 | 无原生引用，附原问题的转义短摘录；只使用当前调用的 token |
| DWS 群/私聊 | 显式 profile、原 conversation ID 或原 openDingTalk ID，稳定 idempotency key | `success=true`、`openMessageId`；群还必须返回匹配的 `openConversationId` | 本路径不新增原生引用保证；只有 `openTaskId` 时为 `unknown` |
| 固定钉钉 webhook 群 | 当前 token 与显式原群绑定；身份快照包含 token 的单向指纹 | HTTP 200 且整数 `errcode=0` | 无平台消息 ID、无原生引用；配置绑定不是平台侧所有权证明 |
| 飞书 CLI | 显式 profile，固定 `--as bot`，对原 message ID 执行 `+messages-reply` | CLI `ok=true`、`identity=bot`、`message_id` 和匹配原群的 `chat_id` | 超时或失败不转为另一次 chat send |
| 飞书 HTTP（配置 sdk 模式） | 当前 app ID 获取 tenant token，对原 message ID 的 `/reply` 发送纯文本 | HTTP 200、整数 `code=0`、`message_id` 和匹配 `chat_id` | 这是结果发送适配；不新增接收器平台验证结论 |

新配置 `dingtalk.webhook_conversation_id` 默认空，仅服务异步工程结果。存在 webhook token 时，只有该字段非空且等于原消息 `chat_id` 才能使用它；绑定缺失或不匹配直接失败，不改用 DWS 用户身份。token 变化也会导致原快照不匹配。该字段由运维明确设置，本轮未改真实配置。旧同步 webhook 路径不读取这个新字段。

钉钉和飞书 HTTP token 均按调用取得，不缓存、猜测有效期或持久化 token。认证失败发生在消息写入之前，可以有限重试。发送接口的未知响应仍须保守处理，不能因下一次 token 可用而自动补发。

## 查询核对与证据强度

本轮核对本机 DWS v1.0.62（70323e14，2026-09-16）的命令 schema，以及 lark-cli 1.0.96 的命令 help/随包说明；只读取帮助资料，没有使用真实 profile 访问聊天。

DWS schema 提供 `chat +messages-query-send-status --open-task-id`，但该版本的结果 schema 为空，尚不能据此定义可靠自动终态映射。代码保留安全 `open_task_id`，不会把 pending task 当作已送达消息。钉钉官方 SDK 还提供基于 `processQueryKey` 的单聊已读查询，查询字段存在不等于本项目已经集成自动对账。未知发送若没有可靠回执标识，也不能用正文搜索结果猜测是否已经发送。[钉钉官方 SDK robot_1_0](https://github.com/alibabacloud-go/dingtalk/blob/v1.7.46/robot_1_0/client.go)

P5 的 `/task` 完成同会话本地状态与原结果查询。自动平台查询、人工核对后更新 unknown 的管理入口，以及各平台真实送达/已读验收尚未实现或执行；不能将本轮 mock 通过写成实际消息已送达。unknown 保持待核对，不被后台悄悄重发。

接口字段另对照了钉钉官方 [OAuth SDK](https://github.com/alibabacloud-go/dingtalk/blob/v1.7.46/oauth2_1_0/client.go)、[DWS 命令 Wiki](https://open.dingtalk.com/dingtalk-dev/wiki)、飞书官方[消息概述](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1)、[回复消息](https://open.feishu.cn/document/server-docs/im-v1/message/reply)及官方 SDK 的[请求体](https://github.com/larksuite/oapi-sdk-python/blob/v1.6.1/lark_oapi/api/im/v1/model/reply_message_request_body.py)和[响应体](https://github.com/larksuite/oapi-sdk-python/blob/v1.6.1/lark_oapi/api/im/v1/model/reply_message_response_body.py)。动态网页正文不可读的字段以官方 SDK 和随包 CLI 契约交叉核对，没有使用示例 ID 访问平台。

## 验证与回退

组件测试位于 `tests/test_delivery_outbox.py`、`tests/test_delivery_sender.py`，当前 38 项通过，覆盖事务回滚、稳定分段、真实双进程竞争领取、发送 owner 子进程退出恢复、发送前后故障、回执落库重试、身份和 ACL 变化、平台回执 fixture、子进程停止及输出上限。完整回归结果由阶段报告统一记录。

回退前停止新运行时，核对 pending/sending/unknown 清单及工程结果，防止新旧发送器同时发送。保留 delivery 表、结果事件和原会话历史；不删除记录，不将 unknown 重置为 pending，不破坏性降级数据库。恢复旧配置或旧同步模式不赋予补发未知结果的权限。

P6 桌面已单独展示工程和送达状态，提供同会话任务详情与公开事件分页；仅 queued/未领取工程可取消，取消结果同样按原来源进入 outbox。详见[桌面 API](desktop-agent-api.md)。本轮用户明确只隔离验证，真实收发留 P7。

## v1.14.0 普通 IM 回复

Deep Agents Bridge 在接收事务中登记新 IM 回合的发送身份与格式预算。回复与送达步骤在同一 SQLite 事务提交。普通接待使用独立的 reply_admissions、reply_deliveries 表，共用工程发送器的领取、回执保存、调用标记和死进程恢复。开启的接收平台负责普通回复，桌面可通过带令牌的 `GET /conversations/{cid}/turns/{tid}/deliveries` 查询本轮步骤、尝试次数、错误类别和总体状态。

短回复直接发送。长回复分别登记引言与 Markdown 文件，确认文件未发出时才允许降级为分段文本。个人回复仍逐段以已验证本人身份引用原消息。输入已保存而 Bridge 中断时，恢复调度重新核验会话顺序、所有者及原身份。仅登记新接收的回合，升级前的历史回复不会被排入发送队列。

持久发送要求 webhook 明确绑定原群。CLI 使用隐式账号时，原进程可发送，跨进程重启后无法核实原身份的记录标为失败。显式账号、群消息和个人回复仍按各通道核对。已取得平台回执但本地写失败时只重试保存回执。发送后进程丢失或平台回执不充分时保留 unknown。已提交只表示平台接受请求。

切换前检查 reply_deliveries 的 pending、sending、unknown 并备份库及原件；P7 预检已识别 reply_delivery:1。回退保留记录，通过新版本核对旧队列。文件、回执与重启检查在隔离环境使用模拟平台完成，真实平台收发待验证。
