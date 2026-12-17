"""MiniSkydive llm/client.py adapted to streamed JSON lines and a separate verification pass for the phone."""
import asyncio
import json
import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

DEEPSEEK_URL = "https://api.deepseek.com/v1"


class ModelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    base_url: str = Field(default=DEEPSEEK_URL, max_length=512)
    model: str = Field(default="deepseek-flash", min_length=1, max_length=128)
    dialect: Literal["deepseek", "openai", "qwen"] = "deepseek"
    token: SecretStr = SecretStr("")

    @field_validator("base_url")
    @classmethod
    def validate_url(cls, value):
        parts = urlsplit(value)
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                or parts.password is not None or parts.query or parts.fragment or "\\" in value
                or parts.port == 0 or any(c.isspace() for c in value)):
            raise ValueError("请填写 HTTP(S) API 根地址")
        return value.rstrip("/")

    @field_validator("token")
    @classmethod
    def validate_token(cls, value):
        raw = value.get_secret_value()
        if raw and (not raw.isascii() or not raw.isprintable() or len(raw) > 4096):
            raise ValueError("invalid model key")
        return value

    @property
    def ready(self):
        return bool(self.token.get_secret_value()) or urlsplit(self.base_url).hostname != "api.deepseek.com"

    def public(self):
        return {**self.model_dump(exclude={"token"}), "has_token": bool(self.token.get_secret_value()),
                "ready": self.ready}

    def save(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as out:
            os.chmod(tmp, 0o600)
            json.dump({**self.model_dump(exclude={"token"}), "token": self.token.get_secret_value()}, out)
        tmp.replace(path)


def load_model(args, path):
    """CLI/environment settings override the saved profile as a unit, never moving a saved key."""
    token = os.getenv("MOBILE_GATEWAY_VISION_TOKEN", "").strip()
    if not any((args.vision_url, args.vision_model, args.vision_token_file, args.dialect, token)):
        if path.is_file():
            return ModelConfig.model_validate_json(path.read_bytes()), False
        return ModelConfig(), False
    if not token and args.vision_token_file:
        token = args.vision_token_file.read_text(encoding="utf-8-sig").strip()
    if not args.vision_url and token and args.dialect != "deepseek":
        raise ValueError("Specify --vision-url or --dialect deepseek when supplying a key")
    url = args.vision_url or DEEPSEEK_URL
    ds = urlsplit(url).hostname == "api.deepseek.com"
    model = args.vision_model or ("deepseek-flash" if ds else "qwen35-9b")
    dialect = args.dialect or ("deepseek" if ds else "qwen" if "qwen" in model.lower() else "openai")
    return ModelConfig(base_url=url, model=model, token=token, dialect=dialect), True


class ModelError(Exception):
    pass


class UnifiedDualModeLLM:
    """One transport per run. Never expose provider errors or private reasoning to Web clients."""
    def __init__(self, cfg, session_id, transport=None):
        self.cfg = cfg
        self.session_id = session_id
        self.client = httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(60, connect=10),
                                        trust_env=False, follow_redirects=False)

    def _headers(self):
        headers = {"Content-Type": "application/json", "X-SkyDive-Session-Id": self.session_id}
        if key := self.cfg.token.get_secret_value():
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def payload(self, messages, reflect):
        payload = {"model": self.cfg.model, "messages": messages, "stream": not reflect,
                   "max_tokens": 4096 if reflect else 768}
        if self.cfg.dialect == "deepseek":
            payload["thinking"] = {"type": "enabled" if reflect else "disabled"}
        elif self.cfg.dialect == "qwen":
            payload["chat_template_kwargs"] = {"enable_thinking": reflect}
        if not reflect:
            payload["temperature"] = 0.1
        return payload

    async def stream_fast_action(self, messages):
        """Decode OpenAI SSE deltas immediately. A non-streaming provider can return JSON."""
        try:
            async with asyncio.timeout(75), self.client.stream(
                "POST", self.cfg.base_url + "/chat/completions", headers=self._headers(),
                json=self.payload(messages, False),
            ) as resp:
                self._check(resp)
                if "application/json" in resp.headers.get("content-type", ""):
                    await resp.aread()
                    yield resp.json()["choices"][0]["message"]["content"]
                    return
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        return
                    event = json.loads(data)
                    if "error" in event:
                        raise ModelError("模型中断了动作流")
                    choices = event.get("choices") or []
                    if choices:
                        delta = choices[0].get("delta") or {}
                        if content := delta.get("content"):
                            yield content
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise ModelError("模型响应超时") from exc
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            raise ModelError("模型连接中断，请检查 API 地址和网络") from exc
        except (KeyError, IndexError, ValueError, TypeError, AttributeError) as exc:
            raise ModelError("无法解析模型动作流") from exc

    @staticmethod
    def _check(response):
        if not response.is_success:
            raise ModelError(f"模型请求失败 · HTTP {response.status_code}，请检查地址、密钥和模型权限")

    async def reflect_low_thinking(self, messages):
        try:
            async with asyncio.timeout(75):
                response = await self.client.post(
                    self.cfg.base_url + "/chat/completions",
                    headers=self._headers(), json=self.payload(messages, True),
                )
            self._check(response)
            content = response.json()["choices"][0]["message"]["content"]
            if not isinstance(content, str):
                raise ValueError
            return content.strip()
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise ModelError("模型响应超时") from exc
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            raise ModelError("无法连接模型服务，请检查 API 地址和网络") from exc
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            raise ModelError("模型响应缺少有效的消息内容") from exc

    async def aclose(self):
        await self.client.aclose()
