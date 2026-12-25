import os
from dataclasses import dataclass, field
from importlib.resources import files

from openai import APIConnectionError, InternalServerError, RateLimitError


def _env_int(name: str, default: int) -> int:
    """Return an integer environment variable or its fallback default."""
    raw = os.getenv(name)
    return int(raw) if raw is not None else default


@dataclass(frozen=True)
class Settings:
    openai_api_key: str = field(repr=False)
    system_prompt: str
    model: str = "gpt-5.6-luna"
    max_batch_size: int = 100
    max_concurrency: int = 5
    abort_count: int = 5
    initial_wait: int = 1
    max_wait: int = 10
    stop_count: int = 6
    api_timeout_seconds: int = 10
    llm_ticket_fields: tuple[str, ...] = ("sender", "subject", "body")
    retry_exceptions: tuple[type[BaseException], ...] = (
        APIConnectionError,
        RateLimitError,
        InternalServerError,
    )

    def __post_init__(self) -> None:
        if not self.system_prompt.strip():
            raise ValueError("system_prompt must not be empty.")

    @classmethod
    def from_environment(cls) -> "Settings":
        prompt = (
            files("triazh")
            .joinpath("system_prompt.md")
            .read_text(encoding="utf-8")
            .strip()
        )
        return cls(
            openai_api_key=os.environ["OPENAI_API_KEY"],
            model=os.getenv("TRIAZH_MODEL", cls.model),
            max_batch_size=_env_int(
                "TRIAZH_MAX_BATCH_SIZE", cls.max_batch_size
            ),
            max_concurrency=_env_int(
                "TRIAZH_MAX_CONCURRENCY", cls.max_concurrency
            ),
            api_timeout_seconds=_env_int(
                "TRIAZH_API_TIMEOUT_SECONDS", cls.api_timeout_seconds
            ),
            system_prompt=prompt,
        )
