import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from triazh.application.manifest import (
    CodeInfo,
    ConfigInfo,
    CountsInfo,
    InputInfo,
    Manifest,
    RunStatus,
    get_git_sha,
    get_release_tag,
    git,
    is_dirty,
    write_manifest,
)


@patch("triazh.application.manifest.subprocess.run")
def test_git_runs_in_repo_and_strips_output(mock_run: MagicMock):
    mock_run.return_value = MagicMock(stdout="  abc123\n")
    result = git("rev-parse", "HEAD", repo=Path("/tmp/repo"))
    assert result == "abc123"
    mock_run.assert_called_once_with(
        ["git", "rev-parse", "HEAD"],
        cwd=Path("/tmp/repo"),
        capture_output=True,
        text=True,
        check=True,
    )


@patch("triazh.application.manifest.subprocess.run")
def test_git_propagates_called_process_error(mock_run: MagicMock):
    mock_run.side_effect = subprocess.CalledProcessError(1, ["git", "status"])
    with pytest.raises(subprocess.CalledProcessError):
        git("status", repo=Path("/tmp/repo"))


@patch("triazh.application.manifest.subprocess.run")
def test_get_git_sha_returns_commit_sha(mock_run: MagicMock):
    mock_run.return_value = MagicMock(stdout="deadbeef\n")
    assert get_git_sha(Path("/tmp/repo")) == "deadbeef"


@patch("triazh.application.manifest.subprocess.run")
def test_get_release_tag_returns_tag_or_none(mock_run: MagicMock):
    mock_run.return_value = MagicMock(stdout="v1.0.0\n")
    assert get_release_tag(Path("/tmp/repo")) == "v1.0.0"

    mock_run.side_effect = subprocess.CalledProcessError(
        128, ["git", "describe"]
    )
    assert get_release_tag(Path("/tmp/repo")) is None


@patch("triazh.application.manifest.subprocess.run")
def test_is_dirty_reflects_porcelain_output(mock_run: MagicMock):
    mock_run.return_value = MagicMock(stdout=" M src/triazh/main.py\n")
    assert is_dirty(Path("/tmp/repo")) is True

    mock_run.return_value = MagicMock(stdout="")
    assert is_dirty(Path("/tmp/repo")) is False


def test_write_manifest_writes_valid_json_atomically(tmp_path: Path):
    manifest = Manifest(
        manifest_version=1,
        batch_id="2026-08-19T07-12-00Z_abc",
        status=RunStatus.SUCCEEDED,
        started_at="2026-08-19T07:12:00Z",
        code=CodeInfo(git_sha="deadbeef", release=None),
        config=ConfigInfo(
            model="gpt-5.6-luna", prompt_sha256="p" * 64, max_concurrency=5
        ),
        input=InputInfo(source="http", payload_sha256="i" * 64),
        counts=CountsInfo(received=10, triaged=9, invalid=1),
        finished_at="2026-08-19T07:12:05Z",
    )
    write_manifest(tmp_path, manifest)

    manifest_path = tmp_path / "manifest.json"
    assert manifest_path.exists()
    assert not (tmp_path / "manifest.json.tmp").exists()

    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert data["batch_id"] == "2026-08-19T07-12-00Z_abc"
    assert data["code"]["git_sha"] == "deadbeef"
    assert data["counts"]["received"] == 10
    assert data["counts"]["triaged"] == 9
