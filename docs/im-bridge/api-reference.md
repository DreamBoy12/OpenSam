# API 接口文档

IM Bridge HTTP API 运行在本地（默认 `127.0.0.1:8791`），供 Codex、Trae 或其他工具调用，实现"在编码环境中直接向 IM 联系人发送文件和消息"。

本文为原 Bridge API。候选 Deep Agents P2 的图片上传、会话图片读取和图文消息使用独立回环 Desktop API 与 `X-Desktop-Token`，见[图文与附件接口](image-attachments.md#桌面接口)；不会通过此处的 `/api/send` 上传接待图片。

## 认证

启用 `api.api_key` 时，发送、会话管理、Bridge 状态/启停/日志和配置读写共用请求头。健康检查与控制页入口公开。

```
X-API-Key: your-api-key
```

仅回环监听支持空 key。非回环地址需要配置有效 key。控制页收到 401 后可输入 key，仅在本页内存中保留。配置开关操作使用服务实际加载的配置文件。

主动发送最多同时处理 4 个请求，繁忙返回 429。上传文件上限 30 MiB，multipart 总开销预留 64 KiB，其他写请求上限 512 KiB。每批最多 32 项，120 秒后剩余项逐项返回未发送，已开始的调用按传输超时收尾。日志每次最多读取最近 256 KiB 中的 500 行。

---

## 接口列表

本文描述现有接口。拟新增的会话登记、任务查询、状态上报和发送来源字段见[会话路由与任务查询方案](session-routing.md#拟新增接口与模块)，目前尚不可调用。

### GET /api/health

健康检查，返回服务状态。

**请求示例：**
```bash
curl http://127.0.0.1:8791/api/health
```

**响应：**
```json
{
  "status": "ok",
  "services": {
    "dingtalk": true,
    "feishu": true
  }
}
```

---

### GET /api/contacts

返回所有已配置的联系人列表。

**请求示例：**
```bash
curl http://127.0.0.1:8791/api/contacts
```

**响应：**
```json
{
  "dingtalk": [
    {"alias": "leader", "name": "张三", "user_id": "manager123", "open_id": "", "email": "", "chat_id": "", "open_conversation_id": ""}
  ],
  "feishu": [
    {"alias": "leader", "name": "张三", "user_id": "", "open_id": "ou_xxx", "email": "", "chat_id": "", "open_conversation_id": ""}
  ],
  "dingtalk_groups": [],
  "feishu_groups": [
    {"alias": "team-group", "name": "技术团队群", "chat_id": "oc_xxx", ...}
  ]
}
```

---

### POST /api/send

通过 multipart 上传文件并发送给联系人。适合"文件在编码工具中刚生成、尚未落盘"的场景。

**请求参数（Form Data）：**

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `platform` | string | 是 | `dingtalk` 或 `feishu` |
| `target` | string | 是 | 联系人 alias、name 或原始 ID |
| `text` | string | 否 | 文本消息内容 |
| `is_group` | boolean | 否 | 是否发到群聊，默认 `false` |
| `file` | file | 否 | 上传的文件（multipart） |

> `text` 和 `file` 至少传一个。

**请求示例：**
```bash
# 发送文件
curl -X POST http://127.0.0.1:8791/api/send \
  -F "platform=feishu" \
  -F "target=leader" \
  -F "file=@./report.pdf"

# 发送文本+文件
curl -X POST http://127.0.0.1:8791/api/send \
  -F "platform=dingtalk" \
  -F "target=leader" \
  -F "text=这是周报" \
  -F "file=@./report.pdf"

# 发送到群聊
curl -X POST http://127.0.0.1:8791/api/send \
  -F "platform=feishu" \
  -F "target=team-group" \
  -F "is_group=true" \
  -F "file=@./report.pdf"
```

**响应（成功）：**
```json
{
  "success": true,
  "message": "File 'report.pdf' sent to Feishu open_id ou_xxx",
  "detail": ""
}
```

**响应（失败）：**
```json
{
  "detail": "Could not resolve target 'unknown' on feishu"
}
```
（HTTP 状态码 502）

---

### POST /api/send/json

通过 JSON 发送本地已存在的文件。适合文件已在磁盘上、有路径的场景。

**请求体（JSON）：**

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `platform` | string | 是 | `dingtalk` 或 `feishu` |
| `target` | string | 是 | 联系人 alias、name 或原始 ID |
| `text` | string | 否 | 文本消息 |
| `file_path` | string | 否 | 本地文件绝对路径 |
| `is_group` | boolean | 否 | 是否群聊，默认 `false` |

> `text` 和 `file_path` 至少传一个。

**请求示例：**
```bash
curl -X POST http://127.0.0.1:8791/api/send/json \
  -H "Content-Type: application/json" \
  -d '{
    "platform": "feishu",
    "target": "leader",
    "text": "这是周报",
    "file_path": "/home/user/report.pdf"
  }'

# 直接用 open_id 发送（无需配置 contacts）
curl -X POST http://127.0.0.1:8791/api/send/json \
  -H "Content-Type: application/json" \
  -d '{
    "platform": "feishu",
    "target": "ou_abc123",
    "file_path": "/tmp/screenshot.png"
  }'

# 发送到群聊
curl -X POST http://127.0.0.1:8791/api/send/json \
  -H "Content-Type: application/json" \
  -d '{
    "platform": "dingtalk",
    "target": "team-group",
    "is_group": true,
    "text": "周报已更新"
  }'
```

**响应：** 同 `/api/send`。

---

### POST /api/send/batch

批量发送，一次调用发送给多个联系人。

**请求体（JSON）：**

| 字段 | 类型 | 说明 |
|------|------|------|
| `items` | array | 发送项列表，每项同 `/api/send/json` 的参数 |

**请求示例：**
```bash
curl -X POST http://127.0.0.1:8791/api/send/batch \
  -H "Content-Type: application/json" \
  -d '{
    "items": [
      {
        "platform": "feishu",
        "target": "leader",
        "text": "周报已发",
        "file_path": "/tmp/report.pdf"
      },
      {
        "platform": "dingtalk",
        "target": "team-group",
        "is_group": true,
        "text": "周报已更新，请查收"
      },
      {
        "platform": "feishu",
        "target": "ou_other_id",
        "file_path": "/tmp/screenshot.png"
      }
    ]
  }'
```

**响应：**
```json
{
  "results": [
    {
      "target": "leader",
      "platform": "feishu",
      "success": true,
      "message": "File 'report.pdf' sent to Feishu open_id ou_xxx",
      "detail": ""
    },
    {
      "target": "team-group",
      "platform": "dingtalk",
      "success": true,
      "message": "Text sent to DingTalk group cid_xxx",
      "detail": ""
    },
    {
      "target": "ou_other_id",
      "platform": "feishu",
      "success": false,
      "message": "File not found: /tmp/screenshot.png",
      "detail": ""
    }
  ]
}
```

---

## CLI 工具

除了 HTTP API，也提供命令行工具 `send_cli.py`，适合在终端或脚本中直接调用。

### 命令格式

```
python -m im_bridge.send_cli [OPTIONS]
```

### 参数

| 参数 | 说明 |
|------|------|
| `--config` | 指定 config.yaml 路径（默认自动查找） |
| `--platform` | `dingtalk` 或 `feishu`（必填） |
| `--to` | 联系人 alias、name 或 ID（必填） |
| `--group` | 发送到群聊（不传则发个人） |
| `--text` | 文本消息 |
| `--file` | 文件路径 |
| `--list-contacts` | 列出所有联系人并退出 |

### 使用示例

```bash
# 发文件给飞书联系人
python -m im_bridge.send_cli --platform feishu --to leader --file ./report.pdf

# 发文本到钉钉群
python -m im_bridge.send_cli --platform dingtalk --to team-group --group --text "周报已更新"

# 同时发文本和文件
python -m im_bridge.send_cli --platform feishu --to leader --text "这是周报" --file ./report.pdf

# 直接用 open_id 发送
python -m im_bridge.send_cli --platform feishu --to ou_abc123 --file ./screenshot.png

# 查看联系人
python -m im_bridge.send_cli --list-contacts
```

---

## 在 Codex/Trae 中的调用方式

### 方式一：HTTP 调用（推荐）

Codex 在处理用户请求时，通过 httpx/curl 调用 API：

```python
import httpx

# 发送文件
with open("report.pdf", "rb") as f:
    resp = httpx.post(
        "http://127.0.0.1:8791/api/send",
        data={"platform": "feishu", "target": "leader", "text": "周报"},
        files={"file": ("report.pdf", f)},
        timeout=60,
    )
print(resp.json())
```

### 方式二：Shell 调用

Codex 直接执行 CLI 命令：

```bash
python -m im_bridge.send_cli --platform feishu --to leader --file ./report.pdf
```

### 方式三：Python 模块调用

```python
from im_bridge.config_loader import load_config
from im_bridge.sender import IMSender

config = load_config()
sender = IMSender(config)
result = sender.send(
    platform="feishu",
    target="leader",
    text="这是周报",
    file_path="/path/to/report.pdf",
)
print(result.success, result.message)
```

---

## 错误码

| HTTP 状态码 | 含义 |
|-------------|------|
| 200 | 成功 |
| 400 | 参数缺失（未提供 text 或 file） |
| 401 | API Key 错误 |
| 502 | 发送失败（平台 API 报错、文件不存在、联系人找不到等） |

错误响应体：
```json
{"detail": "错误描述"}
```

## v0.3.0 原生桌面 API（独立端口）

App 启动 `im_bridge.desktop_server`，默认 `127.0.0.1:18791`，所有下列接口均需 `X-Desktop-Token` 随机本地令牌。它不同于旧 API 的 `X-API-Key`，不写入真实配置。路径不带 `/api` 前缀。

| 请求 | 输入 | 返回 |
|---|---|---|
| GET /health | 无 | version、session_enabled、dingtalk_stream |
| GET /bridge | 无 | running、pid；仅表示受管进程存活 |
| POST /bridge/start 或 /bridge/stop | 无 | running、pid；只管理本控制端创建的进程 |
| GET /permissions/{platform} | dingtalk / feishu | 当前有效权限，无覆盖时来自原配置 |
| PUT /permissions/{platform} | 完整策略 JSON | saved: true，事务提交后新消息生效 |
| GET /conversations | 无 | 按更新时间倒序的会话数组 |
| POST /conversations | 无 | 新建独立窗口对话，要求开启 Session |
| GET /conversations/{id}/messages | before=0（最新页），limit=100（上限200） | 本页按 ID 正序，带 files 数组和发送者身份 |
| POST /conversations/{id}/messages | text，1–50000 字符，不能全空白 | saved: true；同步执行，输出从历史读取 |

权限示例（虚构 ID）：

```json
{
  "group_mode": "allowlist",
  "direct_mode": "allowlist",
  "groups": [{"id": "group-example", "name": "示例群"}],
  "users": [{"id": "user-example", "corp_id": "corp-example", "name": "示例用户"}]
}
```

模式为 deny / allowlist / all；Stream 私聊禁止 all，名单必须同时提供 id、corp_id。名单最多1000项，空名单不接收此类消息。保存整个指定平台策略，不是局部补丁；不覆盖另一平台，也不改 YAML。

会话字段：id、platform、bot_instance、chat_id、title、is_direct（0/1）、session_id、updated_at。消息字段：id、conversation_id、message_key、role、sender_id、sender_name、corp_id、text、files、status、created_at。时间使用 Unix 秒。received 表示已接收，generated 表示已生成，failed 表示执行失败；均不证明 IM 送达。

错误：401 未认证；404 资源不存在；409 其他 Bridge 冲突或无可续接上下文；422 输入无效；500 启动或执行异常。客户端不自动重试聊天 POST，响应丢失后先读历史；没有跨请求幂等键或任务恢复 API。

新接口不改变旧接口鉴权与已知限制。数据与回退说明见 [macOS App](macos-app.md)。


### v0.3.1 桌面启动握手

App 传递 --ready-file，控制端在首选端口冲突时自动分配空闲回环端口并保持 socket，使用 0600 文件原子发布 port/pid。App 核对当前子进程 PID 后才发送认证请求。文件不含令牌，App 在启动成功/失败后清理私有临时目录。CLI 未指定该参数时继续固定端口。HTTP 业务路径、数据库与权限规则不变，health.version 更新为 0.3.1。

### v0.4.0 服务进程状态

`GET /bridge` 与 `POST /bridge/start|stop` 兼容保留 `running` / `pid`，新增：

- `state`：`managed` / `external` / `stopped`。`running` 只表示受管子进程。
- `external`：同工作区同用户接收器列表，每项包含 `pid`、`started`、`mode`、`fingerprint`，不返回完整命令或凭证。

新增 `POST /bridge/stop-external`，同样要求 `X-Desktop-Token`：

```json
{"processes": [{"pid": 12345, "fingerprint": "由最近状态接口返回的64位指纹"}]}
```

空数组/无效 PID/无效指纹长度返回 422；身份已变化返回 409。仅对核对通过的进程发送 SIGTERM；返回当前状态不代表进程已经退出，调用者应轮询。已退出或不在当前项目列表中的 PID 不发送信号。外部停止与开启是两个显式操作，非自动接管；`/bridge/stop` 和退出清理仍只停止自己创建的子进程。

## 桌面目录查询（v0.5.0）

两个 GET 路由均需 X-Desktop-Token：
- `/directory/{platform}/organizations`：返回 `id`（profile）、`corp_id`、`name`、`current` 的数组；企业名在客户端筛选。
- `/directory/{platform}/search?kind=user|group&q=名称&organization=profile`：返回 `items` 和 `notice`，候选包含 `id/name/corp_id/corp_name/detail`。query 最长 100 字符；每次最多返回 50 个候选，部分结果提示缩小范围。仅在唯一当前企业时允许省略 organization。

平台限 dingtalk/feishu。钉钉使用已登录 DWS；飞书仅查询已有名单。CLI 查询超时 15 秒，错误返回 422 且不回传原始 CLI 输出。查询不保存权限。名单可额外保存字符串 `corp_name`，仅用于展示，匹配仍以 ID 为准。

## 通道健康与重试（v0.7.0）

`GET /bridge` 新增 `channels`：每项包含 `platform/state/detail/changed_at`。状态为 online、connecting、failed、disabled、stopped、unverified、unknown。online 仅代表有握手证据的接收连接，不代表权限放行、模型成功或回复送达。数据来源必须匹配活跃接收 PID/启动时间且心跳不超过 20 秒。

`POST /bridge/restart` 需原桌面令牌；仅允许重启 App 拥有且尚在运行的接收子进程，否则 409。外部进程不能通过此入口接管。请求串行化执行 stop/start，启动失败按原规则报错。该操作影响所有启用通道，调用者应明确提示在途消息中断。

## cyberSAM v1.27.2 飞书本机续聊

当 `GET /capabilities` 包含 `feishu_local_followups` 时，向 `POST /conversations/{id}/messages` 传入 `local_followup: true`、非空 `text` 和 `client_message_id`。服务验证已有飞书会话，保存本机问句和执行记录后返回 HTTP 202 与 `{"saved": true}`。状态和答复通过 `GET /conversations/{id}/messages` 或历史增量接口读取。相同编号和内容重投返回原回执。编号冲突或同会话已有本机续问在处理时返回 HTTP 409。其他调用沿用原契约。
