# SAM IM Bridge

连接钉钉 / 飞书 IM 与本地或云端 AI Agent 的双向通信桥梁。

v1.2.0 新增 Codex CLI 公开事件的增量采集与桌面处理过程记录，界面区分运行、完成、失败和中断。部署与兼容边界见 [桌面说明](../docs/im-bridge/macos-app.md)。

项目、桌面应用和本机 Codex 智能体统一名称为 **SAM**。仓库目录 `coding-harness`、模块名 `im_bridge` 和平台机器人 ID 保持；使用入口为 `macos/dist/SAM.app`，见 [macOS 操作说明](../docs/im-bridge/macos-app.md)。第三方平台内的机器人资料名称独立管理，本轮没有修改。

可显式启用 [Deep Agents 多模态接待与工程协作](../docs/im-bridge/deep-agents.md)。源码、构建及平台验收状态按[版本入口](../docs/architecture/README.md)核对。

## 核心能力

### 1. IM → Agent（消息接收）
- 钉钉：企业 Bot Stream 模式（默认模板）或个人账号 DWS 模式，均无需公网服务器
- 飞书：lark-cli 模式（推荐）或 lark-oapi SDK 模式，均无需公网服务器
- 支持接收文本、图片、文件消息
- 群聊 @机器人 触发，或单聊直接触发

可为指定群配置独立的个人账号 @ 回复，同时保留企业机器人；见[个人群回复](../docs/im-bridge/personal-group-replies.md)。

### 2. Agent → IM（消息回复）
- 自动将 Agent 输出回复到原会话
- 支持回复文本、图片、文件

### 3. 反向发送（API → IM）
- 在 Codex/Trae 中直接调用 HTTP API 或 CLI，把文件发给指定联系人
- 无需切到 IM 应用手动发送
- 支持个人和群聊，支持文本+文件组合发送

### 4. 可插拔 Agent 架构
- 本地 Codex（CLI/API）
- 云端 HTTP Agent（OpenAI 兼容 API）
- 自定义 Agent（实现 `AgentClient` 接口即可）

## 架构

CodexClient 的 codespace、公共规范、项目需求读取范围和项目原有修改/发布限制见 [IM 工作区读取说明](../docs/im-bridge/workspace-access.md)。读取预检不是操作系统级沙箱；当前 CLI 继续使用原只读文件系统配置。

多项目、多开发会话的来源标识、定向回复与 `/tasks`、`/sessions` 查询设计见[会话路由与任务查询方案](../docs/im-bridge/session-routing.md)。会话登记、IM 命令、任务查询和 Codex 续接已有实现，但仅覆盖已接入的会话，不会自动发现电脑上所有开发会话。当前实现、接口限制与验证状态以[版本化架构说明](../docs/architecture/README.md)为准。

```
┌──────────────────────────────────────────────┐
│                  IM Bridge                    │
│                                               │
│  ┌──────────┐  ┌──────────┐  ┌────────────┐  │
│  │ DingTalk  │  │  Feishu  │  │  API Server│  │
│  │   Bot     │  │   Bot    │  │ (FastAPI)  │  │
│  │(DWS/Stream)│ │(lark-cli)│  │ :8791      │  │
│  └─────┬─────┘  └─────┬────┘  └─────┬──────┘  │
│        │               │              │         │
│        └───────┬───────┘              │         │
│                │                      │        │
│         ┌──────▼───────┐      ┌──────▼──────┐ │
│         │MessageRouter │      │   Sender    │ │
│         │ (IM→Agent)   │      │ (API→IM)    │ │
│         └──────┬───────┘      └─────────────┘ │
│                │                               │
│         ┌──────▼───────┐                       │
│         │ AgentFactory │                       │
│         └───┬──────┬───┘                       │
│             │      │                           │
│      ┌──────▼──┐ ┌─▼──────────┐               │
│      │CodexCLI │ │HTTPAgent   │               │
>      │(本地)    │ │(云端)      │               │
│      └─────────┘ └────────────┘               │
└──────────────────────────────────────────────┘
```

## 项目结构

```
coding-harness/
├── config.yaml                  # 配置文件（敏感，已 gitignore）
├── config.example.yaml           # 配置模板
├── .gitignore
├── im_bridge/                   # Python 包
│   ├── __init__.py
│   ├── __main__.py              # python -m im_bridge 入口
│   ├── main.py                  # 主启动逻辑
│   ├── config_loader.py         # 配置加载与校验
│   ├── agent_base.py            # Agent 抽象接口
│   ├── agent_factory.py         # Agent 工厂
│   ├── codex_client.py          # Codex CLI/API 客户端
│   ├── workspace_access.py      # 工作区读取范围、旧路径兼容及项目规则入口
│   ├── http_agent_client.py     # 通用 HTTP Agent 客户端
│   ├── message_router.py        # 消息路由（IM → Agent → IM）
│   ├── dingtalk_bot.py          # 钉钉 Bot
│   ├── feishu_bot.py            # 飞书 Bot
│   ├── sender.py                # 反向发送引擎
│   ├── send_cli.py              # CLI 发送工具
│   ├── api_server.py            # HTTP API 服务
│   └── requirements.txt         # Python 依赖
└── docs/im-bridge/              # 文档
    ├── quick-start.md           # 快速上手
    ├── platform-setup.md        # 平台配置指南
    ├── api-reference.md         # API 接口文档
    └── cloud-deployment.md      # 云端部署指南
```

## 快速开始

企业 Bot 切换见[迁移与审核清单](../docs/im-bridge/enterprise-bot-migration.md)。下面的 DWS 登录仅用于个人账号模式。

```bash
# 1. 安装 CLI 工具（钉钉 DWS + 飞书 lark-cli）
npm install -g dingtalk-workspace-cli    # 钉钉
dws auth login                            # 钉钉登录
lark-cli config init --new                # 飞书初始化（浏览器 OAuth）

# 2. 安装 Python 依赖
cd coding-harness
pip install -r im_bridge/requirements.txt

# 3. 复制配置
cp config.example.yaml config.yaml
# 默认钉钉为 Stream 模式，需配置企业应用凭证，见迁移清单
# 若使用个人账号接入，请显式设置 dingtalk.mode: dws

# 4. 启动
python -m im_bridge               # 启动双 Bot + API Server
python -m im_bridge --dingtalk-only # 仅钉钉
python -m im_bridge --feishu-only   # 仅飞书
python -m im_bridge --api-only      # 仅 API Server

# 5. 反向发送文件
python -m im_bridge.send_cli --platform feishu --to leader --file ./report.pdf
```

详细步骤见 [快速上手指南](../docs/im-bridge/quick-start.md)。

## 文档索引

| 文档 | 内容 |
|------|------|
| [快速上手](../docs/im-bridge/quick-start.md) | 从零到运行的完整步骤 |
| [平台配置](../docs/im-bridge/platform-setup.md) | 钉钉/飞书开发者后台配置指南 |
| [API 接口](../docs/im-bridge/api-reference.md) | HTTP API 完整接口文档 |
| [云端部署](../docs/im-bridge/cloud-deployment.md) | 云服务器部署、Agent 切换、扩展指南 |
| [会话路由与任务查询](../docs/im-bridge/session-routing.md) | 多项目会话身份、IM 查询文案、定向回复、状态与实施验收 |

## 依赖

- Python 3.10+
- DWS CLI（钉钉 DWS 模式，`npm install -g dingtalk-workspace-cli`）
- dingtalk-stream（Stream 模式，已包含在 requirements.txt）
- lark-cli（飞书 CLI 模式，来自 Lark 插件或 `npx skills add larksuite/cli -g -y`）
- lark-oapi（仅 SDK 模式需要，`pip install lark-oapi`）
- fastapi + uvicorn（API Server）
- httpx（HTTP 客户端）
- PyYAML（配置解析）

## macOS 数字分身 App（v0.3.0）

新增原生 SwiftUI 客户端，提供受管服务启停、即时聊天权限、带发送者身份的历史和沿用上下文的窗口续聊。窗口回复仅保存在 App，不自动发送到 IM。见 [macOS 操作说明](../docs/im-bridge/macos-app.md)。旧版未保存的聊天正文无法补齐。
