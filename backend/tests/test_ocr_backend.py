"""OCR backend switching: vllm (OpenAI-compatible vision endpoint, default)
vs cv (original PaddleOCR AIDI server). The tool's signature and
{"text", "source": "ocr"} return shape stay identical across backends; the
cv path and its config are kept intact for switching back."""

import json
from unittest.mock import MagicMock, patch

import pytest

import app.agent.tools.vision_tools as vt
from app.agent.config import settings as agent_settings


@pytest.fixture()
def image(tmp_path):
    p = tmp_path / "receipt.png"
    p.write_bytes(b"\x89PNG fake image bytes")
    return str(p)


def _fake_httpx_response(payload: dict, status: int = 200) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = payload
    resp.text = json.dumps(payload)
    resp.headers = {"content-type": "application/json"}
    return resp


def test_vllm_backend_default_and_payload(image, monkeypatch):
    """Default backend is vllm; request goes to ocr_api_url (falling back to
    llm_api_url) with a vision message; the vLLM-only thinking kwarg is OFF
    by default (hosted APIs reject unknown params)."""
    # the settings singleton reads env at import time, so a shell
    # OCR_SKIP_THINKING export would flip this — fail loudly instead of
    # silently testing the flipped behavior
    assert agent_settings.ocr_skip_thinking is False
    monkeypatch.setattr(agent_settings, "ocr_backend", "vllm")
    monkeypatch.setattr(agent_settings, "ocr_api_url", "")
    monkeypatch.setattr(agent_settings, "ocr_api_key", "")
    monkeypatch.setattr(agent_settings, "ocr_model", "")
    monkeypatch.setattr(agent_settings, "model_name", "TestModel-35B")
    monkeypatch.setattr(agent_settings, "llm_api_url", "http://llm:8003/v1")

    captured = {}

    def fake_post(self, url, json=None, headers=None):
        captured.update(url=url, json=json, headers=headers)
        return _fake_httpx_response(
            {"choices": [{"message": {"content": "  TOTAL 83.00  \n"}}]}
        )

    with patch.object(vt.httpx.Client, "post", fake_post):
        result = json.loads(vt.ocr_image_tool.invoke({"image_path": image}))

    assert result == {"text": "TOTAL 83.00", "source": "ocr"}
    assert captured["url"] == "http://llm:8003/v1/chat/completions"
    body = captured["json"]
    assert body["model"] == "TestModel-35B"  # ocr_model empty → model_name
    assert "chat_template_kwargs" not in body  # default off (hosted-safe)
    content = body["messages"][0]["content"]
    assert content[0]["type"] == "image_url"
    assert content[0]["image_url"]["url"].startswith("data:image/png;base64,")


def test_vllm_backend_hosted_api_drops_vllm_kwarg(image, monkeypatch):
    """OCR_SKIP_THINKING=0 (hosted OpenAI-compatible APIs, e.g. DeepSeek):
    the vLLM-only chat_template_kwargs must not be sent at all."""
    monkeypatch.setattr(agent_settings, "ocr_backend", "vllm")
    monkeypatch.setattr(agent_settings, "ocr_api_url", "https://api.deepseek.com/v1")
    monkeypatch.setattr(agent_settings, "ocr_skip_thinking", False)

    captured = {}

    def fake_post(self, url, json=None, headers=None):
        captured.update(url=url, json=json, headers=headers)
        return _fake_httpx_response({"choices": [{"message": {"content": "x"}}]})

    with patch.object(vt.httpx.Client, "post", fake_post):
        json.loads(vt.ocr_image_tool.invoke({"image_path": image}))

    assert captured["url"] == "https://api.deepseek.com/v1/chat/completions"
    assert "chat_template_kwargs" not in captured["json"]


def test_vllm_backend_ocr_model_override(image, monkeypatch):
    monkeypatch.setattr(agent_settings, "ocr_backend", "vllm")
    monkeypatch.setattr(agent_settings, "ocr_api_url", "http://ocr:9/v1")
    monkeypatch.setattr(agent_settings, "ocr_api_key", "sk-ocr-only")
    monkeypatch.setattr(agent_settings, "llm_api_key", "sk-agent-only")
    monkeypatch.setattr(agent_settings, "ocr_model", "deepseek-flash")
    monkeypatch.setattr(agent_settings, "ocr_skip_thinking", True)

    captured = {}

    def fake_post(self, url, json=None, headers=None):
        captured.update(url=url, json=json, headers=headers)
        return _fake_httpx_response({"choices": [{"message": {"content": "x"}}]})

    with patch.object(vt.httpx.Client, "post", fake_post):
        json.loads(vt.ocr_image_tool.invoke({"image_path": image}))

    # dedicated OCR endpoint + model override; thinking kwarg explicitly on
    # (local thinking vLLM only — hosted APIs must flip it off)
    assert captured["url"] == "http://ocr:9/v1/chat/completions"
    assert captured["json"]["model"] == "deepseek-flash"
    assert captured["json"]["chat_template_kwargs"] == {"enable_thinking": False}
    # OCR key takes precedence over the agent key
    assert captured["headers"]["Authorization"] == "Bearer sk-ocr-only"


def test_vllm_backend_error_shape(image, monkeypatch):
    monkeypatch.setattr(agent_settings, "ocr_backend", "vllm")

    def fake_post(self, url, json=None, headers=None):
        resp = _fake_httpx_response({}, status=500)
        resp.raise_for_status.side_effect = vt.httpx.HTTPStatusError(
            "boom", request=MagicMock(), response=resp
        )
        return resp

    with patch.object(vt.httpx.Client, "post", fake_post):
        result = json.loads(vt.ocr_image_tool.invoke({"image_path": image}))

    assert "error" in result and "OCR失败" in result["error"]


def test_cv_backend_still_works(image, monkeypatch):
    """OCR_BACKEND=cv keeps the original PaddleOCR multipart flow."""
    monkeypatch.setattr(agent_settings, "ocr_backend", "cv")
    monkeypatch.setattr(agent_settings, "cv_server", "http://cv:8200")
    monkeypatch.setattr(agent_settings, "cv_timeout", 5)

    captured = {}

    def fake_post(self, url, files=None):
        captured.update(url=url, files=files)
        return _fake_httpx_response({"text": "CV服务器的结果"})

    with patch.object(vt.httpx.Client, "post", fake_post):
        result = json.loads(vt.ocr_image_tool.invoke({"image_path": image}))

    assert result == {"text": "CV服务器的结果", "source": "ocr"}
    assert captured["url"] == "http://cv:8200/ocr"
    assert "file" in captured["files"]  # multipart upload, not base64


def test_missing_file():
    result = json.loads(vt.ocr_image_tool.invoke({"image_path": "/no/such/file.png"}))
    assert result == {"error": "文件不存在"}


class TestVlmUnderstandImage:
    """vlm_understand_image_tool: OpenAI-style base URL join + auth header
    (hosted vision endpoints need the agent key; regression for the switch
    off the retired local Qwen3-VL box, which needed no auth)."""

    def test_url_join_auth_and_model(self, image, monkeypatch):
        monkeypatch.setattr(agent_settings, "vlm_server", "https://api.deepseek.com/v1")
        monkeypatch.setattr(agent_settings, "vlm_model", "deepseek-flash")
        monkeypatch.setattr(agent_settings, "llm_api_key", "sk-agent")

        captured = {}

        def fake_post(self, url, json=None, headers=None):
            captured.update(url=url, json=json, headers=headers)
            return _fake_httpx_response(
                {"choices": [{"message": {"content": "一张收据"}}]}
            )

        with patch.object(vt.httpx.Client, "post", fake_post):
            result = json.loads(
                vt.vlm_understand_image_tool.invoke({"image_path": image})
            )

        assert result == {"text": "一张收据", "source": "vlm"}
        # base URL already contains /v1 — no double /v1, no missing path
        assert captured["url"] == "https://api.deepseek.com/v1/chat/completions"
        assert captured["json"]["model"] == "deepseek-flash"
        assert captured["headers"]["Authorization"] == "Bearer sk-agent"

    def test_dummy_key_when_unset(self, image, monkeypatch):
        monkeypatch.setattr(agent_settings, "vlm_server", "http://localhost:8002/v1")
        monkeypatch.setattr(agent_settings, "llm_api_key", "")

        captured = {}

        def fake_post(self, url, json=None, headers=None):
            captured.update(url=url, json=json, headers=headers)
            return _fake_httpx_response({"choices": [{"message": {"content": "x"}}]})

        with patch.object(vt.httpx.Client, "post", fake_post):
            vt.vlm_understand_image_tool.invoke({"image_path": image})

        # local no-auth endpoints still get the harmless dummy bearer
        assert captured["headers"]["Authorization"] == "Bearer dummy"
        assert captured["url"] == "http://localhost:8002/v1/chat/completions"
