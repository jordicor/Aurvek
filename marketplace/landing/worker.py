"""Process entry point for one landing or welcome wizard job.

Generation runs against an isolated draft copy of the target workspace so the
previously published version stays available while the sandboxed runner executes.
Only authorized files for the requested target are promoted back under the
entity lock, after verifying no concurrent manual edits occurred.
"""

import argparse
import asyncio
import hashlib
import os
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

from marketplace.landing import jobs
from marketplace.landing.sandbox import (
    WizardSandboxViolation,
    _has_symlink_component,
    _workspace_symlinks,
)

_ALLOWED_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico"})


def _is_safe_relative_parts(parts: tuple[str, ...]) -> bool:
    return bool(parts) and all(
        part not in ("", ".", "..") and not part.startswith(".")
        for part in parts
    )


def _is_authorized_target_path(rel_posix: str, target: str) -> bool:
    """Return True iff rel_posix belongs to the target's allowed web-asset scope."""
    if not rel_posix or "\\" in rel_posix or rel_posix.startswith("/"):
        return False
    parts = Path(rel_posix).parts
    if not _is_safe_relative_parts(parts):
        return False

    if target == "welcome":
        if parts[0] != "welcome":
            return False
        sub_parts = parts[1:]
        if not sub_parts:
            return False
    elif target == "landing":
        if parts[0] in ("welcome", "default"):
            return False
        sub_parts = parts
    else:
        return False

    suffix = Path(sub_parts[-1]).suffix.lower()
    if len(sub_parts) == 1:
        return suffix == ".html"
    if len(sub_parts) >= 3 and sub_parts[0] == "static":
        kind = sub_parts[1]
        if kind == "css":
            return suffix == ".css"
        if kind == "js":
            return suffix == ".js"
        if kind == "img":
            return suffix in _ALLOWED_IMAGE_EXTENSIONS
        return False
    if len(sub_parts) >= 3 and sub_parts[0] == "templates" and sub_parts[1] == "components":
        return suffix == ".html"
    return False


def _is_welcome_reference_asset(rel_posix: str) -> bool:
    """Allow welcome drafts to inspect existing product images without promoting them."""
    if not rel_posix or "\\" in rel_posix or rel_posix.startswith("/"):
        return False
    parts = Path(rel_posix).parts
    if len(parts) < 3 or not _is_safe_relative_parts(parts):
        return False
    return (
        parts[0] == "static"
        and parts[1] == "img"
        and Path(parts[-1]).suffix.lower() in _ALLOWED_IMAGE_EXTENSIONS
    )


def _file_digest(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def _validate_workspace_root(workspace: Path) -> Path:
    raw = workspace if workspace.is_absolute() else workspace.absolute()
    if _has_symlink_component(raw):
        raise WizardSandboxViolation("workspace path contains a symlink")
    try:
        resolved = raw.resolve(strict=True)
    except OSError as exc:
        raise WizardSandboxViolation("workspace does not exist") from exc
    if not resolved.is_dir():
        raise WizardSandboxViolation("workspace is not a directory")
    if _workspace_symlinks(resolved):
        raise WizardSandboxViolation("workspace contains symlinks")
    return resolved


def _snapshot_target_files(root: Path, target: str) -> dict[str, tuple[int, str]]:
    """Capture content fingerprints for every authorized file of target under root."""
    snapshot: dict[str, tuple[int, str]] = {}
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        for filename in filenames:
            candidate = current / filename
            if candidate.is_symlink() or not candidate.is_file():
                continue
            rel_posix = candidate.relative_to(root).as_posix()
            if _is_authorized_target_path(rel_posix, target):
                snapshot[rel_posix] = _file_digest(candidate)
    return snapshot


def _stage_draft_workspace(
    live_dir: Path,
    draft_dir: Path,
    target: str,
) -> dict[str, tuple[int, str]]:
    """Copy target-scoped files from live_dir into draft_dir and return baseline fingerprints."""
    draft_dir.mkdir(parents=True, exist_ok=False)
    baseline: dict[str, tuple[int, str]] = {}
    for dirpath, _dirnames, filenames in os.walk(live_dir, followlinks=False):
        current = Path(dirpath)
        for filename in filenames:
            src = current / filename
            if src.is_symlink() or not src.is_file():
                continue
            rel_posix = src.relative_to(live_dir).as_posix()
            is_target_file = _is_authorized_target_path(rel_posix, target)
            is_reference = target == "welcome" and _is_welcome_reference_asset(rel_posix)
            if not (is_target_file or is_reference):
                continue
            dst = draft_dir / rel_posix
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            if is_target_file:
                baseline[rel_posix] = _file_digest(src)
    return baseline


def _collect_authorized_outputs(
    draft_dir: Path,
    baseline: dict[str, tuple[int, str]],
    target: str,
) -> dict[str, bytes]:
    """Validate draft outputs and return only authorized created/modified files for target."""
    if _workspace_symlinks(draft_dir):
        raise WizardSandboxViolation("draft workspace contains symlinks")

    required_page = "welcome/index.html" if target == "welcome" else "home.html"
    draft_after = _snapshot_target_files(draft_dir, target)
    changed_paths = sorted(
        rel_posix for rel_posix, signature in draft_after.items()
        if baseline.get(rel_posix) != signature
    )
    # The wizard already verifies this run rewrote the required page. Its HTML
    # may remain identical when only CSS, JavaScript, or images change.
    required_file = draft_dir / required_page
    if required_file.is_symlink() or not required_file.is_file():
        raise WizardSandboxViolation(f"Required page {required_page} is invalid")
    if not required_file.read_text(encoding="utf-8").strip():
        raise RuntimeError(f"Required page {required_page} is empty")

    staged: dict[str, bytes] = {}
    for rel_posix in changed_paths:
        src = draft_dir / rel_posix
        if src.is_symlink() or not src.is_file():
            raise WizardSandboxViolation(f"Invalid draft output path: {rel_posix}")
        staged[rel_posix] = src.read_bytes()
    return staged


def _write_bytes_atomic(destination: Path, data: bytes) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_path = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    try:
        temp_path.write_bytes(data)
        os.replace(temp_path, destination)
    finally:
        temp_path.unlink(missing_ok=True)


def _rollback_promoted_files(
    live_dir: Path,
    backups: dict[str, bytes],
    created: list[str],
) -> None:
    for rel_posix, original_bytes in backups.items():
        try:
            _write_bytes_atomic(live_dir / rel_posix, original_bytes)
        except OSError:
            pass
    for rel_posix in created:
        try:
            (live_dir / rel_posix).unlink(missing_ok=True)
        except OSError:
            pass


def _promote_files_atomically(
    live_dir: Path,
    staged_files: dict[str, bytes],
) -> tuple[dict[str, bytes], list[str]]:
    """Apply staged files to live_dir with rollback if any write fails."""
    backups: dict[str, bytes] = {}
    created: list[str] = []
    live_root = live_dir.resolve()
    try:
        for rel_posix, data in staged_files.items():
            destination = live_dir / rel_posix
            resolved_parent = destination.parent.resolve()
            resolved_parent.relative_to(live_root)
            if destination.is_symlink():
                raise WizardSandboxViolation(f"Refusing to overwrite symlink: {rel_posix}")
            if destination.exists():
                backups[rel_posix] = destination.read_bytes()
            else:
                created.append(rel_posix)
            _write_bytes_atomic(destination, data)
    except BaseException:
        _rollback_promoted_files(live_dir, backups, created)
        raise
    return backups, created


async def run_job(task_id: str, prompt_dir: str) -> bool:
    """Run the request stored in the job record and persist its actual outcome."""
    draft_dir: Path | None = None
    try:
        job = jobs.get_job(task_id)
        if job is None:
            raise ValueError("Job record not found")
        if job["status"] != "pending":
            return False
        if jobs.update_job(task_id, status="running", pid=os.getpid()) is None:
            raise RuntimeError("Could not persist running job state")

        # Import inside the failure boundary so import/preparation errors are
        # recorded just like runner errors.
        from marketplace.landing import publication, wizard

        sandbox = jobs.get_wizard_sandbox_status()
        if not sandbox.available:
            raise RuntimeError(sandbox.reason)

        target = job.get("target", "landing")
        job_type = job["type"]
        if target not in ("landing", "welcome") or job_type not in ("generate", "modify"):
            raise ValueError("Invalid wizard job type or target")

        prompt_id = job["prompt_id"]
        pack_id = job.get("pack_id")

        drafts_root = jobs.JOBS_DIR.resolve() / "drafts"
        drafts_root.mkdir(parents=True, exist_ok=True)
        draft_dir = drafts_root / f"{task_id}-{uuid.uuid4().hex[:8]}"

        # Phase 1: capture a consistent baseline and stage an isolated draft
        # without revoking the currently published version.
        async with publication._landing_save_lock(prompt_id, pack_id=pack_id):
            live_dir = _validate_workspace_root(Path(prompt_dir))
            baseline_files = _stage_draft_workspace(live_dir, draft_dir, target)
            baseline_pub_state = await publication._get_target_publication_state(
                prompt_id, pack_id=pack_id, target=target,
            )

        params = job.get("request", {})
        kwargs = {
            "prompt_dir": str(draft_dir),
            "timeout": params.get("timeout", job.get("timeout_seconds", 300)),
            "product_name": params.get("product_name", ""),
            "ai_system_prompt": params.get("ai_system_prompt", ""),
            "product_description": params.get("product_description", ""),
        }
        if job_type == "generate":
            kwargs.update(
                user_description=params.get("description", ""),
                style=params.get("style", "modern"),
                primary_color=params.get("primary_color", "#3B82F6"),
                secondary_color=params.get("secondary_color", "#10B981"),
                language=params.get("language", "es"),
            )
        else:
            kwargs["instructions"] = params.get("instructions", "")
        if target == "welcome":
            kwargs["language"] = params.get("language", "es")
            kwargs["avatar_path"] = params.get("avatar_path", "")
            kwargs["chat_url"] = params.get("chat_url", "/chat")
        else:
            kwargs["landing_url"] = params.get("landing_url", "")

        # Phase 2: execute the sandboxed wizard against the isolated draft while
        # live published files remain readable and unmodified.
        result = await asyncio.to_thread(getattr(wizard, f"{job_type}_{target}"), **kwargs)
        success = bool(result.get("success"))
        promoted_files: list[str] = []
        error_message: str | None = None if success else result.get("error", "Unknown error")

        if success:
            staged_files = _collect_authorized_outputs(draft_dir, baseline_files, target)

            # Phase 3: validate no concurrent manual edits occurred, then promote
            # only authorized target files and update publication state atomically
            # under the entity lock.
            async with publication._landing_save_lock(prompt_id, pack_id=pack_id):
                live_dir = _validate_workspace_root(Path(prompt_dir))
                current_files = _snapshot_target_files(live_dir, target)
                current_pub_state = await publication._get_target_publication_state(
                    prompt_id, pack_id=pack_id, target=target,
                )
                if current_files != baseline_files or current_pub_state != baseline_pub_state:
                    success = False
                    error_message = (
                        "Concurrent manual changes were detected while the wizard was running; "
                        "draft discarded to preserve manual edits."
                    )
                else:
                    backups, created = _promote_files_atomically(live_dir, staged_files)
                    try:
                        if target == "welcome":
                            await publication._set_welcome_page_publication(
                                prompt_id, pack_id=pack_id, published=True,
                            )
                        else:
                            # Landing output never grants trust automatically; revoke only
                            # landing publication so the creator validates via normal save.
                            await publication._revoke_landing_publication(
                                prompt_id, pack_id=pack_id, revoke_welcome=False,
                            )
                    except BaseException:
                        _rollback_promoted_files(live_dir, backups, created)
                        raise
                    promoted_files = sorted(staged_files.keys())

        updated = jobs.update_job(
            task_id,
            status="completed" if success else "failed",
            error=error_message,
            files_created=promoted_files if success else [],
            completed_at=datetime.now(timezone.utc).isoformat(),
        )
        if updated is None:
            raise RuntimeError("Could not persist final job state")
        return success
    except Exception as exc:
        jobs.update_job(
            task_id,
            status="failed",
            error=str(exc),
            completed_at=datetime.now(timezone.utc).isoformat(),
        )
        return False
    finally:
        if draft_dir is not None:
            shutil.rmtree(draft_dir, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run one landing wizard job")
    parser.add_argument("job_path", type=Path)
    parser.add_argument("prompt_dir")
    args = parser.parse_args()
    jobs.JOBS_DIR = args.job_path.resolve().parent
    return 0 if asyncio.run(run_job(args.job_path.stem, args.prompt_dir)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
