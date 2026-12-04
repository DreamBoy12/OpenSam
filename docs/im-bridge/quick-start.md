# 快速上手

从零到运行的完整步骤。预计耗时 15 分钟（DWS 模式）或 30 分钟（Stream 模式，不含平台审批等待）。

新配置模板默认使用企业 Bot Stream；正式机器人接入见[企业 Bot 迁移清单](enterprise-bot-migration.md)。下方 DWS 快速上手适用于显式配置 `mode: dws` 的个人账号接入。

## 前置条件

- Python 3.10+
- npm（用于安装 DWS CLI）
- lark-cli（飞书，来自 Lark 插件或独立安装）
- 本地已安装 Codex 或可访问的 HTTP Agent

## 第一步：安装 CLI 工具

### 钉钉 DWS

```bash
npm install -g dingtalk-workspace-cli
dws auth login          # 浏览器 OAuth 登录
dws auth status         # 验证登录成功
```

> 如果是 SSH 等无浏览器环境，使用 `dws auth login --device`。

### 飞书 lark-cli

```bash
# 方式 A: 已安装 Lark 插件（TRAE 环境自带）
lark-cli config init --new    # 初始化，浏览器 OAuth
lark-cli auth status          # 验证登录

# 方式 B: 独立安装
npx skills add larksuite/cli -g -y
lark-cli config init --new
```

> 详细配置见 [平台配置指南](platform-setup.md)。

## 第二步：安装 Python 依赖

```bash
cd coding-harness
pip install -r im_bridge/requirements.txt
```

## 第三步：配置

```bash
cp config.example.yaml config.yaml
vim config.yaml
```

### 最小配置（钉钉 DWS 模式）

```yaml
dingtalk:
  enabled: true
  mode: "dws"                   # DWS 模式，无需 app_key/app_secret
  dws_path: "dws"

agent:
  type: "codex"                  # 使用本地 Codex

codex:
  mode: "cli"
  cli:
    command: "codex"
    timeout: 300
```

### 最小配置（飞书 lark-cli 模式）

```yaml
feishu:
  enabled: true
  mode: "cli"                   # lark-cli 模式，无需 app_id/app_secret
  cli_path: "lark-cli"

agent:
  type: "codex"
```

### 添加联系人（用于反向发送）

```yaml
contacts:
  feishu:
    - alias: "leader"
      name: "张三"
      open_id: "ou_xxxxxxxx"
  dingtalk:
    - alias: "leader"
      name: "张三"
      user_id: "manager123"
```

> 获取 open_id / user_id 的方法见 [平台配置指南](platform-setup.md)。

## 第四步：启动

```bash
# 启动所有服务（双 Bot + API Server）
python -m im_bridge

# 或仅启动需要的部分
python -m im_bridge --dingtalk-only
python -m im_bridge --feishu-only
python -m im_bridge --api-only
```

启动后日志输出：
```
2026-09-23 10:00:00 [INFO] main: === IM Bridge starting ===
2026-09-23 10:00:00 [INFO] main: Using agent: codex
2026-09-23 10:00:00 [INFO] main: DingTalk bot thread started
2026-09-23 10:00:00 [INFO] main: Feishu bot thread started
2026-09-23 10:00:00 [INFO] main: API server thread started on 127.0.0.1:8791
2026-09-23 10:00:00 [INFO] main: IM Bridge running. Press Ctrl+C to stop.
```

## 第五步：测试

### 测试消息接收

1. 在钉钉/飞书移动端找到你的机器人
2. 发送一条文本消息，如 "你好"
3. 机器人应通过 Codex 处理后回复

### 测试图片/文件接收

1. 发送一张图片或一个文件给机器人
2. 文件会下载到 `data/files/` 目录
3. Codex 会收到文件路径并处理

### 测试反向发送

```bash
# 发送文件给飞书联系人
python -m im_bridge.send_cli --platform feishu --to leader --file ./report.pdf

# 发送文本到钉钉群
python -m im_bridge.send_cli --platform dingtalk --to team-group --group --text "周报已更新"

# 查看已配置的联系人
python -m im_bridge.send_cli --list-contacts
```

### 测试 HTTP API

```bash
# 健康检查
curl http://127.0.0.1:8791/api/health

# 查看联系人
curl http://127.0.0.1:8791/api/contacts

# 发送文件
curl -X POST http://127.0.0.1:8791/api/send/json \
  -H "Content-Type: application/json" \
  -d '{"platform":"feishu","target":"leader","text":"测试","file_path":"/path/to/file"}'
```

## 常见问题

### Q: 启动后 Bot 没有收到消息？

检查：
1. config.yaml 中 `enabled: true`
2. app_key/app_secret 是否正确
3. 钉钉：消息接收模式是否选了 Stream
4. 飞书：事件订阅是否选了长连接
5. 飞书：是否订阅了 `im.message.receive_v1` 事件
6. 飞书：应用是否已发布版本

### Q: Codex 命令找不到？

确认 Codex 已安装且在 PATH 中：
```bash
which codex
codex --help
```

如果 Codex 是 HTTP API 方式，改配置：
```yaml
agent:
  type: "codex"
codex:
  mode: "api"
  api:
    base_url: "http://127.0.0.1:3000"
    api_key: ""
```

### Q: 飞书发图片失败？

飞书上传图片需要 `im:resource` 权限，在开发者后台 → 权限管理中添加。

### Q: 钉钉群聊收不到文件消息？

钉钉群聊 @机器人 时，平台限制仅支持接收文本和图片，不支持文件和视频。单聊支持全部类型。
