# OpenSam（CyberSAM 开源版）

**OpenSam** 是 **CyberSAM** 的阶段性开源版本，聚焦于**“在一个工作空间内，让多个 Agent 与工具协同工作”**的核心运行方式。

本仓库包含 Python 后端控制服务（`im_bridge/`）与原生 macOS SwiftUI 客户端（`macos/`），提供多 Agent 配置与路由、DeepSeek 接待与任务分发、工程交接队列、多项目会话续接、图片/文件附件上下文，以及可选的飞书、钉钉、微信接入能力。

> **开源范围说明**
> - **已开源**：单工作空间多 Agent 协同架构、DeepSeek 接待循环、`@` 点名与按职责路由、回复署名、持久化任务队列与会话续接、附件解析与图片上下文、IM 渠道接入框架（飞书 / 钉钉 / 微信）、基础静态版 macOS 客户端。
> - **未包含**：语音听写、回复朗读、语音通话、AI 球（WebGL Orb）、表情系统与动态背景动画。客户端状态均以简洁的静态图标与状态徽章展示。

---

## 重要：凭据与独立授权

本仓库**不包含任何 API Key、App Secret、OAuth Token 或个人配置**。运行前，请先阅读 **[平台独立授权与凭据说明](docs/AUTHORIZATION.md)**，使用你自己的账号在 DeepSeek、Codex/HTTP Agent 以及需要开启的 IM 平台（飞书 / 钉钉 / 微信）单独完成应用创建与授权。

---

## 核心协同能力

1. **多 Agent 统一配置与路由**（`im_bridge/desktop_agents.py`、`im_bridge/task_routing.py`）
   - 在同一工作空间内登记多个 Agent（本机 Codex CLI、HTTP/OpenCode Agent、内置 DeepSeek Loop），各自声明名称、`@alias` 与职责描述。
   - 支持输入框 `@` 候选点名指定执行者；未点名时由 DeepSeek 接待层先追问澄清、整理需求，再按职责分发给合适的 Agent，并在回复末尾标注实际参与的 Agent 与会话来源。
2. **持久化工程交接与会话续接**（`im_bridge/engineering_*.py`、`im_bridge/session_registry.py`）
   - 基于 SQLite 维护多项目会话、任务队列、执行状态与投递回执，支持同会话上下文续接与任务取消。
3. **工作区边界控制**（`im_bridge/workspace_access.py`、`docs/workspace_policy.example.yaml`）
   - 通过本机 `docs/workspace_policy.yaml` 显式声明允许 Agent 读取的项目目录与权限边界。
4. **图文与文件上下文**（`im_bridge/attachment_store.py`、`im_bridge/file_parser.py`）
   - 支持本地拖入/粘贴图片以及离线解析常见文档附件进入协同上下文。
5. **可选 IM 渠道接入**（`im_bridge/feishu_bot.py`、`im_bridge/dingtalk_bot.py`、`im_bridge/weixin_bot.py`）
   - 可将飞书、钉钉、微信或飞书云文档评论接入同一工作空间的 Agent 协同流程。

---

## 快速开始

### 1. 准备 Python 环境

需要 Python 3.11+（推荐 3.13）。

```bash
python3 -m venv .venv
.venv/bin/pip install -r im_bridge/requirements.txt -r im_bridge/requirements-files.txt
```

### 2. 创建本机配置文件

复制示例配置并按 [平台独立授权与凭据说明](docs/AUTHORIZATION.md) 填入你自己的设置（真实配置已被 `.gitignore` 忽略，不会被提交）：

```bash
# CyberSAM 多 Agent 桌面 + IM 协同配置
cp cybersam.example.yaml config.yaml

# 可选：声明允许 Agent 读取的本地工作区目录
cp docs/workspace_policy.example.yaml docs/workspace_policy.yaml
```

### 3. 启动后端服务

**方式 A：直接启动 IM Bridge**

```bash
.venv/bin/python -m im_bridge --config config.yaml
```

**方式 B：构建并运行 CyberSAM macOS 原生客户端（macOS 13+，需 Xcode / Swift 5.9+）**

```bash
bash macos/build-cybersam.sh
open macos/dist/CyberSAM.app
```

首次打开客户端后，在「设置 → DeepSeek API」填写你的 DeepSeek API Key（加密保存在本机钥匙串），在「设置 → Agent」配置本机 Codex 或远程 HTTP Agent 即可开始协同。

---

## 目录结构

| 目录 / 文件 | 说明 |
|---|---|
| `im_bridge/` | Python 后端：多 Agent 路由、DeepSeek 接待循环、工程交接队列、会话管理、附件处理、IM 渠道适配与本机回环控制服务 |
| `macos/` | SwiftUI macOS 原生客户端（基础静态 UI）及构建脚本 |
| `tests/` | 后端离线回归测试 |
| `docs/AUTHORIZATION.md` | 各平台独立授权与凭据说明 |
| `docs/im-bridge/` | 快速开始、平台配置指南、会话路由、工作区权限与接口说明 |
| `cybersam.example.yaml` / `config.example.yaml` | 脱敏配置示例（仅含占位值） |
| `scripts/check_shareable.py` | 提交前防泄漏检查脚本 |

---

## 运行测试

```bash
# 后端测试
.venv/bin/python -m pytest -q

# macOS 客户端编译验证
cd macos && swift build
```

---

## 许可证

待确认（推荐 Apache-2.0，见 LICENSE）。
