"""Build a reproducible manifest for evaluation comparisons."""

import hashlib
import os
import platform
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git(*args: str, cwd: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


def _prompt_fingerprint(root: Path) -> str | None:
    prompt_dir = root / "prompts"
    if not prompt_dir.is_dir():
        return None
    digest = hashlib.sha256()
    for path in sorted(prompt_dir.glob("*.prompt")):
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def build_manifest(
    *,
    fixture: Path,
    source: Path,
    app_config,
    sql_case_fingerprint: str,
    jobs: int,
) -> dict:
    root = source.resolve()
    return {
        "run_id": str(uuid4()),
        "report_version": 2,
        "started_at": datetime.now(UTC).isoformat(),
        "app_version": os.getenv("SHOPKEEPER_APP_VERSION", "dev"),
        "git_commit": _git("rev-parse", "HEAD", cwd=root),
        "git_dirty": bool(_git("status", "--porcelain", cwd=root)),
        "python": platform.python_version(),
        "model": app_config.llm.model_name,
        "embedding_model": app_config.embedding.model,
        "rag_mode": app_config.rag.mode,
        "sql_case_fingerprint": sql_case_fingerprint,
        "prompt_fingerprint": _prompt_fingerprint(root),
        "fixture": str(fixture),
        "fixture_sha256": file_sha256(fixture),
        "dataset_snapshot": os.getenv("SHOPKEEPER_DATA_SNAPSHOT", "olist-local"),
        "jobs": jobs,
    }
