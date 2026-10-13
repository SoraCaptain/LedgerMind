"""LLM endpoint wiring — api_key propagation to both call paths.

Covers:
- endpoint defaults point at DeepSeek (local Qwen vLLM retired)
- get_text_llm (agent main path): key from agent settings, "dummy" fallback
- classify_message (Signal webhook fallback): Bearer header only when key set
"""

import pytest

import app.services.llm_agent as llm_agent


class _FakeResp:
    def raise_for_status(self):
        pass

    def json(self):
        return {"choices": [{"message": {"content": '{"intent": "help", "data": {}}'}}]}


class _FakeClient:
    """Captures post() args for assertion; stands in for httpx.Client."""

    last: dict = {}

    def __init__(self, timeout=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None, headers=None):
        _FakeClient.last = {"url": url, "json": json, "headers": headers}
        return _FakeResp()


class TestGetTextLlm:
    def test_uses_configured_api_key(self, monkeypatch):
        from app.agent import config as agent_config
        from app.agent.local_models import get_text_llm

        monkeypatch.setattr(agent_config.settings, "llm_api_key", "sk-test-123")
        llm = get_text_llm()
        assert getattr(llm, "openai_api_key").get_secret_value() == "sk-test-123"

    def test_falls_back_to_dummy_key_for_local_vllm(self, monkeypatch):
        from app.agent import config as agent_config
        from app.agent.local_models import get_text_llm

        monkeypatch.setattr(agent_config.settings, "llm_api_key", "")
        llm = get_text_llm()
        assert getattr(llm, "openai_api_key").get_secret_value() == "dummy"


class TestDisableThinking:
    def test_flag_on_adds_extra_body(self, monkeypatch):
        from app.agent import config as agent_config
        from app.agent.local_models import get_text_llm

        monkeypatch.setattr(agent_config.settings, "llm_disable_thinking", True)
        llm = get_text_llm()
        assert llm.extra_body == {"chat_template_kwargs": {"enable_thinking": False}}

    def test_flag_off_sends_nothing_extra(self, monkeypatch):
        from app.agent import config as agent_config
        from app.agent.local_models import get_text_llm

        monkeypatch.setattr(agent_config.settings, "llm_disable_thinking", False)
        llm = get_text_llm()
        assert not getattr(llm, "extra_body", None)


class TestEndpointDefaults:
    """Class defaults must point at DeepSeek — the local Qwen vLLM box
    (10.6.88.13) is retired; a silent default flip back would send requests
    to a dead endpoint. Env vars are cleared first because login shells can
    carry stale MODEL_NAME/LLM_MODEL exports that outrank .env."""

    _AGENT_VARS = ("LLM_API_URL", "MODEL_NAME", "VLM_SERVER", "VLM_MODEL",
                   "OCR_SKIP_THINKING")

    def test_agent_settings_defaults(self, monkeypatch):
        from app.agent.config import AgentSettings

        for var in self._AGENT_VARS:
            monkeypatch.delenv(var, raising=False)
        s = AgentSettings(_env_file=None)
        assert s.llm_api_url == "https://api.deepseek.com/v1"
        assert s.model_name == "deepseek-flash"
        assert s.vlm_server == "https://api.deepseek.com/v1"
        assert s.vlm_model == "deepseek-flash"
        assert s.ocr_skip_thinking is False  # vLLM-only kwarg stays opt-in

    def test_core_settings_defaults(self, monkeypatch):
        from app.core.config import Settings

        for var in ("LLM_API_URL", "LLM_MODEL"):
            monkeypatch.delenv(var, raising=False)
        s = Settings(_env_file=None)
        assert s.LLM_API_URL == "https://api.deepseek.com/v1"
        assert s.LLM_MODEL == "deepseek-flash"


class TestClassifyMessageAuth:
    @pytest.fixture(autouse=True)
    def _fake_http(self, monkeypatch):
        monkeypatch.setattr(llm_agent.httpx, "Client", _FakeClient)

    def test_sends_bearer_header_when_key_set(self):
        r = llm_agent.classify_message(
            "hi", "https://api.deepseek.com/v1", model="deepseek-chat", api_key="sk-1"
        )
        assert r["intent"] == "help"
        sent = _FakeClient.last
        assert sent["url"] == "https://api.deepseek.com/v1/chat/completions"
        assert sent["json"]["model"] == "deepseek-chat"
        assert sent["headers"]["Authorization"] == "Bearer sk-1"

    def test_no_auth_header_without_key(self):
        llm_agent.classify_message("hi", "http://localhost:8003/v1")
        assert _FakeClient.last["headers"] is None
