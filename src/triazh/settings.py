import asyncio
import os
from dataclasses import dataclass, field
from pathlib import Path

from openai import APIConnectionError, InternalServerError, RateLimitError


@dataclass(frozen=True)
class Settings:
    openai_api_key: str
    system_prompt: str
    model: str = "gpt-5.6-luna"
    max_concurrency: int = 5
    abort_count: int = 5
    initial_wait: int = 1
    max_wait: int = 10
    stop_count: int = 6
    api_timeout_seconds: int = 10
    llm_ticket_fields: tuple[str, ...] = ("sender", "subject", "body")
    retry_exceptions: tuple[type[BaseException], ...] = (APIConnectionError, RateLimitError, InternalServerError)
    semaphore: asyncio.Semaphore = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "semaphore", asyncio.Semaphore(self.max_concurrency))

    @classmethod
    def from_environment(cls) -> "Settings":
        return cls(
            openai_api_key=os.environ["OPENAI_API_KEY"],
            model=os.getenv("TRIAZH_MODEL", cls.model),
            system_prompt=(Path(__file__).resolve().parent.parent.parent / "system_prompt.md")
            .read_text(encoding="utf-8")
            .strip(),
        )
