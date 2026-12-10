# OpenSam

OpenSam 是 CyberSAM 的开源版本，把 macOS 桌面聊天和飞书、钉钉、微信消息接到同一个本地工作区。你可以让内置的 Sam 帮你整理需求，也可以直接点名本机 Codex 或已配置的 HTTP Agent。Python 后端负责收发消息、分派任务和保存会话，桌面客户端使用 SwiftUI。

[GitHub 仓库](https://github.com/DreamBoy12/OpenSam) · [Gitee 仓库](https://gitee.com/dreamboy0909/OpenSam) · [Apache-2.0 许可证](LICENSE)

## 在一次对话里能做什么

| 场景 | 用法 |
| --- | --- |
| 找合适的 Agent | 直接提问，由内置的 DeepSeek 接待、追问或分派。输入 `@codex 帮我列一份发布前检查清单` 可以指定执行者。回复末尾会标明参与处理的 Agent。 |
| 在一个窗口处理多个任务 | 用 `/task new 示例项目 / 发布准备` 建立任务，`/task list` 查看任务编号，再用 `/task use 编号` 切回。会话保存在本地 SQLite 中，支持续接的执行端可以沿用原来的对话。 |
| 带着材料提问 | 桌面可以选择、粘贴或拖入 JPEG、PNG、WebP 图片。CSV 等普通文件可以通过后端会话附件接口提交，解析出的内容可随问题交给模型。 |
| 从聊天工具接入 | 飞书支持机器人消息和授权文档的评论，钉钉支持企业机器人 Stream 或 DWS，个人微信可在桌面扫码配对本人账号。每个渠道单独配置。 |

飞书云文档知识库和每日工作汇报由独立流程维护。桌面语音、动态形象、Gemini 网页接入以及可选的 Deep Agents 接待模式属于 CyberSAM 完整版。

## 为每个入口选择 Agent

打开桌面的 **设置 → 入口与 Agent**。点一行或交叉格，勾选允许的 Agent 和型号，选择默认回复者，再点「保存此入口」。带星号的是该入口的默认回复者。你可以用 `@别名[型号] 问题` 从允许的型号中临时选一个。关闭一行的全部 Agent 会停止该入口的模型回复，恢复原设置后重新沿用既有路由。

| 交互入口 | 消息与答复的位置 |
| --- | --- |
| 桌面聊天 | 在本机 OpenSam 对话中收发。 |
| 飞书日志 | 阅读已保存的飞书历史后在桌面续问。仅支持 Codex 只读回答，答复保存在本机。 |
| 飞书私聊、飞书群聊 | 先通过对应的聊天权限检查，再按私聊或群聊各自的设置回复。 |
| 钉钉私聊、钉钉群聊 | 企业机器人分别使用私聊和群聊设置。 |
| 钉钉群内本人待回 | 匹配已配置的个人账号、群与待回复事件后，使用本行规则代本人回复。 |

四列分别为 **SAM、Codex、DeepSeek Harness、TRAE 个人版**。SAM 使用本机 DeepSeek API 配置，Codex 使用安装者已登录的 Codex CLI。要接入后两者，在「设置 → Agent」点击对应的添加按钮，填写自己的兼容 HTTP 桥的完整请求地址、网关接受的模型 ID，以及需要时的凭据环境变量名。保存并启用连接后，即可在矩阵中选择。采用独立飞书接收器时，飞书私聊和群聊读取该接收器配置及其数据库中的 Agent，飞书日志使用桌面配置。

## 快速开始

### 1. 准备 Python 环境

以下命令使用 Python 3.13。桌面和接收服务要求 Python 实际加载的 SQLite 至少为 3.51.3，并启用线程安全支持。

```bash
git clone https://github.com/DreamBoy12/OpenSam.git
cd OpenSam
python3.13 -m venv .venv
.venv/bin/python -m pip install -r im_bridge/requirements.txt -r im_bridge/requirements-files.txt
.venv/bin/python -c 'from im_bridge.sqlite_runtime import require_safe_sqlite; require_safe_sqlite()'
```

最后一条命令成功时没有输出。如果提示 SQLite 版本过低，请用链接到新版 SQLite 的 Python 重新创建虚拟环境。可以运行 `.venv/bin/python -c 'import sqlite3; print(sqlite3.sqlite_version)'` 查看当前解释器加载的版本。

### 2. 在本机验证服务

将下面的最小配置保存为仓库根目录的 `config.yaml`。它启用本地会话，关闭飞书和钉钉接收器。首次检查只访问本机，无需模型密钥或 IM 账号。

```yaml
agent:
  type: codex
  loop_enabled: true
  topic_routing: true
session:
  enabled: true
dingtalk:
  enabled: false
feishu:
  enabled: false
api:
  enabled: true
  host: 127.0.0.1
  port: 8793
```

在仓库根目录启动 API，在另一个终端检查状态。

```bash
.venv/bin/python -m im_bridge --config config.yaml --api-only
```

```bash
curl -fsS http://127.0.0.1:8793/api/health
```

出现 `{"status":"ok","services":{"dingtalk":false,"feishu":false}}` 表示本地 API 已就绪。按 `Ctrl+C` 结束检查。

### 3. 在 macOS 开始聊天

客户端需要 macOS 13 或以上，以及含 Swift 5.9 或以上版本的工具链。在仓库根目录构建并打开应用。应用在 Finder 中显示为 **CyberSAM**。

```bash
bash macos/build-cybersam.sh
open macos/dist/CyberSAM.app
```

1. 打开「设置 → 连接设置」，确认项目目录为本仓库，Python 为本仓库的 `.venv/bin/python`，配置文件为刚保存的 `config.yaml`，然后点击「连接本地服务」。
2. 在「设置 → DeepSeek API」填入自己的密钥，点击「保存并检查」。桌面将密钥保存在 macOS 钥匙串，命令行运行后端时也可以用环境变量 `DEEPSEEK_API_KEY`。回到聊天页，发送「帮我把准备发布这件事拆成三个待办」即可体验接待流程。
3. 想使用 `@codex` 时，先在这台机器上安装 Codex CLI 并完成登录。其他执行端可以在「设置 → Agent」中登记 HTTP 服务地址和别名。

单击聊天侧栏的圆形头像，或打开「设置 → 外观」，可以修改助手名称，并从本机选择 PNG、JPEG、HEIC 或 WebP 图片作为头像。修改会立即显示在侧栏和新对话欢迎页，并保存在当前 Mac 上。移除图片后会显示名称缩写，清空名称可恢复默认名称。双击侧栏头像仍可新建对话，聊天中可继续用 `@sam` 点名内置助手。

「外观」还可以选择跟随系统、浅色或深色主题，并调整强调色。

## DeepSeek 接待与主题续聊

从 0.2.0 起，使用 Codex CLI 配置时，桌面和消息接收器默认启用顶层 SAM。SAM 使用 DeepSeek 接待消息，可以直接回答、追问，也可以把工作交给已启用的 Codex 或 HTTP Agent。每个安装使用自己的 DeepSeek 密钥。升级前若明确设置了 `agent.loop_enabled: false`，将它改成 `true` 并重启应用和接收器即可启用。

在桌面或私聊中试试 `@codex 列出这个项目的三条上线风险`，再发「把第二条展开」。OpenSam 会把追问接回原主题和执行者。「单独看看回滚计划」会另开主题。一个窗口可以保留多个主题，指代不清时，SAM 会列出候选供选择。主题和执行端会话绑定保存在本地 SQLite 中，重启后仍可续聊。

在已授权的飞书文档中，同一主题的评论可以跨评论串续接，回复回到发起提问的位置。可用 `/topic list` 查看主题编号。已核验的本人可用 `/topic assign 编号 Agent` 指定持续委托，`/topic reset 编号` 重建执行端会话，或用 `/topic isolate 编号` 隔离旧上下文。命令及配置说明见[会话路由](docs/im-bridge/session-routing.md#opensam-的主题会话)。

## 接入消息平台和项目文件

在「设置 → 聊天权限」中选择「钉钉」或「飞书」，可以分别设置该平台的群聊和单聊规则。两个平台各自保存名单，使用 Codex、HTTP Agent 或内置 DeepSeek 接待时都能切换。

飞书单通道配置可参考 `cybersam.example.yaml`，飞书和钉钉的组合配置可参考 `config.example.yaml`。把需要的段落合并到自己的 `config.yaml`，完成平台授权后，可运行 `.venv/bin/python -m im_bridge --config config.yaml` 启动已启用的接收器。若桌面已通过「服务管理」启动接收器，使用桌面管理同一工作区的进程。[平台授权与凭据](docs/AUTHORIZATION.md) · [飞书与钉钉配置指南](docs/im-bridge/platform-setup.md)

若要让 Codex 查询项目文件，将 `docs/workspace_policy.example.yaml` 复制为 `docs/workspace_policy.yaml`，按需登记项目和可读目录。真实配置、会话数据库和下载的附件保存在本机。使用在线模型或 HTTP Agent 时，处理该请求所需的消息和附件内容会发往所选服务。[工作区读取策略](docs/im-bridge/workspace-access.md)

## 开发与测试

Python 后端的消息入口负责启动接收器，任务路由模块负责选择或续接当前任务。桌面界面和连接设置在 SwiftUI 客户端中。[后端入口](im_bridge/main.py) · [任务路由](im_bridge/task_routing.py) · [桌面客户端](macos/Sources/HarnessApp/)

修改接待、派单或会话续接后，可以先运行这三组离线测试。

```bash
.venv/bin/python -m pip install pytest
.venv/bin/python -m pytest -q tests/test_deepseek_loop.py tests/test_loop_intake.py tests/test_session_continuity.py
```

运行 `.venv/bin/python -m pytest -q` 可检查完整测试集。0.2.0 在 Python 3.13 和 SQLite 3.51.3 上的结果为 509 项通过、5 项跳过、19 项失败。与 0.1.2 逐项对照，失败项均来自使用完整版 Deep Agents 的附件测试。

## 许可证

OpenSam 采用 Apache License 2.0。[许可证全文](LICENSE)
