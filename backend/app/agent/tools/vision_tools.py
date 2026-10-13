"""Vision tools — OCR and VLM image analysis."""

import base64
import json
import os

import httpx
import structlog
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from app.agent.config import settings as agent_settings

logger = structlog.get_logger()

# MIME lookup shared by the vLLM OCR and VLM paths
_MIME_MAP = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


def _ocr_via_vllm(image_bytes: bytes, image_path: str) -> str:
    """OCR through a vision-capable vLLM (OpenAI-compatible, image input).

    Endpoint: ocr_api_url (defaults to the agent's llm_api_url — set
    OCR_API_URL separately when the vision endpoint differs from the agent
    chat endpoint).
    Raises on transport/HTTP errors — the caller converts them to the tool's
    {"error": ...} shape."""
    mime = _MIME_MAP.get(os.path.splitext(image_path)[1].lower(), "image/jpeg")
    data_url = f"data:{mime};base64,{base64.b64encode(image_bytes).decode('utf-8')}"
    payload = {
        "model": agent_settings.ocr_model or agent_settings.model_name,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_url}},
                    {
                        "type": "text",
                        "text": "逐字转录图片中的所有文字，保持原有的行顺序，不要解释、不要翻译、不要添加任何额外内容。这是一张收据/账单/截图，只输出图中出现的文字。",
                    },
                ],
            }
        ],
        "max_tokens": 2048,
        "temperature": 0,
    }
    # chat_template_kwargs is a vLLM-only extension (skips Qwen3-style
    # reasoning tokens, 16s → ~1s); hosted OpenAI-compatible APIs (DeepSeek
    # etc.) reject unknown params — OCR_SKIP_THINKING=1 opts in for a local
    # thinking vLLM.
    if agent_settings.ocr_skip_thinking:
        payload["chat_template_kwargs"] = {"enable_thinking": False}

    ocr_url = agent_settings.ocr_api_url or agent_settings.llm_api_url
    url = f"{ocr_url.rstrip('/')}/chat/completions"
    ocr_key = agent_settings.ocr_api_key or agent_settings.llm_api_key or "dummy"
    headers = {"Authorization": f"Bearer {ocr_key}"}
    logger.info(
        "ocr_request",
        endpoint=url,
        model=payload["model"],
    )
    with httpx.Client(timeout=agent_settings.ocr_timeout) as client:
        resp = client.post(url, json=payload, headers=headers)
    resp.raise_for_status()
    data = resp.json()
    text = data["choices"][0]["message"]["content"]
    return text.strip()


@tool
def ocr_image_tool(image_path: str, config: RunnableConfig | None = None) -> str:
    """Extract text from a receipt/bill image using OCR.

    Backend is configurable (OCR_BACKEND): "vllm" uses the agent's own vLLM
    (vision-capable chat model); "cv" uses the original PaddleOCR AIDI CV
    server. Returns {"text": ..., "source": "ocr"} either way.

    Args:
        image_path: Absolute path to the image file on disk.
    """
    if not os.path.isfile(image_path):
        return json.dumps({"error": "文件不存在"})

    try:
        with open(image_path, "rb") as f:
            image_bytes = f.read()

        if (agent_settings.ocr_backend or "").lower() == "vllm":
            text = _ocr_via_vllm(image_bytes, image_path)
            return json.dumps({"text": text, "source": "ocr"}, ensure_ascii=False)

        filename = os.path.basename(image_path)
        files = {"file": (filename, image_bytes, "application/octet-stream")}

        # Primary endpoint
        url = f"{agent_settings.cv_server}/ocr"
        fallback_url = f"{agent_settings.cv_server}/v1/ocr"

        try:
            with httpx.Client(timeout=agent_settings.cv_timeout) as client:
                resp = client.post(url, files=files)
            if resp.status_code == 404:
                # Fallback to /v1/ocr
                with httpx.Client(timeout=agent_settings.cv_timeout) as client:
                    resp = client.post(fallback_url, files=files)
            resp.raise_for_status()
        except (httpx.HTTPStatusError, httpx.RequestError, httpx.ConnectError):
            # Connection failure — try fallback
            try:
                with httpx.Client(timeout=agent_settings.cv_timeout) as client:
                    resp = client.post(fallback_url, files=files)
                resp.raise_for_status()
            except (httpx.HTTPStatusError, httpx.RequestError, httpx.ConnectError) as e:
                return json.dumps({"error": f"OCR失败: {e}"})

        # Parse response — could be JSON or plain text
        content_type = resp.headers.get("content-type", "")
        if "application/json" in content_type or resp.text.strip().startswith("{"):
            try:
                data = resp.json()
                text = data.get("text", data.get("result", data.get("data", resp.text)))
            except (json.JSONDecodeError, ValueError, AttributeError):
                text = resp.text
        else:
            text = resp.text

        return json.dumps({"text": text.strip(), "source": "ocr"}, ensure_ascii=False)

    except Exception as e:
        return json.dumps({"error": f"OCR失败: {e}"})


@tool
def vlm_understand_image_tool(
    image_path: str,
    question: str = "请描述这张图片的内容",
    config: RunnableConfig | None = None,
) -> str:
    """Analyze an image using VLM (vision LLM) to answer questions about it.
    Use this when OCR text is unclear or the user asks about the scene/context.

    Args:
        image_path: Absolute path to the image file.
        question: The question to ask about the image.
    """
    if not os.path.isfile(image_path):
        return json.dumps({"error": "文件不存在"})

    try:
        with open(image_path, "rb") as f:
            image_bytes = f.read()

        image_b64 = base64.b64encode(image_bytes).decode("utf-8")

        # Determine MIME type from extension
        mime = _MIME_MAP.get(os.path.splitext(image_path)[1].lower(), "image/jpeg")

        data_url = f"data:{mime};base64,{image_b64}"

        payload = {
            "model": agent_settings.vlm_model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": data_url}},
                        {"type": "text", "text": question},
                    ],
                }
            ],
            "max_tokens": 1024,
            "temperature": 0.1,
        }

        url = f"{agent_settings.vlm_server.rstrip('/')}/chat/completions"
        # hosted APIs need the agent key; local vLLM gets the harmless dummy
        headers = {"Authorization": f"Bearer {agent_settings.llm_api_key or 'dummy'}"}

        try:
            with httpx.Client(timeout=agent_settings.vlm_timeout) as client:
                resp = client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
        except (httpx.HTTPStatusError, httpx.RequestError, httpx.ConnectError) as e:
            return json.dumps({"error": f"VLM分析失败: {e}"})

        data = resp.json()
        text = data["choices"][0]["message"]["content"]

        return json.dumps({"text": text.strip(), "source": "vlm"}, ensure_ascii=False)

    except Exception as e:
        return json.dumps({"error": f"VLM分析失败: {e}"})
