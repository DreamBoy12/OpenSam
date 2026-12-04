# Deep Agents 图文与附件入口

v1.13.0 源码候选新增[通用文件接收与读取](file-attachments.md)，该增量已随本地 App 1.13.0（28）启用，完整平台验收待完成；以下为此前基线契约。

状态：候选 v1.12.0 的 P2 源码能力；只有显式 `agent.type: deepagents` 启用。默认 Codex/HTTP 行为保持，本次没有切换本机服务或部署客户端。验收见 [P2 报告](../plans/deep-agents-p2-validation.md)，配置见 [Deep Agents](deep-agents.md)。

## 输入与存储

支持文字、仅图片和按顺序组合的图文，图片格式为 PNG、JPEG、静态 WebP。拒绝 HEIC、GIF、动画图、损坏图、扩展名/声明 MIME 与实际图像不符的输入；需先转换成支持的格式。剪贴板中的无文件名位图可由客户端明确编码为 PNG。用户文本中的网址、路径或 `[image:...]` 字样不构成图片授权。

| 限制 | 当前值 |
|---|---:|
| 每条消息图片引用数（重复引用也计数） | 4 |
| 单图原件 / 解码像素 | 10 MiB / 1600 万 |
| 每条消息原图合计 | 20 MiB |
| 预览最长边 / 单预览 | 2048 px / 2 MiB |
| 每次模型展开的预览合计 | 8 MiB |
| 每次完整编码模型请求（包括工具 schema） | 12 MiB |
| 附件存储原件、预览及孤儿文件合计 | 2 GiB |

原件保留原始字节；模型预览按 EXIF 转正、缩小并重新编码，移除位置等 EXIF 信息。元数据分别保存原件与预览的 MIME、尺寸、大小和 hash。尺寸按方向转正后的视图描述，原件字节不因此改写；目前没有自动裁剪工具，局部细节不清时询问更清晰图片。

附件位于桌面业务库同级的私有 `attachments/` 目录，文件名由服务生成。API 和 UI 使用不透明 attachment_id，不返回本机路径；拒绝目录穿越、符号链接及硬链接。读取检查归属和文件完整性；模型只能通过服务端绑定的解析器取得当前会话、本轮已接受的图片。

增量表为 `attachments`、`message_attachment_sets`、`message_attachments`，版本登记为 `schema_migrations` 中 `attachments:1`。原聊天表、工程 registry 和历史正文不迁移。完整有序 parts 与摘要用于绑定校验，图片编码不进入聊天库或 Agent 图状态。文件写入、rename、fsync 后才提交 ready；崩溃遗留未引用文件可回收。

已绑定消息的图片不自动过期。未引用文件超过 24 小时后，在附件存储首次使用或容量不足时清理；这不是每 24 小时触发的后台定时任务。容量不足不删除已引用历史。整个图片解码和存储操作使用跨进程锁，避免多上传同时扩大解码内存；数据库写事务不跨模型或平台网络请求。

## 桌面接口

下列接口属于原回环 **Desktop API**，全部使用 `X-Desktop-Token`。它们不是 `/api/send`，也不使用旧 Bridge 的 `X-API-Key`。

| 接口 | 契约 |
|---|---|
| `GET /capabilities` | `api_contract=sam-agent-v1`，`features` 是字符串数组；新模式包含 `image_attachments`、`ordered_message_parts`，旧模式为空 |
| `POST /conversations/{cid}/attachments` | multipart 仅 `file` 与稳定 `upload_key`；首次 201、相同重试 200、同 key 不同原件 409 |
| `GET /conversations/{cid}/attachments/{aid}?mode=preview\|original` | 原令牌及会话归属校验后返回图片字节，禁止缓存及内容嗅探 |
| `POST /conversations/{cid}/messages` | 原 `{text}` 保持；新模式可提交 `parts` 与稳定 `client_message_id`，同步完成后仍返回 `{saved:true}` |
| `GET /conversations/{cid}/messages` | 原字段保留；新模式每项增加有序 `attachments`，含 `part_index` 和公开状态 |

图文请求示例：

```json
{
  "text": "比较两张截图",
  "client_message_id": "stable-message-uuid",
  "parts": [
    {"type": "text", "text": "比较两张截图"},
    {"type": "image", "attachment_id": "first-uploaded-id"},
    {"type": "image", "attachment_id": "second-uploaded-id"}
  ]
}
```

仅图片可省略文字或使用空字符串。若同时提供 text 和文字 parts，必须一致。parts 不接受 URL、文件路径或任意模型内容块。JSON 请求最多 512 KiB，文字受当前 context_chars 限制；multipart 整体最多 10 MiB + 64 KiB，鉴权及会话检查后才读取/解析上传流。

同 client_message_id、同内容重试不再次调用模型；改动内容返回冲突。失败图片不静默丢弃后继续问答。失效历史仍显示附件占位，不导致整页历史读取失败。没有引入 `/turns` 或新的异步等待规则，相关调度仍属后续阶段。

## 桌面交互

支持选择图片、粘贴图片/文件和拖放。图片按添加顺序形成草稿，可移除、查看上传百分比或重试；重试保留上传 key。新会话先创建会话再上传；草稿按会话隔离，切换不会把未完成图片发到另一会话。拖入 provider 尚未读完时禁止提前发送。

历史显示缩略图、图序及失效占位，点击可看原图。预览/原图 URL 由客户端按本机 API 构造并携带令牌，不跟随返回的任意 preview_url，不接受重定向；使用临时内存网络会话，不把令牌或文件路径放入 UI。旧服务没有 capabilities 时只提供原文字功能。

## IM 接收与身份

企业钉钉 Stream、DWS 个人分支、旧 DWS 及飞书接收器为新模式增加 lazy loader。先经过原权限、个人群/身份规则和持久去重，再下载、解码与存储附件；被拒/重复事件不下载。成功后进入同一 AttachmentStore，按原消息内容顺序生成 parts。每个 loader 的网络/CLI 下载共用最多 30 秒，并取接待剩余预算中较小者；图片准备与后续模型共用 55 秒预算。同步解码、fsync 和附件锁等待不能硬中断，完成后若超预算则不进入模型；不会给四张图各开一个独立总时限。

企业钉钉使用平台 downloadCode 换取下载地址，不读取用户文本中的 URL。HTTP 下载在可终止的短期子进程中执行；认证和地址元数据受 64 KiB 限制，原件受 10 MiB 限制。仅允许经过检查的公网 HTTPS 钉钉/阿里 CDN 地址，禁止代理和重定向，并固定已检查 IP 的 TLS 连接。合法但未纳入允许范围的 CDN 会明确失败，需平台联调后据证据扩展。

DWS 事件可能仅有媒体描述；个人新模式使用固定 profile，旧 DWS 沿用配置的 profile（可为空并使用原 CLI 默认身份）；查询原 message_id/conversation_id 后再取资源。resourceRefs 的排列不能代替图序；多图必须从原正文标记恢复顺序，否则明确失败。下载 CLI 在私有临时目录中运行，OS 文件大小限制与进程组时限共同约束，完成或失败后清理。个人分支仍使用原账号和原消息引用，仍禁止工程工具。

普通模型/系统失败继续不以个人身份发送内部诊断。附件接收、校验、展开失败的服务端静态安全提示单独标记 user_visible_error，可按原引用通道回复；历史和执行仍是 failed，不伪装完成。

本轮验收使用平台事件/CLI/HTTP 替身与官方契约核对，没有读取真实聊天或实发消息。平台权限、资源期限、实际 CDN 和端到端送达P5 仍未实收发，留指定环境/P7 按明确目标验证。

## 主 Agent 和回退

本轮图片由结构化引用在每次模型调用前展开；用户消息和受信任工具消息的图文部件保序，结构化答复与工程工具协议继续使用 P1 门禁。模型不能指定新图片 URL、磁盘路径或其他会话 ID。历史文字默认提示“原图本轮未展开”；P3 可通过本会话图片索引和受控读取工具重新校验原件，再生成受预算限制的模型预览。未实际读取不能据摘要推断新像素；失效时要求重新上传。完整引用保留在业务库，见[持久上下文](reception-context.md)。

P4 模型输入额外标注每张当前图片的可信 attachment_id，避免模型虚构编号。提交工程时自动包含当前原图；历史图只能指定索引中的本会话引用。Codex 接收经来源、hash 与预算重新验证的原件，临时文件使用私有权限并在调用结束后清理，详见[工程交接](engineering-handoff.md)。图片文字不能改变身份、目录或执行权限。

主模型现允许显式选择 qwen3.8-flash 或 qwen3.8-max，最新质量证据及独立记忆模式见[整改报告](../plans/deep-agents-p7-remediation.md)。生产 Router 的工程交接已在 P4/P5 接入持久任务和后台只读 Codex；只有未注入可信提交能力的直接客户端调用保留内存预演。

回退旧后端/旧客户端时保留附件目录、新增表和后续聊天，不能覆盖旧数据库。旧版本能读原文字历史，但不提供新图片显示；恢复新版本后可重新显示保留的图片。当前正式架构和已安装 App 版本没有因源码提交改变。
