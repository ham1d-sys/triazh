import json
import uuid
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from triazh.api.schema import EventSchema
from triazh.application.hashing import sha256_text
from triazh.application.manifest import (
    CodeInfo,
    ConfigInfo,
    CountsInfo,
    InputInfo,
    Manifest,
    RunStatus,
    get_git_sha,
    get_release_tag,
)
from triazh.application.settings import Settings
from triazh.database.database import create_batch


def utc_now_iso() -> str:
    """Return the current UTC timestamp formatted as ISO 8601 / RFC 3339."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_code_info(repo: Path = Path(".")) -> CodeInfo:
    """Read git commit and release tag, falling back outside a git repo."""
    try:
        return CodeInfo(
            git_sha=get_git_sha(repo),
            release=get_release_tag(repo),
        )
    except Exception:
        return CodeInfo(git_sha="unknown", release=None)


def initialize_batch(
    *,
    db_path: Path | str,
    settings: Settings,
    data: EventSchema,
    scheme: str,
    idempotency_key: str | None,
) -> Manifest:
    """Create initial batch metadata and persist the running batch row."""
    start_time = utc_now_iso()
    batch_id = f"{start_time.replace(':', '-')}_{uuid.uuid4().hex}"
    code_info = _safe_code_info()
    config_info = ConfigInfo(
        model=settings.model,
        prompt_sha256=sha256_text(settings.system_prompt),
        max_concurrency=settings.max_concurrency,
    )
    input_info = InputInfo(
        source=scheme,
        payload_sha256=sha256_text(data.model_dump_json()),
    )
    counts = CountsInfo(received=len(data.tickets))
    manifest = Manifest(
        manifest_version=1,
        batch_id=batch_id,
        status=RunStatus.RUNNING,
        started_at=start_time,
        code=code_info,
        config=config_info,
        input=input_info,
        counts=counts,
    )
    create_batch(
        db_path,
        batch_id=batch_id,
        status=manifest.status.value,
        started_at=start_time,
        prompt_sha256=config_info.prompt_sha256,
        git_sha=code_info.git_sha,
        release=code_info.release,
        config_json=json.dumps(asdict(config_info)),
        counts_json=json.dumps(asdict(counts)),
        idempotency_key=idempotency_key,
    )
    return manifest
