import asyncio
import logging
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI
from openai import AsyncOpenAI

from triazh.api.router import router
from triazh.application.settings import Settings
from triazh.database.database import init_db

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Initialize application settings, semaphore, OpenAI client, and SQLite database."""
    load_dotenv()
    settings = Settings.from_environment()
    semaphore = asyncio.Semaphore(settings.max_concurrency)
    client = AsyncOpenAI(
        api_key=settings.openai_api_key,
        timeout=settings.api_timeout_seconds,
        max_retries=0,
    )
    db_path = Path(os.getenv("TRIAZH_DB_PATH", "app.db"))
    init_db(db_path)

    app.state.settings = settings
    app.state.semaphore = semaphore
    app.state.client = client
    app.state.db_path = db_path
    try:
        yield
    finally:
        await client.close()


app = FastAPI(lifespan=lifespan)
app.include_router(router)
