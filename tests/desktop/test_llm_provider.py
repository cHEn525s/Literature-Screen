import json

import httpx
import pytest

from literature_screen import llm_provider as llm


@pytest.mark.parametrize(("provider", "model", "effort", "expected"), [
    ("deepseek", "deepseek-flash", "off", {"thinking": {"type": "disabled"}}),
    *[("deepseek", "deepseek-flash", effort, {"thinking": {"type": "enabled"}, "reasoning_effort": effort})
      for effort in ("low", "high", "max")],
    ("deepseek", "deepseek-chat", "high", {}),
    ("deepseek", "deepseek-reasoner", "high", {}),
    ("openai", "o4-mini", "low", {"reasoning_effort": "low"}),
    ("openai", "gpt-5-mini", "medium", {"reasoning_effort": "medium"}),
    ("openai", "gpt-4.1", "high", {}),
    ("bailian", "qwen3-max", "on", {"enable_thinking": True}),
    ("bailian", "qwen3-max", "off", {"enable_thinking": False}),
    ("bailian", "qwen3-max", "default", {}),
    ("openrouter", "deepseek/deepseek-flash", "high", {"reasoning": {"effort": "high"}}),
    ("openrouter", "openai/o4-mini", "default", {}),
    ("custom", "deepseek-flash", "default", {}),
    ("custom", "private-model", "medium", {"reasoning_effort": "medium"}),
])
def test_reasoning_on_the_wire(provider, model, effort, expected):
    def capture(request):
        assert request.method == "POST" and request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer fixture-key"
        body = json.loads(request.content)
        assert body.pop("model") == model
        assert body.pop("messages") == [{"role": "user", "content": "Reply OK."}]
        assert body.pop("max_completion_tokens" if provider == "openai" else "max_tokens") == 128
        assert body == expected
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    result = llm.test_connection(provider, "https://fixture.invalid/v1/", "fixture-key", model,
                                 effort, transport=httpx.MockTransport(capture))
    assert result == {"connected": True, "model": model}


def test_live_model_ids_preserve_order_without_static_fallback():
    def reply(request):
        assert request.method == "GET" and request.url.path == "/compatible/v1/models"
        assert "Authorization" not in request.headers
        return httpx.Response(200, json={"data": [{"id": "private/b"}, {}, {"id": "a"}, {"id": "private/b"}]})

    assert llm.list_models("http://localhost/compatible/v1", "", transport=httpx.MockTransport(reply)) == ["private/b", "a"]


@pytest.mark.parametrize("response", [
    httpx.Response(200, json={"models": ["wrong-shape"]}), httpx.Response(200, json={"data": []}),
    httpx.Response(200, text="<html>not JSON</html>"), httpx.Response(401, text="fixture-secret"),
    httpx.Response(302, headers={"Location": "https://redirect.invalid"}),
])
def test_unavailable_models_offer_manual_entry_without_echoing_remote_errors(response):
    def handler(request):
        assert request.url.host == "fixture.invalid"
        return response

    with pytest.raises(llm.ProviderError, match="手动输入模型 ID") as exc:
        llm.list_models("https://fixture.invalid", "fixture-secret", transport=httpx.MockTransport(handler))
    assert "fixture-secret" not in str(exc.value)


def test_unknown_custom_parameter_can_be_retried_by_user_without_extensions():
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        if "reasoning_effort" in calls[-1]:
            return httpx.Response(400, text="unknown parameter, echoed fixture-secret")
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    params = ("custom", "https://fixture.invalid", "fixture-secret", "custom-model")
    with pytest.raises(llm.ProviderError, match="不额外传参") as exc:
        llm.test_connection(*params, "high", transport=httpx.MockTransport(handler))
    assert "fixture-secret" not in str(exc.value) and len(calls) == 1
    assert llm.test_connection(*params, transport=httpx.MockTransport(handler))["connected"]
    assert "reasoning_effort" not in calls[-1] and "thinking" not in calls[-1]
    invalid_model = httpx.MockTransport(lambda request: httpx.Response(400, json={"error": "model not found"}))
    with pytest.raises(llm.ProviderError, match="HTTP 400") as exc:
        llm.test_connection(*params, "high", transport=invalid_model)
    assert "不额外传参" not in str(exc.value)
