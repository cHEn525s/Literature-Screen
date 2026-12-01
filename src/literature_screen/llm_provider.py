"""OpenAI-compatible model discovery and explicitly requested connection probes."""
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx

PROVIDERS = json.loads(Path(__file__).with_name("providers.json").read_text("utf-8"))


class ProviderError(ValueError):
    """User-facing message. Never include remote response text, credentials or URLs."""

    def __init__(self, message, *, kind="request_failed", http_status=None, exception_type=None):
        super().__init__(message)
        self.kind = kind
        self.http_status = http_status
        self.exception_type = exception_type


def normalize_url(value):
    try:
        parts = urlsplit(value.strip().rstrip("/"))
        if (parts.scheme in ("http", "https") and parts.hostname and parts.username is None
                and parts.password is None and not parts.query and not parts.fragment
                and not any(c.isspace() or c == "\\" for c in value)):
            _ = parts.port  # Validate the optional port as well as the host.
            return parts._replace(netloc=parts.netloc.lower()).geturl()
    except (ValueError, AttributeError):
        pass
    raise ProviderError("请填写完整的 HTTP(S) 接口地址，凭据请填在 API Key 栏。")


def effort_options(provider, model):
    if provider not in PROVIDERS:
        raise ProviderError("请选择有效的 API 服务商。")
    return next(options for pattern, options in PROVIDERS[provider]["rules"]
                if re.search(pattern, model, re.IGNORECASE))


def reasoning_parameters(provider, model, effort="default"):
    """SDK-style kwargs. The HTTP transport merges extra_body at the JSON root."""
    allowed = {key for key, _ in effort_options(provider, model)}
    if effort == "default" or allowed == {"default"}:
        return {}
    if effort not in allowed:
        raise ProviderError("该模型不支持所选推理档位，请重新选择。")
    if provider == "deepseek":
        enabled = effort != "off"
        params = {"extra_body": {"thinking": {"type": "enabled" if enabled else "disabled"}}}
        if enabled:
            params["reasoning_effort"] = effort
        return params
    if provider == "bailian":
        return {"extra_body": {"enable_thinking": effort == "on"}}
    if provider == "openrouter":
        return {"extra_body": {"reasoning": {"effort": effort}}}
    return {"reasoning_effort": effort}


def _request(method, base_url, path, api_key, *, body=None, custom_effort=False, transport=None, timeout=25):
    url = normalize_url(base_url) + path
    headers = {"Accept": "application/json"}
    if api_key:
        if not api_key.isascii() or any(ord(c) < 33 or ord(c) == 127 for c in api_key):
            raise ProviderError("API Key 格式无效，请重新输入。")
        headers["Authorization"] = "Bearer " + api_key
    try:
        with httpx.Client(transport=transport, timeout=timeout, follow_redirects=False) as client:
            response = client.request(method, url, headers=headers, json=body)
    except httpx.TimeoutException as exc:
        raise ProviderError("接口请求超时，可检查网络后重试。", exception_type=type(exc).__name__) from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        raise ProviderError("无法连接接口，请检查地址、网络及代理设置。",
                            exception_type=type(exc).__name__) from None
    if response.status_code == 400 and custom_effort:
        detail = response.text[:8192].lower()
        if ("reasoning_effort" in detail or re.search(
                r"(unknown|unsupported|unrecognized|unexpected)[ _-]+(request[ _-]+)?(parameter|argument|field)",
                detail)):
            raise ProviderError("接口拒绝了所选参数（HTTP 400），可切换为「不额外传参」后重试。", http_status=400)
    if response.status_code in (401, 403):
        raise ProviderError("接口拒绝认证，请检查 API Key 与模型权限。", http_status=response.status_code)
    if not response.is_success:
        raise ProviderError(f"接口返回 HTTP {response.status_code}，请检查服务地址和所选模型。",
                            http_status=response.status_code)
    try:
        result = response.json()
    except ValueError:
        result = None
    if not isinstance(result, dict):
        raise ProviderError("接口未返回有效的 JSON 对象。", kind="json_parse_failed", http_status=response.status_code)
    return result


def list_models(base_url, api_key, *, transport=None):
    try:
        data = _request("GET", base_url, "/models", api_key, transport=transport).get("data")
        if not isinstance(data, list):
            raise ProviderError("模型列表格式无效。")
        models = [row["id"] for row in data if isinstance(row, dict)
                  and isinstance(row.get("id"), str) and row["id"].strip()]
        if not models:
            raise ProviderError("接口未列出可用模型。")
        return list(dict.fromkeys(models))
    except ProviderError as exc:
        raise ProviderError(f"{exc} 仍可手动输入模型 ID。") from None


def completion(provider, base_url, api_key, model, effort, messages, limit, *, structured=False, transport=None):
    if not model.strip():
        raise ProviderError("请先选择或输入模型 ID。")
    options = reasoning_parameters(provider, model, effort)
    body = {"model": model, "messages": messages}
    limit_field = "max_completion_tokens" if provider == "openai" else "max_tokens"
    body[limit_field] = limit
    if structured:
        body["response_format"] = {"type": "json_object"}
    body.update(options.pop("extra_body", {}))
    body.update(options)
    result = _request("POST", base_url, "/chat/completions", api_key, body=body,
                      custom_effort=provider == "custom" and effort != "default",
                      transport=transport, timeout=180 if structured else 25)
    return result


def chat(provider, base_url, api_key, model, effort, messages, limit, *, structured=False, transport=None):
    result = completion(provider, base_url, api_key, model, effort, messages, limit,
                        structured=structured, transport=transport)
    choices = result.get("choices")
    if not (isinstance(choices, list) and choices and isinstance(choices[0], dict)
            and isinstance(choices[0].get("message"), dict)):
        raise ProviderError("接口已响应，但未返回有效的对话结果。")
    return choices[0]["message"]


def test_connection(provider, base_url, api_key, model, effort="default", *, transport=None):
    chat(provider, base_url, api_key, model, effort, [{"role": "user", "content": "Reply OK."}],
         128, transport=transport)
    return {"connected": True, "model": model}
