# 平台独立授权与凭据说明

**重要声明：OpenSam（CyberSAM 开源版）仓库不包含任何个人 API Key、App Secret、OAuth Token、机器人凭证、联系人 ID 或本机配置文件。**

每个使用者在部署或运行前，都必须使用**自己的账号**在对应平台单独创建应用、申请权限并完成授权。真实凭据仅保存在你的本机配置文件、环境变量或 macOS 钥匙串（Keychain）中，严禁提交到任何 Git 仓库。

---

## 1. DeepSeek API（接待与路由大脑）

CyberSAM 的日常接待、多轮澄清、图文理解与长上下文记忆由 DeepSeek API 驱动。

- **获取方式**：登录 [DeepSeek 开放平台](https://platform.deepseek.com/) 注册个人/团队账号并创建 API Key。
- **配置方式**（任选其一）：
  1. 在 CyberSAM macOS 客户端「设置 → DeepSeek API」中填写，密钥将加密保存在本机 macOS 钥匙串（Keychain）中；
  2. 或在运行后端前设置环境变量 `DEEPSEEK_API_KEY`。
- **费用与配额**：由使用者自行承担并管理。

---

## 2. 本机与远程执行 Agent

在同一个工作空间内协同工作的执行 Agent 需要单独授权：

| Agent 类型 | 授权方式 | 说明 |
|---|---|---|
| **Codex CLI**（默认本机工程执行） | 在本机安装 Codex CLI 并完成你自己的账号登录 / API 认证 | 工作区读取边界由本机 `docs/workspace_policy.yaml` 控制 |
| **HTTP Agent**（如 OpenCode 或自定义兼容 OpenAI 格式的 Agent 服务） | 在「设置 → Agent」或 `config.yaml` 的 `agent.http` 中填写你自己的服务地址与 `key_env`（环境变量名，不写明文密钥） | 支持多个 Agent 并存，通过 `@alias` 点名或按职责路由 |

---

## 3. IM 渠道接入（可选，按需开启）

以下渠道默认均**未授权、未启用**。如需通过 IM 与本机多 Agent 工作空间协同，请在对应平台自行完成授权：

### 3.1 飞书（Feishu / Lark）

支持两种模式，详细步骤见 [平台配置指南](im-bridge/platform-setup.md#飞书配置)：

- **CLI 模式（推荐）**：安装 `lark-cli` 后在本机执行 `lark-cli config init --new` 完成个人 OAuth 浏览器授权，无需在配置文件写入 `app_secret`。
- **SDK 模式**：在 [飞书开放平台](https://open.feishu.cn/) 创建你自己的自建应用，开启机器人能力与长连接事件（`im.message.receive_v1`），申请所需权限并发布，将你自己的 `app_id` 和 `app_secret` 填入本地 `config.yaml`（已被 `.gitignore` 忽略）。
- **云文档评论监听（可选）**：需在你的飞书应用中额外开通云文档与评论相关权限，并在 `feishu.comments` 中配置你自己的 `bot_open_id`、文档白名单与作者白名单。

### 3.2 钉钉（DingTalk）

支持两种模式，详细步骤见 [平台配置指南](im-bridge/platform-setup.md#钉钉配置)：

- **DWS 模式**：安装 `dws` CLI 后执行 `dws auth login` 完成个人 OAuth 授权。
- **Stream 企业机器人模式（推荐）**：在 [钉钉开发者后台](https://open.dingtalk.com/) 创建你自己的企业内部应用，开启机器人能力并选择 Stream 模式，申请消息与文件权限后发布，将你自己的 `app_key`、`app_secret`、`robot_code` 填入本地 `config.yaml`。

### 3.3 微信个人号（可选）

- 仅支持本机扫码配对本人账号，由使用者在 CyberSAM 客户端「设置 → 外部服务」中主动发起扫码授权，凭据仅保存在本机运行目录，不上传、不共享。

---

## 4. 安全与防泄漏检查

- 本仓库 `.gitignore` 已默认忽略 `config.yaml`、`config.*.yaml`、`*.env`、`data/`、`logs/`、`docs/workspace_policy.yaml`、`docs/project_context.yaml`。
- 请勿对被忽略的配置文件使用 `git add -f`。
- 二次开发后提交前，可运行 `python3 scripts/check_shareable.py --staged` 检查暂存区是否误包含本地凭据或被忽略文件。
