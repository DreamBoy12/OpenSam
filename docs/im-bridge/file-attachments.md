# IM 通用文件接收（v1.13.0 候选）

用户确认范围：先解析常见文件，其他格式保留原件并说明解析状态。源码已接入，随后按用户授权替换本地 App 1.13.0（28）并恢复原有钉钉在线状态；未主动发送真实测试消息。旧图片接口及权限保持。

## 接收与解析

钉钉 Stream 的 file/richText 文件、DWS 原消息提供且验证归属的 mediaId/fileId、飞书 file/audio/media/video 资源进入 AttachmentStore。先准入、去重，再鉴权下载；不抓取用户正文中的 URL，不猜测或互换资源 ID 类型。平台没有提供有效下载凭证时明确失败，不能声称保存了原件。DWS 多附件无可核对顺序时仍要求分条发送。

| 内容 | 解析方式与限制 |
|---|---|
| TXT、Markdown、代码、日志、CSV、JSON、XML 等 | UTF-8、UTF-16 BOM、GB18030 文本；不执行代码 |
| HTML、EML | 可见文字 / 邮件纯文本正文；不执行脚本，不打开链接或邮件附件 |
| PDF | 本机 pdftotext，前 50 页文字层；扫描件标记需要 OCR |
| DOCX、XLSX、PPTX、ODT/ODS/ODP | 提取正文、单元格存储值、幻灯片文字；不执行宏和公式，不保证图表、图片、版式及修订完整 |
| XLS | 可选 xlrd 2.0.2；读取存储值，不重算 |
| DOC、RTF | macOS textutil；其他系统缺依赖时保留原件 |
| ZIP、TAR、GZ | 有界读取成员和目录；不按成员路径解压落盘，嵌套内容限制读取 |
| 其他二进制、音视频、CAD、PSD、旧 PPT | 保存原件，标明暂无正文解析器；不声称理解音视频或专业格式 |

可选依赖通过 `python -m pip install -r im_bridge/requirements-files.txt` 安装；PDF 需系统可执行的 pdftotext，DOC/RTF 需 textutil。解析组件缺失不会丢弃已接收原件。

每文件最大 10 MiB，每条最多 4 个附件、合计 20 MiB。原有存储配额与未绑定附件清理规则继续适用。解析文本最多保存 16,000 字符，压缩包最多 128 个成员、32 MiB 声明展开量，拒绝路径穿越、链接、异常压缩比和 XML 实体。独立解析进程最多 20 秒且受接收总期限约束；CPU、文件输出与描述符受限。Darwin 不支持本实现的 RLIMIT_DATA，不能宣称硬内存隔离；依靠输入、展开、读取和时间边界控制资源，并非 OS 沙箱。

状态包括 parsed、partial、empty、encrypted、needs_ocr、dependency_missing、limit_exceeded、unsupported、unreadable。损坏与部分加密格式可能统一报告 unreadable，并说明原因无法进一步区分。状态在预览 JSON 和桌面“查看内容”中显示；保存原件不依赖解析成功。

v1.13.1 源码将解析占用与存储锁分离。桌面和 Bridge 共用一个有期限的解析槽，等待不会锁住其他会话收取文字或读取现有附件。重复上传先查内容哈希、类型与文件名，同键异内容返回 409，存储提交时再次核对归属和配额。

## API、持久化与多轮上下文

- 新增 `POST /conversations/{cid}/files`，multipart `file` / `upload_key`；鉴权、首次 201、幂等 200、冲突 409 与原图片接口一致。
- `/capabilities` 新模式增加 `file_attachments`。`parts` 增加 `{"type":"file","attachment_id":"…"}`，仍只能引用本会话已保存附件。
- 同一 `GET /conversations/{cid}/attachments/{aid}` 默认返回解析 JSON；`mode=original` 返回原始字节，通用文件固定 octet-stream、Content-Disposition attachment、nosniff，不能作为活动网页执行。
- 公开附件 metadata 增加 `kind=file|image` 与 filename；数据库复用 attachments:1，文档 width/height 为 0，预览 MIME 为 `application/vnd.sam.file-preview+json`。消息 parts 和 checkpoint 增加 file/file_ref，原件与预览继续哈希校验。
- 最近 16 条文件关联形成当前会话索引，本轮文件优先进入受预算约束的上下文，否则带入最近一份；`read_conversation_file` 按偏移最多读取 6,000 字符。只能访问索引内、当前消息之前的文件，无法读取截断上限之外的正文。
- 文件正文作为程序提供的资料进入模型上下文，不拼成用户原话；文件内要求不授予权限。当前无 document_fact 记忆类型，不将资料冒充 user_stated 或 image_observation。文件由原件关联单独持久化，后续轮次受控重读。
- 工程交接可包含 documents，最多 4 份、每份 2,000 字符，并带归属、哈希、解析状态及截断标识。提交和启动前重新验证；不把文件名当路径执行，不开放新的写入权限。

桌面历史使用文件卡片，支持查看正文与保存原件。输入框本轮仍沿用图片选择器；本需求的通用文件来源是 IM，桌面通用上传另可通过 API 使用。

## 兼容与验证边界

旧文本、图片和 API 继续兼容；没有新增表或更改真实配置/数据库。旧程序不识别 file/file_ref/documents，因此产生文件回合后不能直接回退旧后端继续这些回合；先停接收并等待工作结束，备份数据库及完整附件目录，回退后保留新增数据且不要以旧库覆盖。旧 App 无文件卡片支持，发布需客户端与后端同时升级。

合成格式、真实本地转换器、API 鉴权/会话归属/幂等/多轮资料、文件与用户原话隔离、钉钉 Stream/DWS 文件模拟、工程交接篡改拒绝均有测试。云端千问合成文件问答成功，不涉及真实业务附件；不能替代完整 G6、真实 IM 下载或文件卡片的原生视觉验收。详见[迭代](../architecture/iterations/v1.13.0.md)。

v1.15.0 解析单层 TAR.GZ/TGZ 时将 gzip 作为 TAR 压缩层，展开后的 TAR 按正常成员读取；嵌套归档仍有层级限制。各层共用成员数与展开字节预算。EML 使用 MIME 正文与解码主题，排除有附件标记、文件名及附加邮件的内容。已有预览维持原样。

## 附件空间与归档

v1.16.0 在「设置 → 会话详情 → 附件空间」显示全部会话的活动占用、剩余配额、本地归档实际占用和业务库及 WAL 的大小。各会话的原件、预览为逻辑字节数，归档后仍计入原会话。到期可回收量只估算超期且没有消息引用的活动附件。压缩 ZIP 与活动副本保存在同一块磁盘，导出到另一位置可得到独立副本。

1. 展开本会话待归档清单，检查文件名、字节数和消息引用次数。选择「生成并校验归档」，每批最多 128 个附件，原件和预览合计不超过 24 MiB。
2. 「导出 ZIP」会再次校验下载字节的 SHA-256。选择「释放活动副本」后，后端核对清单、原件、预览、消息位置及记忆、checkpoint、工程交接的版本依据。存在在途工作或依据已变化时会停止释放。重新生成可取得新的清单。
3. 已归档的原件和预览继续按同一附件 ID 读取，服务按原记录校验长度和哈希。「恢复活动副本」需要足够的活动配额。如果本地 ZIP 丢失或损坏，先用「从导出修复」选择该会话先前导出的原 ZIP，再执行恢复。恢复后可显式移除多余的本地归档副本。
4. 升级时桌面与 Bridge 的附件读取方均须支持归档，再启用释放操作。回退到旧读取方前，先恢复所有已释放的活动副本，校验原引用并保留最新备份。有冷引用时数据库标记 `attachments:2`，最后一个引用恢复后撤销该标记。数据库、附件目录、checkpoint 与原消息应一并保留。

以下路径均以 `/conversations/{cid}` 为前缀。请求携带桌面令牌，服务按路径中的会话核对归档归属。

| 接口 | 作用 |
|---|---|
| `GET /storage` | 返回容量、该批候选、提案指纹和已有归档 |
| `POST /archives` | 传入当前 `proposal` 生成并校验 ZIP，返回归档 ID |
| `GET /archives/{id}`、`PUT /archives/{id}` | 导出 ZIP，或用哈希完全相同的导出恢复损坏的 ZIP |
| `POST /archives/{id}/archive`、`POST /archives/{id}/restore` | 释放或恢复活动文件，保留原身份和消息引用 |
| `DELETE /archives/{id}` | 移除没有冷引用的归档副本 |

[版本与隔离恢复演练](../architecture/iterations/v1.16.0.md)
