# 云端部署指南

将 IM Bridge 部署到云服务器，连接云端 AI Agent。

## 适用场景

- 本地没有 Codex，使用云端 Agent（Open Code、vLLM、Ollama 等）
- 需要 7x24 小时在线接收 IM 消息
- 多人共享同一个 IM Bot 服务

## 部署架构

```
云服务器 (如阿里云 ECS)
├── IM Bridge
│   ├── DingTalk Bot (DWS CLI 或 Stream 出站连接)
│   ├── Feishu Bot (lark-cli 或 WebSocket 出站连接)
│   └── API Server (:8791)
│
├── AI Agent (本地或同内网)
│   ├── Open Code (HTTP API)
│   ├── vLLM (OpenAI 兼容)
│   └── Ollama (OpenAI 兼容)
│
└── 反向发送调用方
    ├── Codex/Trae (本地 → curl 云端 API)
    └── 其他工具
```

> 钉钉 DWS/Stream 和飞书 lark-cli/WebSocket 都是出站连接，云服务器无需开放入站端口。
> DWS 模式在云服务器上使用 `dws auth login --device` 进行设备码认证。
> lark-cli 在云服务器上使用 `lark-cli config init --new` 完成 OAuth 初始化。
> 如果需要使用反向发送 API，需开放 8791 端口（或通过 Nginx 反代）。

## 部署步骤

### 1. 服务器准备

```bash
# 确保 Python 3.11+
python3 --version

# 克隆项目
git clone <your-repo-url> coding-harness
cd coding-harness

# 创建虚拟环境
python3 -m venv venv
source venv/bin/activate

# 安装依赖
pip install -r im_bridge/requirements.txt
```

### 2. 配置

```bash
cp config.example.yaml config.yaml
vim config.yaml
```

**云端部署的关键配置变更：**

```yaml
# 切换 Agent 为 HTTP 模式
agent:
  type: "opencode"       # 或 "http"
  http:
    name: "cloud-agent"
    base_url: "http://localhost:8080"   # 同机部署的 Agent
    endpoint: "/v1/chat/completions"
    api_key: "your-agent-api-key"
    model: "gpt-4o"                      # 或实际模型名
    timeout: 300
    request_format: "openai"
    include_file_contents: true

# API Server 对外开放（如果需要反向发送）
api:
  enabled: true
  host: "0.0.0.0"         # 改为 0.0.0.0 允许外部访问
  port: 8791
  api_key: "set-a-strong-key"  # 生产环境务必设置
```

### 3. 使用 systemd 管理（推荐）

创建 `/etc/systemd/system/im-bridge.service`：

```ini
[Unit]
Description=IM Bridge Service
After=network.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/home/ubuntu/coding-harness
Environment=PATH=/home/ubuntu/coding-harness/venv/bin:/usr/bin
ExecStart=/home/ubuntu/coding-harness/venv/bin/python -m im_bridge
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable im-bridge
sudo systemctl start im-bridge
sudo systemctl status im-bridge
```

### 4. 日志查看

```bash
# systemd 日志
sudo journalctl -u im-bridge -f

# 应用日志
tail -f /home/ubuntu/coding-harness/logs/im-bridge.log
```

### 5. Nginx 反代 API（可选）

如果不想直接暴露 8791 端口：

```nginx
server {
    listen 443 ssl;
    server_name im-api.yourdomain.com;

    ssl_certificate     /path/to/cert.pem;
    ssl_certificate_key /path/to/key.pem;

    location / {
        proxy_pass http://127.0.0.1:8791;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
```

## Agent 切换

IM Bridge 支持 3 种 Agent 后端，修改 `config.yaml` 即可切换：

### 本地 Codex（CLI）

```yaml
agent:
  type: "codex"
codex:
  mode: "cli"
  cli:
    command: "codex"
    timeout: 300
```

### 本地 Codex（HTTP API）

```yaml
agent:
  type: "codex"
codex:
  mode: "api"
  api:
    base_url: "http://127.0.0.1:3000"
    api_key: ""
    endpoint: "/v1/chat/completions"
```

### 云端 Open Code / 通用 HTTP Agent

```yaml
agent:
  type: "opencode"
  http:
    base_url: "http://your-agent-server:8080"
    api_key: "key"
    model: "gpt-4o"
    request_format: "openai"
```

### 不同 API 格式的适配

HTTPAgentClient 支持三种请求格式：

**OpenAI 兼容格式**（默认，适用范围最广）：
```yaml
  http:
    request_format: "openai"
    # 请求体: {"model": "...", "messages": [{"role": "user", "content": "..."}]}
    # 响应解析: choices[0].message.content
```

**Simple 格式**（prompt-in / text-out）：
```yaml
  http:
    request_format: "simple"
    # 请求体: {"prompt": "..."}
    # 响应解析: response / output / text 字段
```

**Custom 格式**（自定义字段路径）：
```yaml
  http:
    request_format: "custom"
    response_text_path: "data.result.text"
    # 请求体: {"input": "..."}
    # 响应解析: 按 response_text_path 路径提取
```

## 扩展自定义 Agent

如果有全新的 Agent 类型（非 HTTP API），实现 `AgentClient` 接口：

```python
# im_bridge/my_agent_client.py
from .agent_base import AgentClient, AgentResult

class MyAgentClient(AgentClient):
    def __init__(self, config):
        self.config = config

    @property
    def name(self) -> str:
        return "my-agent"

    def execute(self, prompt: str, file_paths: list[str] | None = None) -> AgentResult:
        # 你的 agent 调用逻辑
        result = my_agent.process(prompt, file_paths)
        return AgentResult(success=True, text=result.text)
```

在工厂中注册：

```python
# im_bridge/agent_factory.py
def create_agent(config: Config) -> AgentClient:
    agent_type = config.agent.type.lower()
    if agent_type == "my-agent":
        from .my_agent_client import MyAgentClient
        return MyAgentClient(config)
    # ...existing branches...
```

在 config.yaml 中切换：
```yaml
agent:
  type: "my-agent"
```

整个 IM 通信层（钉钉 Bot、飞书 Bot、Sender、API Server）无需任何修改。

## 安全建议

1. **API Key**：生产环境务必设置 `api.api_key`
2. **防火墙**：8791 端口仅对可信 IP 开放，或用 Nginx + SSL
3. **文件权限**：`config.yaml` 权限设为 600
4. **日志轮转**：config.yaml 中 `logging.backup_count` 保持 5+ 份
5. **监控**：配合 systemd watchdog 或进程监控工具
