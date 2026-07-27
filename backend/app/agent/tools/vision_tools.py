"""Vision tools — OCR and VLM image analysis."""

import base64
import json
import os

import httpx
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from app.agent.config import settings as agent_settings


@tool
def ocr_image_tool(image_path: str, config: RunnableConfig | None = None) -> str:
    """Extract text from a receipt/bill image using OCR (PaddleOCR via AIDI CV server).

    Args:
        image_path: Absolute path to the image file on disk.
    """
    if not os.path.isfile(image_path):
        return json.dumps({"error": "文件不存在"})

    try:
        with open(image_path, "rb") as f:
            image_bytes = f.read()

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
    """Analyze an image using VLM (Qwen3-VL) to answer questions about it.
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
        ext = os.path.splitext(image_path)[1].lower()
        mime_map = {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".webp": "image/webp",
        }
        mime = mime_map.get(ext, "image/jpeg")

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

        url = f"{agent_settings.vlm_server}/v1/chat/completions"

        try:
            with httpx.Client(timeout=agent_settings.vlm_timeout) as client:
                resp = client.post(url, json=payload)
            resp.raise_for_status()
        except (httpx.HTTPStatusError, httpx.RequestError, httpx.ConnectError) as e:
            return json.dumps({"error": f"VLM分析失败: {e}"})

        data = resp.json()
        text = data["choices"][0]["message"]["content"]

        return json.dumps({"text": text.strip(), "source": "vlm"}, ensure_ascii=False)

    except Exception as e:
        return json.dumps({"error": f"VLM分析失败: {e}"})
