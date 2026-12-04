# 平台配置指南

钉钉和飞书开发者后台的完整配置步骤。

## 钉钉配置

现有 Webhook 项目切换请先看[企业 Bot 迁移清单](enterprise-bot-migration.md)。

IM Bridge 支持两种钉钉接入模式：

| 模式 | 认证方式 | 优点 | 适用场景 |
|------|---------|------|---------|
| **DWS**（个人账号） | OAuth 浏览器登录 | 无需创建应用、无需开发者后台配置 | 个人使用、快速启动 |
| **Stream**（企业 Bot，推荐） | AppKey/AppSecret | 机器人身份发送、群聊文件支持 | 企业部署、正式应用 |

### 方式一：DWS 模式（个人账号）

#### 1. 安装 DWS CLI

```bash
# 方式 A: npm 全局安装
npm install -g dingtalk-workspace-cli

# 方式 B: 一键安装脚本（macOS/Linux）
curl -fsSL https://raw.githubusercontent.com/DingTalk-Real-AI/dingtalk-workspace-cli/main/scripts/install.sh | sh

# 方式 C: Homebrew
brew tap DingTalk-Real-AI/dingtalk-workspace-cli https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli.git
brew install dingtalk-workspace-cli
```

验证安装：
```bash
dws --version
```

#### 2. 登录认证

```bash
# 浏览器 OAuth 登录（本地环境）
dws auth login

# 设备码模式（SSH、Docker、CI 等无浏览器环境）
dws auth login --device
```

按提示选择组织并授权。如果组织未开启 CLI 访问权限，会提示向管理员申请。

验证登录状态：
```bash
dws auth status
```

#### 3. （可选）配置文件 API 访问

DWS 模式下文本消息收发无需额外配置。如需文件上传/下载功能，用自建应用凭证登录：

```bash
# 先在开发者后台创建应用，获取 AppKey/AppSecret
# 安全设置中添加重定向 URL: http://127.0.0.1,https://login.dingtalk.com
dws auth login --client-id <your-app-key> --client-secret <your-app-secret>
```

然后在 config.yaml 中填写 app_key/app_secret 和 robot_code。

#### 4. 配置 config.yaml

```yaml
dingtalk:
  enabled: true
  mode: "dws"              # DWS 模式
  dws_path: "dws"          # dws 可执行文件路径
  profile: ""              # 可选：多组织时指定 profile (corpId:userId)
  # 以下仅在需要文件 API 时填写
  app_key: ""
  app_secret: ""
  robot_code: ""
```

#### 5. 多组织管理（可选）

```bash
# 列出所有已登录的账号
dws profile list

# 切换默认账号
dws profile switch <corpId:userId>

# 单次命令指定账号
dws --profile <corpId:userId> contact user search --query "张三"
```

---

### 方式二：Stream 模式（企业 Bot）

#### 1. 创建企业内部应用

1. 访问 [钉钉开发者后台](https://open.dingtalk.com/)
2. 登录后进入「应用开发」→「企业内部应用」→「创建应用」
3. 填写应用名称和描述，创建应用

#### 2. 获取凭证

1. 进入应用详情 →「凭证与基础信息」
2. 记录以下信息：
   - **AppKey**（即 Client ID）→ 填入 `config.yaml` 的 `dingtalk.app_key`
   - **AppSecret**（即 Client Secret）→ 填入 `dingtalk.app_secret`

#### 3. 开启机器人能力

1. 应用详情 →「应用能力」→「机器人」→ 点击「开启」
2. 配置机器人信息：
   - 机器人名称
   - 消息接收模式：选择 **Stream 模式**（无需公网服务器）
   - 回调地址：Stream 模式不需要
3. 保存配置

#### 4. 申请权限

进入「权限管理」，申请以下权限：

| 权限名称 | 权限标识 | 用途 |
|---------|---------|------|
| 企业内机器人发送消息 | — | 发送消息和文件 |
| 机器人消息文件上传 | — | 上传文件/图片 |
| 通讯录只读 | — | 查找联系人 user_id（可选） |

#### 5. 发布应用

1. 点击「版本管理与发布」→ 创建新版本
2. 选择可见范围（建议先选自己测试）
3. 发布版本，等待管理员审批

#### 6. 添加机器人到群

1. 在钉钉客户端打开目标群
2. 群设置 → 智能群助手 → 添加机器人 → 选择你的应用机器人
3. 或在单聊中直接搜索机器人名称发起对话

#### 7. 安装 Python SDK

```bash
pip install dingtalk-stream>=0.12.0
```

#### 8. 配置 config.yaml

```yaml
dingtalk:
  enabled: true
  mode: "stream"           # Stream 模式
  app_key: "dingeqqpkv3xxxxxx"
  app_secret: "GT-lsu-taDAxxxxxx"
  robot_code: "dingeqqpkv3xxxxxx"
  stream:
    topic: "/v1.0/im/bot/messages/get"
```

### 获取联系人 user_id

**DWS 模式：**

```bash
# 搜索联系人
dws contact user search --query "张三" -f json

# 查看当前登录用户信息
dws contact user get-self -f json
```

**Stream 模式 / API 方式：**

```bash
# 获取 access_token
curl -X POST https://api.dingtalk.com/v1.0/oauth2/accessToken \
  -H "Content-Type: application/json" \
  -d '{"appKey":"your-app-key","appSecret":"your-app-secret"}'

# 根据手机号查询 user_id
curl -X POST https://oapi.dingtalk.com/topapi/v2/user/getbymobile \
  -H "x-acs-dingtalk-access-token: ACCESS_TOKEN" \
  -d '{"mobile":"13800138000"}'
```

**方法二：通过管理后台**

钉钉管理后台 → 通讯录 → 找到员工 → 查看员工详情中的 userId。

### 配置填写示例

```yaml
dingtalk:
  enabled: true
  app_key: "dingeqqpkv3xxxxxx"
  app_secret: "GT-lsu-taDAxxxxxx"
  robot_code: "dingeqqpkv3xxxxxx"
  stream:
    topic: "/v1.0/im/bot/messages/get"
```

---

## 飞书配置

IM Bridge 支持两种飞书接入模式：

| 模式 | 认证方式 | 优点 | 适用场景 |
|------|---------|------|---------|
| **CLI**（推荐） | lark-cli OAuth | 无需创建应用、无需开发者后台配置 | 个人使用、快速启动 |
| **SDK**（传统） | App ID/App Secret | 机器人身份发送、完整 API | 企业部署、正式应用 |

### 方式一：lark-cli 模式（推荐）

#### 1. 安装 lark-cli

```bash
# 方式 A: TRAE 环境自带 Lark 插件
# lark-cli 已经可用，无需安装

# 方式 B: 独立安装
npx skills add larksuite/cli -g -y
```

验证安装：
```bash
lark-cli --version
```

#### 2. 初始化认证

```bash
# 初始化配置（浏览器 OAuth，只需一次）
lark-cli config init --new

# 验证登录状态
lark-cli auth status
```

#### 3. 配置 config.yaml

```yaml
feishu:
  enabled: true
  mode: "cli"               # lark-cli 模式
  cli_path: "lark-cli"      # lark-cli 可执行文件路径
  profile: ""               # 可选：多组织时指定 profile
  # 以下在 CLI 模式下不需要
  app_id: ""
  app_secret: ""
```

#### 4. 验证可用命令

```bash
# 列出可监听的事件
lark-cli event list | grep im.message

# 测试发送消息
lark-cli im +messages-send --chat-id <chat_id> --text "test"

# 搜索群聊
lark-cli im +chat-search --query "测试群"
```

---

### 方式二：SDK 模式（传统）

#### 1. 创建自建应用

1. 访问 [飞书开放平台](https://open.feishu.cn/)
2. 登录后点击「创建自建应用」
3. 填写应用名称和描述

#### 2. 获取凭证

1. 进入应用详情 →「凭证与基础信息」
2. 记录：
   - **App ID**（格式 `cli_xxx`）→ 填入 `feishu.app_id`
   - **App Secret** → 填入 `feishu.app_secret`

#### 3. 开启机器人能力

1. 应用详情 →「应用能力」→「机器人」→ 点击开启
2. 配置机器人名称和描述

#### 4. 配置权限

进入「权限管理」，搜索并开启以下权限：

| 权限 | 权限标识 | 用途 |
|------|---------|------|
| 获取与发送单聊、群聊消息 | `im:message` | 收发消息 |
| 以应用身份发消息 | `im:message:send_as_bot` | 机器人发消息 |
| 读取用户发给机器人的单聊消息 | `im:message.p2p_msg:readonly` | 接收单聊消息 |
| 接收群聊中@机器人消息 | `im:message.group_at_msg:readonly` | 接收群@消息 |
| 上传图片 | `im:resource` | 上传图片/文件 |
| 获取与上传文件资源 | — | 文件收发 |

#### 5. 配置事件订阅

1. 进入「事件订阅」
2. 订阅方式选择 **长连接**（WebSocket，无需公网服务器）
3. 添加事件：
   - `im.message.receive_v1`（接收消息）

#### 6. 发布应用

1. 点击「版本管理与发布」→ 创建新版本
2. 设置可用范围（建议先选自己）
3. 提交发布，等待管理员审批

#### 7. 安装 Python SDK

```bash
pip install lark-oapi>=1.3.0
```

#### 8. 配置 config.yaml

```yaml
feishu:
  enabled: true
  mode: "sdk"               # SDK 模式
  app_id: "cli_a12345abcde"
  app_secret: "your-app-secret"
  websocket:
    enabled: true
  events:
    - "im.message.receive_v1"
```

### 获取联系人 open_id

**CLI 模式：**

```bash
# 搜索群聊获取 chat_id
lark-cli im +chat-search --query "技术群" -f json

# 列出你所在的群
lark-cli im +chat-list -f json
```

**SDK 模式 / API 方式：**

```bash
# 获取 tenant_access_token
curl -X POST https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal \
  -H "Content-Type: application/json" \
  -d '{"app_id":"cli_xxx","app_secret":"your-secret"}'

# 根据手机号或邮箱查询
curl -X POST https://open.feishu.cn/open-apis/contact/v3/users/batch_get_id \
  -H "Authorization: Bearer TENANT_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"mobiles":["13800138000"]}'
```

**通过消息事件：**

当机器人收到消息时，事件数据中包含发送者的 `open_id`，可以直接记录。

---

## 联系人配置

获取到 user_id（钉钉）或 open_id（飞书）后，填入 config.yaml：

```yaml
contacts:
  # 钉钉个人联系人
  dingtalk:
    - alias: "leader"           # 在命令中使用这个名字
      name: "张三"
      user_id: "manager123"

    - alias: "colleague"
      name: "李四"
      user_id: "manager456"

  # 飞书个人联系人
  feishu:
    - alias: "leader"
      name: "张三"
      open_id: "ou_abc123def456"

  # 飞书群聊
  feishu_groups:
    - alias: "team-group"
      name: "技术团队群"
      chat_id: "oc_xyz789"     # 从群设置中获取

  # 钉钉群聊
  dingtalk_groups:
    - alias: "team-group"
      name: "技术团队群"
      open_conversation_id: "cid_xxx"
```

> **提示**：即使不配置 contacts，也可以直接用原始 ID 发送。例如 `--to ou_abc123def456`。
