# CyberSAM 本地个人助手（OpenSam 开源版）

CyberSAM 是面向单工作空间多 Agent 协同的本地个人助手 App，支持接入本机 Codex、HTTP Agent 以及可选的飞书、钉钉、微信渠道。原生界面采用基础静态外观，不含语音、AI 球、表情与动态背景。

使用前请先阅读 [平台独立授权与凭据说明](../AUTHORIZATION.md)，使用你自己的账号完成 DeepSeek 及所需 IM 平台的授权。

## SAM 日常对话

从 v1.40.0 候选起，读完回复后可在末行核对谁参与处理。例如 `[本任务由 Sam 加 Codex：「登录改造」处理完成]` 表示 SAM 接待，Codex 在对应会话中返回结果。单独作答显示 Sam，追问和执行异常分别显示当前状态。OpenSam 0.2.0 开启主题路由后，只读 Codex 问答和评论可以在同一主题复用只读会话。独立的单次问答标为临时会话。桌面复制、Markdown 附件和发送到 IM 的末行使用同一份执行记录。

从 v1.35.0 起，原生 App 打开已有 Codex CLI 配置时，默认由内置 SAM 接待桌面聊天和已启用的 IM。v1.42.2 在「设置 → DeepSeek API」填写或更换密钥，点击「保存并检查」。也可从服务管理、SAM 详情或 DeepSeek 启动异常提示进入。保存后输入框会清空，页面仅显示凭据状态和账户模型检查结果。真实密钥由 macOS 本机钥匙串加密保管，状态目录只保存引用标记。旧版在「设置 → Agent → SAM」填写的明文密钥，会在首次使用时迁移。钥匙串锁定或两处凭据不一致时，按提示解锁或重新保存。没有本机配置时也可通过控制进程的 `DEEPSEEK_API_KEY` 提供凭据。

- 直接提问或贴图，`deepseek-flash` 处理日常对话。试试「记住我偏好简短回复」或「添加待办，周五交方案」，再问「我的待办有哪些」。记录归属当前会话及发言人，支持修改、查询、删除和标记完成。
- 请求「整理我们之前讨论过的长期偏好」时，Flash 可调用 `deepseek-v4-pro` 核对长历史并提议更新。本轮工具结果和最终回复一起写入本机 SQLite。待办保存在 CyberSAM。
- 从 v1.36.0 起，也可以问「结合上次的排期截图，截止日期是哪天？」。V4 Pro 查阅本会话中这位发言人的文字记录，需要读图时点选本轮或此前成功对话所附的图片。V4.1 Flash 读取所选图片，分别报告看清的内容与不确定之处，Pro 据此回答或更新记忆。图片缺失或无法辨认时会提示补发。一次核对最多 16 张图片，每批最多 4 张。两个模型共用上述 DeepSeek API Key。
- v1.38.0 起，直接问“为什么注意力机制要缩放”由 Codex 回答。输入“@其他已配置标识 解释注意力机制”会交给点名的 Agent。单纯记录“明天读 Transformer 论文”沿用待办流程。Codex 停用、不可用或未获评论授权时会提示原因。
- 从 v1.37.0 起，SAM 会就需要明确的目标、操作或交付物追问。可以直接接着回答，或在补充时点名其他 Agent。当信息足够时，SAM 可自行回答、完成本机待办，或把整理稿、相关问答与最新更正交给目标 Agent。原聊天会显示下游的实际答复。说「取消任务」可结束追问；对暂缓派单的任务可以回复「现在可以转交」。
- 在「设置 → Agent」选中一个下游 Agent，可填写「擅长的任务」帮助 SAM 按职责分发。点名时沿用所选目标。同一群的成员分别保存自己的澄清信息。遇到没有执行回执的派单，可以先在目标 Agent 核对状态。
- 在桌面或已接入的飞书、钉钉聊天中用 @别名 点名 Agent。可在「设置 → 入口与 Agent」指定默认回复者、允许名单和模型。
- 「设置 → Agent → SAM → 绑定微信」可扫码绑定本人微信 iLink 私聊，按手机提示输入配对数字。绑定成功后 App 托管接收进程，处理文字、图片和回复。微信账号授权与模型密钥分别配置。
- 从 OpenSam 0.2.0 起，桌面与独立接收器都读取自己的 YAML 配置。Codex CLI 模式默认启用 DeepSeek 接待和主题续聊。可用 `agent.topic_routing: false` 单独关闭主题分流，或用 `agent.loop_enabled: false` 切回直接执行。

模型能力见 [DeepSeek 视觉接口](https://api-docs.deepseek.com/guides/vision/)和[模型表](https://api-docs.deepseek.com/quick_start/pricing/)。个人微信采用[腾讯 iLink 协议](https://github.com/Tencent/openclaw-weixin/blob/main/docs/protocol_zh_CN.md)。

从 v1.23.1 起，可左右拖动「对话记录」与聊天区之间的竖线，App 会记住调整后的侧栏宽度。

从 v1.25.0 起，会话列表和聊天页优先显示群名或联系人名。缺少名称时，使用首条消息片段或「图片对话」「附件对话」这样的标题。会话详情可查看原聊天 ID。

从 v1.27.1 起，聊天框在后台刷新时保留当前拼音和草稿。选词期间发送按钮暂不可用，确认候选后即可发送。

从 v1.27.6 起，「新对话」、对话搜索和消息输入框会透出「设置 → 外观」中选用的工作区背景。macOS 辅助功能的「降低透明度」会为这些控件使用实色底。

从 v1.27.7 起，聊天卡片、设置表单以及原图、文件、身份和权限等面板也会透出同一工作区背景。按 Esc 或使用面板内的关闭入口可返回原页面。

从 v1.27.10 起，cyberSAM 权限页默认直达飞书并隐藏钉钉入口；用户消息改为高对比正文加左侧红/绿来源色条与徽章；助手消息新增一键复制及块级 Markdown 排版；输入框随内容自动增高；聊天顶栏可直接查看会话详情；后台轮询引入判等防重绘与空闲退避。

从 v1.27.11 起，助手回复正文升级为纯原生离线富文本渲染，支持行内与块级 LaTeX 数学公式、代码块语法高亮、行内代码胶囊、安全外链、Callout 提示框与任务清单。

从 v1.27.12 起，用户消息整体向右对称布局（头像、发送者名称、来源徽章、时间及气泡右对齐，红/绿来源色条镜像至卡片右侧），并修复含多项行内代码或粗体嵌套行内代码的富文本渲染异常。

从 v1.27.13 起，移除侧栏「新对话」按钮，双击左上角 Sambot 头像或下方 `SAM` 标题行即可打开新对话（`⌘N` 快捷键与单击互动继续保留）。

从 v1.32.0 起，在本机对话输入框的任意非邮箱、非代码区间输入 `@` 或 `＠` 即会弹出「可点名 Agent」浮动选择列表，支持继续键入按标识或名称过滤、方向键上下选择、`Enter` / `Tab` / 鼠标点击确认与 `Esc` 关闭；确认后自动规整为句首唯一 `@标识 ` 点名，并在输入框底部显示可一键清除的「本条 · Agent」提示。

## 外部服务设置（v1.28.0）

打开设置首页，按消息与文档分组查看四个来源。展开私聊可调表情回执，展开评论可选择已登记的文档和作者。开关只作用于后续入站；接收器回读规则版本后显示生效状态。文档监听按本地及飞书分别控制，共用的基线、同步、发布与历史见「文档同步策略」。

## 与 SAM 的关系

| 项目 | SAM | cyberSAM |
|---|---|---|
| 构建命令 | `bash macos/build.sh` | `bash macos/build-cybersam.sh` |
| 产物 | `macos/dist/SAM.app` | `macos/dist/CyberSAM.app` |
| bundle 标识 | `local.coding-harness.desktop` | `local.cybersam.desktop` |
| 图标 | `Assets/HarnessIcon.png` | `Assets/HarnessIcon.png` |
| 默认外观 | 跟随系统 | 浅色（仍可手动切深色） |
| 通道 | 钉钉 + 飞书 | 默认飞书，可配置钉钉、绑定本人微信 |
| 控制服务端口 | 8790 / 8791 | 8792 / 8793 |
| 数据与日志 | `./data/`、`./logs/` | `./data/cybersam/`、`./logs/cybersam.log` |

源码、测试和已实现的通道能力是共享的；cyberSAM 不复刻一份 IM Bridge。差异集中在身份、默认外观和上面这几处配置取值。

## 构建

```bash
# 在仓库的 macos 目录下
bash build-cybersam.sh
```

构建沿用 `build.sh` 的流程（`swift build -c release`、生成 icns、写 Info.plist、ad-hoc 签名），只是把 App 名、bundle 标识换成了 CyberSAM 的取值。可执行文件仍叫 `HarnessApp`（SwiftPM 产物名），对外身份由 bundle 决定。

首次构建需要本机 Python 运行环境（`.venv/bin/python`）；可用 `HARNESS_APP_PYTHON` 指定其它解释器。

## 配置

```bash
cp cybersam.example.yaml config.yaml
# 填写 feishu 段与本地路径后启动
```

示例文件默认关闭钉钉、只启用飞书 `cli` 模式（基于 `lark-cli`，不在配置里保存 `app_secret`），并把端口设为 8792 / 8793。

从 Finder 或 Dock 打开 v1.34.0，App 会连接本地控制服务，启动已配置的 Agent 桥接、文档监听和启用的 IM 接收器。「设置 → 服务管理」显示每项的就绪状态。按 ⌘Q 退出时，App 等待控制进程回收这些服务。关闭一个窗口仍可保留 App 进程。

聊天与飞书接收分开配置时，`desktop.independent_feishu_config` 指向接收配置，路径相对于桌面 YAML。接收器沿用原会话库和权限，桌面 Python 需加载线程安全的 SQLite 3.51.3 或更新版本。省略此项时按当前配置启用的通道启动。飞书 CLI 以平台订阅就绪回执确认连接。已有其他入口启动的接收器时，服务管理会提示进程冲突，用户可以在核对身份后停止原实例并重试。

本机扩展通过 `desktop.local_services` 登记名称、命令参数列表及工作目录，可用 `when_file_exists` 指定启用标记。工作目录和标记路径均相对于桌面 YAML。命令直接作为子进程运行。子进程完成端口绑定或任务队列初始化后，向私有管道 `CYBERSAM_READY_FD` 写入一行 `{"ready":true}`；初始化失败时写入一行包含可公开诊断的 `{"error":"原因"}`。每项等待 12 秒。配置 `desktop.service_token_env` 时，控制服务为本次启动生成随机令牌，通过所指定的环境变量提供给本地桥接与 Agent 路由。

某项启动失败时，主窗口提示服务名与原因，其他服务继续运行。「重试异常服务」重新检查失败项。可使用「查看日志」定位控制服务、IM 和本地扩展的对应日志。

飞书侧前提：

1. 本机可用 `lark-cli`，并已完成 `lark-cli config init` 与 `lark-cli auth status` 检查。
2. 应用已订阅 `im.message.receive_v1` 事件，机器人被拉进目标会话。
3. 需要限制范围时，设置 `feishu.allow_group_only: true` 并填写 `allowed_groups`。

## 桌面 Agent 设置 v1.18.0

在 cyberSAM 中连接本地服务，再打开「设置 → Agent」。首开提供 Codex CLI 条目，使用当前本机 Codex 登录，可按 Agent 指定已获账户支持的模型。添加兼容 HTTP Agent 时填写显示名称、点名标识、完整 Chat Completions 地址和模型 ID。服务要求 API Key 时填写本地环境变量名。配置状态表示 CLI 发现或基本设置通过，实际服务可用性可发一条测试消息核验。

在「默认回复者」选择已启用的 Agent，点击「保存」。普通消息使用默认项。聊天区支持直接输入 `@` / `＠` 从弹出候选框选择 Agent，也可使用底部「点名」菜单、句首 `@标识 问题` 或「请用 Agent 名称回复：问题」为本条指定后端。下一条普通消息仍走默认。回复头标出实际 Agent，如果指定项不可用，聊天区显示原因。

Agent 设置随所用本机数据库保存。首期适用于 Codex CLI 基线下的原生桌面文字对话。缺少 `config.yaml` 时，该 App 可用同仓库的 `cybersam.example.yaml` 启动桌面服务。其他已有配置模式可选择原来的配置文件继续使用。飞书和 TRAE、DeepSeek Harness 原生适配待单独联调。

## 文档变更监听 v1.19.0

在 CyberSAM 本机启动配置中填写 `document_watch.root`，指向含知识工具与试点清单的绝对工作区路径。可选项 `document_watch.python` 指向安装了 FSEvents 与飞书 SDK 依赖的本地解释器，`document_watch.recipient` 指向已配置消息权限的本人飞书 open ID。飞书 CLI 复用该实例已配置的 profile。凭据与目标工作区均不加入 Git。

连接 App 后打开「设置 → 文档变更监听」，核对基线、启用来源、保存设置。初次使用先仅监听，并检查「处理记录」。只有核对差异并开启自动更新后才写入本地并触发图谱发布，飞书正文回写另有可见开关。工作进程归本地控制服务持有。退出 App 或关闭监听后停收，恢复时补查。版本与已核验阶段留在知识工作区运行区。

## 飞书私聊表情回执（v1.22.0）

将 `feishu.acknowledge_reaction` 设为 `true` 并重启接收器。在当前配置允许的私聊发一条文字、图片或文件，原消息下应显示机器人添加的「收到」。机器人需具备发送消息表情回复权限。表情表示消息进入处理，答复和附件结果随后返回。表情接口失败时，接收器继续处理原消息。

## 飞书私聊附件（v1.21.0）

在飞书中打开 `cyberSam` 私聊，发文字、PNG／JPEG／WebP 或普通文件。图片以原图交给支持图片输入的 Agent；文档由现有附件解析器尽量生成文本摘录，扫描件或加密文件可能只有原件。单件上限为 10 MiB。长回复可附 Markdown，Agent 返回的有效本地文件可作为附件发出。

启用 `feishu.private_only` 并填写同应用中的 `owner_open_id` 时，接收器只处理该用户的私聊。要测试发送能力，在同一私聊中引用自己发出的旧附件，再输入 `/回传附件`，机器人将发送原图片或文件。飞书应用需具备单聊接收、bot 回复以及 `im:resource`。当前 CLI 使用 `im.message.receive_v1` 和 bot 身份。该入口与云文档划词评论分开使用。

从 v1.27.0 起，历史消息显示发送者姓名，点击图片缩略图可在 App 内查看原图。旧记录只有发送者 ID 时，可在桌面使用的本机配置中用 `feishu.sender_display_names` 为已核对身份登记显示名。

## 云文档图片评论（v1.30.0）

在飞书新版文档的图片上评论并提及机器人，接收器先从文档快照定位评论块，再以机器人身份下载该块引用的静态图片，交给支持视觉输入的回复模型。需要应用身份权限 docs:document.media:download 或已有等效权限，并具备该文件的访问权。会话的处理记录显示图片读取结果。

## 评论漏收补查（v1.29.1）

全范围事件模式同时补查已知文档，读取未解决的评论和跟帖，按创建或编辑时间识别真实的机器人提及。最近交互的文档优先检查，其他文档分批轮转。可配置本地 SQLite 目录 reconcile_catalog 以只读方式提供 active Docx。未进入目录、名单或历史的文件依赖飞书通知。设置页显示最近一次补查时间、结果及候选范围。

## 与 SAM 同机并存

接收器是**按工作目录**做单例的：`ReceiverLock` 以进程 cwd 为作用域，`discover_receivers` 也只认 cwd 相同的接收进程（`im_bridge/process_control.py`）。桌面 App 启动控制服务时同样把 cwd 设为工作区（`macos/Sources/HarnessApp/Models.swift:171`）。

因此两个 App 不能指向同一个工作目录，推荐用独立检出：

```bash
# 在仓库根目录执行，把 cyberSAM 分支检出到独立目录
git worktree add ../cybersam cyberSAM分支名
cd ../cybersam
cp cybersam.example.yaml config.yaml
bash macos/build-cybersam.sh
```

这样两份运行目录、`data/`、`logs/` 天然隔离，端口再按上面的取值错开即可并存。若两个 App 都指向同一检出，后启动的会因检测到旧接收进程而退出。

## 飞书账号与订阅

`lark-cli` 的事件消费通常按账号生效。如果 cyberSAM 与 SAM 使用同一个 `lark-cli` 账号，两边可能争夺同一事件订阅。持久并存时优先为 cyberSAM 单独准备 `lark-cli profile`（配置 `feishu.profile`）或独立企业自建应用。该行为尚未在本机实测，见下节限制。

## lark-cli 版本兼容（1.0.96 实测）

cyberSAM 只走飞书，因此飞书接收器必须能起来。2026-11-16 在本机 `lark-cli 1.0.96` 上实测发现三处不兼容，已在本次迭代修正（`im_bridge/feishu_bot.py`）：

| 现象 | 原因 | 处理 |
|---|---|---|
| 启动即报 `lark-cli auth check failed`，接收线程退出 | 代码用 `auth status --format json`，1.0.96 只认 `--json` | 依次尝试 `--json`、`--format json`、裸 `auth status`，并按 `identities[*].available/status` 判定 |
| 认证通过后接收线程仍 1 秒内退出 | `event consume` 只支持 bot 身份，默认 `auto` 解析成 user 直接报错 | 接收固定附加 `--as bot` |
| 接收进程立刻退出，报 `stdin closed` | lark-cli 把 stdin EOF 当作退出信号 | 以 `stdin=PIPE` 保持管道打开 |

另外新增 `feishu.send_as`（默认空，等于沿用 CLI 默认身份；SAM 现状不变）。cyberSAM 示例配置填 `send_as: "bot"`，让回复以机器人身份发出，而不是以个人账号发出。

修复后实测：以示例配置 `python3 -m im_bridge --feishu-only` 启动 16 秒，接收线程保持在线，API 服务监听 8793，未再出现线程退出。

## 当前状态与限制

- 已完成：独立身份构建、浅色默认外观、浅色图标、飞书单通道配置示例、本页文档。
- 已验证：示例配置可被 `load_config` 解析并通过 `validate_config`；`swift build -c release` 通过；图标可打包为 icns；飞书接收器在 `lark-cli 1.0.96` 上可稳定在线（16 秒观察，未收发真实消息）。
- 未验证（2026-11-17 用户决定本轮不测试群聊收发）：真实会话的收发往返、机器人身份回复的实际表现、cyberSAM 与 SAM 同时在线时的飞书事件归属。离线回归与本分支基线一致（378 通过 / 73 失败 / 15 跳过，失败项为缺少 langchain、langgraph 等运行时依赖的既有问题）。
- 未包含：钉钉通道、把 cyberSAM 发布到 Gitee（推送检查目前只放行 `main → main`）。

## 同一个窗口处理多个任务

可以输入「@atlas A 项目登录，核对验收项」和「@deepseek B 项目对账，列出步骤」。再说「继续」时，有多个候选则先选任务。可核验的飞书消息引用可以直接定位原任务。点名仍指定本条执行者。未点名的 AI 专业问答继续走 Codex。

- `/task list` 查看当前入口中本人的任务及编号。`/task new 项目 / 任务` 新建并选中任务。`/task use 任务编号` 固定当前入口的任务。已核验的本人可以在另一个私人入口用完整编号接回自己的任务。
- `/task cancel` 取消任务选择和待答追问。账号、群或评论线程发生变化时，系统重新核对可见范围。旧的混合聊天不会自动绑定到新任务。
- 仅在本人明确说「记到项目，原句」时发布该任务的共享记忆。说「记到项目，整个项目，发布前回读」可在当前受众可见的同项目任务中使用。`/task memory` 查看两种范围的有效记录和版本。
- 更正可用「记到项目，更正：旧原句 → 新原句」，撤回可用「记到项目，撤回：旧原句」。服务用新版本重新生成交接 Markdown。人工改动的投影会暂停覆盖并提示核对。
- 出现待核对回执，先检查执行端是否已经完成。核对后可用 `/task reset 任务编号` 开新会话，已有工单和共享版本保留。已投递到平台的历史属于原受众。
- 装配时可用 `CYBERSAM_TASK_MODE=explicit` 限于手动选择，`CYBERSAM_NATIVE_RESUME=off` 停止使用持久原生线程和随附 HTTP 历史，`CYBERSAM_PROJECT_SHARING=off` 暂停共享写入。修改启动环境后重启对应服务。

本机 ArchAtlas 记忆桥须支持带认证的 `/v2/health`、`/v2/chat/completions` 和 `/v2/memory/` 接口。固定任务的 TRAE Hook 仍在独立试点，候选的普通聊天会拒绝通过它执行私有任务。[架构与边界](../architecture/versions/v1.42.0.md)
