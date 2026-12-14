"""Provider-agnostic LLM factory so LangGraph nodes stay decoupled from vendors."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Optional

from dotenv import load_dotenv
from langchain_core.language_models.chat_models import BaseChatModel

load_dotenv()


@dataclass(frozen=True)
class LLMConfig:
    """Resolved runtime configuration for a chat model."""

    provider: str
    model: str
    api_key: str
    base_url: Optional[str] = None
    supports_vision: bool = True
    temperature: Optional[float] = None
    timeout: int = 45
    max_retries: int = 1


def _parse_bool(value: Optional[str], default: bool) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


def extract_text(response: Any) -> str:
    """Normalize LangChain AIMessage content (string or structured content blocks) to plain text."""
    content = getattr(response, "content", response)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "\n".join(p for p in parts if p)
    return str(content)


def load_llm_config(role: Optional[str] = None, temperature: Optional[float] = None) -> LLMConfig:
    """Load LLM configuration from environment variables with optional per-role overrides."""
    role_prefix = f"LLM_{role.upper()}_" if role else ""
    provider = (
        (os.getenv(f"{role_prefix}PROVIDER") if role_prefix else None)
        or os.getenv("LLM_PROVIDER")
        or ("gemini" if os.getenv("GEMINI_API_KEY") else "openai_compatible")
    ).strip().lower()

    if provider in {"google", "gemini"}:
        provider = "gemini"
        model = (
            (os.getenv(f"{role_prefix}MODEL") if role_prefix else None)
            or os.getenv("LLM_MODEL")
            or os.getenv("GEMINI_MODEL")
            or "gemini-4-hydrogen"
        ).strip()
        api_key = (
            (os.getenv(f"{role_prefix}API_KEY") if role_prefix else None)
            or os.getenv("LLM_API_KEY")
            or os.getenv("GEMINI_API_KEY")
            or ""
        ).strip()
        base_url = None
        default_vision = True
    elif provider in {"anthropic", "claude"}:
        provider = "anthropic"
        model = (
            (os.getenv(f"{role_prefix}MODEL") if role_prefix else None)
            or os.getenv("LLM_MODEL")
            or os.getenv("ANTHROPIC_MODEL")
            or "claude-sonnet-4-20250514"
        ).strip()
        api_key = (
            (os.getenv(f"{role_prefix}API_KEY") if role_prefix else None)
            or os.getenv("LLM_API_KEY")
            or os.getenv("ANTHROPIC_API_KEY")
            or ""
        ).strip()
        base_url = (os.getenv("LLM_BASE_URL") or "").strip() or None
        default_vision = True
    else:
        provider = "openai_compatible"
        model = (
            (os.getenv(f"{role_prefix}MODEL") if role_prefix else None)
            or os.getenv("LLM_MODEL")
            or os.getenv("OPENAI_MODEL")
            or ""
        ).strip()
        api_key = (
            (os.getenv(f"{role_prefix}API_KEY") if role_prefix else None)
            or os.getenv("LLM_API_KEY")
            or os.getenv("OPENAI_API_KEY")
            or "not-needed"
        ).strip()
        base_url = (
            (os.getenv(f"{role_prefix}BASE_URL") if role_prefix else None)
            or os.getenv("LLM_BASE_URL")
            or os.getenv("OPENAI_BASE_URL")
            or ""
        ).strip() or None
        default_vision = False

    vision_raw = (
        (os.getenv(f"{role_prefix}SUPPORTS_VISION") if role_prefix else None)
        or os.getenv("LLM_SUPPORTS_VISION")
    )
    supports_vis = _parse_bool(vision_raw, default_vision)

    timeout_raw = os.getenv("LLM_TIMEOUT", "").strip()
    timeout_val = int(timeout_raw) if timeout_raw.isdigit() else 45
    retries_raw = os.getenv("LLM_MAX_RETRIES", "").strip()
    retries_val = int(retries_raw) if retries_raw.isdigit() else 1

    return LLMConfig(
        provider=provider,
        model=model,
        api_key=api_key,
        base_url=base_url,
        supports_vision=supports_vis,
        temperature=temperature,
        timeout=timeout_val,
        max_retries=retries_val,
    )


def supports_vision(role: Optional[str] = None) -> bool:
    """Return whether the configured model supports image/screenshot inputs."""
    return load_llm_config(role=role).supports_vision


def get_llm(role: Optional[str] = None, temperature: Optional[float] = None) -> BaseChatModel:
    """Instantiate a LangChain BaseChatModel based on environment configuration."""
    cfg = load_llm_config(role=role, temperature=temperature)

    if not cfg.model:
        raise ValueError(f"LLM model name is required for provider '{cfg.provider}'.")

    if cfg.provider == "gemini":
        if not cfg.api_key:
            raise ValueError("GEMINI_API_KEY (or LLM_API_KEY) is required for Gemini.")
        from langchain_google_genai import ChatGoogleGenerativeAI

        kwargs: dict[str, Any] = {
            "model": cfg.model,
            "google_api_key": cfg.api_key,
            "timeout": cfg.timeout,
            "max_retries": cfg.max_retries,
        }
        if cfg.temperature is not None:
            kwargs["temperature"] = cfg.temperature
        return ChatGoogleGenerativeAI(**kwargs)

    if cfg.provider == "anthropic":
        if not cfg.api_key:
            raise ValueError("ANTHROPIC_API_KEY (or LLM_API_KEY) is required for Anthropic.")
        try:
            from langchain_anthropic import ChatAnthropic
        except ImportError as exc:
            raise ImportError(
                "Install 'langchain-anthropic' to use Claude models: pip install langchain-anthropic"
            ) from exc

        kwargs = {
            "model": cfg.model,
            "anthropic_api_key": cfg.api_key,
            "timeout": cfg.timeout,
        }
        if cfg.temperature is not None:
            kwargs["temperature"] = cfg.temperature
        if cfg.base_url:
            kwargs["base_url"] = cfg.base_url
        return ChatAnthropic(**kwargs)

    from langchain_openai import ChatOpenAI

    openai_kwargs: dict[str, Any] = {
        "model": cfg.model,
        "api_key": cfg.api_key,
        "timeout": cfg.timeout,
    }
    if cfg.temperature is not None:
        openai_kwargs["temperature"] = cfg.temperature
    if cfg.base_url:
        openai_kwargs["base_url"] = cfg.base_url
    return ChatOpenAI(**openai_kwargs)
