"""Direct DeepSeek API transport and CyberSAM's local credential."""
from __future__ import annotations

import json
import os
import time

import httpx

from .deepseek_credentials import DeepSeekCredentials, LoopError

FLASH = "deepseek-flash"
PRO = "deepseek-v4-pro"
ENDPOINT = "https://api.deepseek.com/chat/completions"


class DeepSeekProvider:
    def __init__(self, store, authorize_model=None):
        self.authorize_model = authorize_model
        # A separately packaged local entry can use the same Keychain account
        # while keeping its conversations in an isolated database.
        directory = os.environ.get("CYBERSAM_DEEPSEEK_PROFILE") or store.path.parent
        self.credentials = DeepSeekCredentials(directory)

    def credential(self):
        return self.credentials.read()

    def save_key(self, value):
        self.credentials.save(value)

    def check(self):
        from .desktop_services import StartupError
        try:
            key = self.credential()
            response = httpx.get("https://api.deepseek.com/models", headers={"Authorization": "Bearer " + key},
                                 timeout=5, follow_redirects=False)
            if response.status_code != 200:
                raise LoopError(f"DeepSeek 模型检查失败（HTTP {response.status_code}），请核对凭据和账户权限。")
            ids = {model["id"] for model in response.json()["data"]}
            if not ids.intersection({FLASH, "deepseek-v4-flash"}) or PRO not in ids:
                raise LoopError("当前 DeepSeek 账户未返回所需的 Flash 和 V4 Pro 模型。")
            return "已通过 DeepSeek 账户与模型检查"
        except LoopError as error:
            raise StartupError(str(error)) from None
        except (httpx.HTTPError, KeyError, ValueError, TypeError):
            raise StartupError("无法完成 DeepSeek 模型检查，请核对网络后重试。") from None

    def json_reply(self, model, messages, deadline, **options):
        message = self.complete(model, messages, deadline, response_format={"type": "json_object"}, **options)
        try:
            value = json.loads(message["content"])
            if not isinstance(value, dict):
                raise ValueError
            return value
        except (KeyError, TypeError, ValueError):
            raise LoopError(f"DeepSeek {model} 返回的数据格式无效，本轮未完成。") from None

    def complete(self, model, messages, deadline, **options):
        if self.authorize_model:
            self.authorize_model(model)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LoopError("本轮 DeepSeek 处理超时，请稍后重试。")
        payload = {"model": model, "messages": messages, "max_tokens": 3500,
                   "thinking": {"type": "disabled"}, **options}
        try:
            response = httpx.post(ENDPOINT, json=payload, follow_redirects=False,
                headers={"Authorization": "Bearer " + self.credential()},
                timeout=httpx.Timeout(min(90 if model == PRO else 45, remaining), connect=min(5, remaining)))
        except httpx.HTTPError:
            raise LoopError("无法连接 DeepSeek 或等待回复超时，请检查网络后重试。") from None
        if self.authorize_model:
            self.authorize_model(model)
        if response.status_code != 200:
            reasons = {401: "凭据未通过认证", 402: "账户余额不足", 403: "账户未获得模型访问权限",
                       429: "请求过于频繁，请稍后重试"}
            reason = reasons.get(response.status_code, "模型请求未完成")
            raise LoopError(f"DeepSeek {model} {reason}（HTTP {response.status_code}）。")
        try:
            choice = response.json()["choices"][0]
            if choice["finish_reason"] not in {"stop", "tool_calls"} or not isinstance(choice["message"], dict):
                raise ValueError
            return choice["message"]
        except (KeyError, IndexError, TypeError, ValueError):
            raise LoopError("DeepSeek 回复不完整，本轮修改未保存。") from None
