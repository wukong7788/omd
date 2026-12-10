"""Local atomic filesystem publication and Massive Feishu notifications."""

from __future__ import annotations

import base64
import hmac
import http.client
import json
import os
import re
import shutil
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from .delivery import POINTER, R2, Feishu, SyncError, digest


def validate_massive_manifest(
    payload: Any,
    *,
    expected_dataset: str,
    expected_schema_version: int,
) -> dict[str, Any]:
    """Validate minimal Massive release manifest structure."""
    if not isinstance(payload, dict):
        raise SyncError("Massive manifest must be a JSON object")
    if payload.get("provider") != "massive":
        raise SyncError("Massive manifest provider must be 'massive'")
    if payload.get("dataset") != expected_dataset:
        raise SyncError(
            f"Massive manifest dataset mismatch: expected {expected_dataset!r}, got {payload.get('dataset')!r}"
        )
    if payload.get("schema_version") != expected_schema_version:
        raise SyncError("Massive manifest schema_version mismatch")
    for key in ("release_id", "release_path", "start_date", "through_session"):
        val = payload.get(key)
        if not isinstance(val, str) or not val.strip():
            raise SyncError(f"Massive manifest missing field {key!r}")
    files = payload.get("files")
    if not isinstance(files, dict) or "daily_bars.parquet" not in files:
        raise SyncError("Massive manifest missing files metadata")
    return payload


def _fsync_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _fsync_file(path: Path) -> None:
    with path.open("rb") as handle:
        os.fsync(handle.fileno())


def _validate_release_path(release_path: str, manifest_data: dict[str, Any]) -> str:
    if release_path != manifest_data.get("release_path"):
        raise SyncError("release_path does not match manifest.json")
    if not re.fullmatch(r"releases/[A-Za-z0-9._-]+", release_path):
        raise SyncError(f"Invalid release_path: {release_path!r}")
    return release_path


class LocalPublisher:
    """Atomic local-directory publisher matching the R2 release/commits/latest layout."""

    def __init__(
        self,
        output_dir: Path,
        *,
        dataset: str = "us_dual",
        schema_version: int = 2,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.dataset = dataset
        self.schema_version = schema_version
        self.remote = str(self.output_dir)

    def latest(self) -> dict[str, Any] | None:
        pointer_path = self.output_dir / POINTER
        if not pointer_path.is_file():
            return None
        try:
            payload = json.loads(pointer_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SyncError(f"Local latest.json unreadable: {type(exc).__name__}") from None
        return validate_massive_manifest(
            payload,
            expected_dataset=self.dataset,
            expected_schema_version=self.schema_version,
        )

    def publish(self, staged: Path, pointer: Path, release_path: str) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        commits_dir = self.output_dir / "commits"
        releases_dir = self.output_dir / "releases"
        commits_dir.mkdir(parents=True, exist_ok=True)
        releases_dir.mkdir(parents=True, exist_ok=True)

        manifest_data = json.loads((staged / "manifest.json").read_text(encoding="utf-8"))
        validate_massive_manifest(
            manifest_data,
            expected_dataset=self.dataset,
            expected_schema_version=self.schema_version,
        )
        safe_rel_path = _validate_release_path(release_path, manifest_data)
        release_id = safe_rel_path.removeprefix("releases/")
        dest_dir = self.output_dir / safe_rel_path
        if dest_dir.exists():
            raise SyncError(f"Target release directory already exists: {safe_rel_path}")

        tmp_dest = releases_dir / f".staging-{release_id}-{os.getpid()}"
        if tmp_dest.exists():
            shutil.rmtree(tmp_dest)
        tmp_dest.mkdir(parents=True, exist_ok=True)
        try:
            for item in staged.iterdir():
                if not item.is_file():
                    continue
                target_file = tmp_dest / item.name
                shutil.copy2(item, target_file)
                _fsync_file(target_file)
            for filename, meta in manifest_data["files"].items():
                if not isinstance(meta, dict):
                    raise SyncError(f"Invalid manifest file entry for {filename!r}")
                target_file = tmp_dest / filename
                if not target_file.is_file():
                    raise SyncError(f"Missing staged release file {filename!r}")
                if target_file.stat().st_size != meta.get("bytes"):
                    raise SyncError(f"Local publish size verification failed for {filename}")
                if digest(target_file) != meta.get("sha256"):
                    raise SyncError(f"Local publish SHA-256 verification failed for {filename}")
            os.replace(tmp_dest, dest_dir)
        except Exception:
            if tmp_dest.exists():
                shutil.rmtree(tmp_dest, ignore_errors=True)
            raise

        pointer_text = pointer.read_text(encoding="utf-8")
        commit_path = commits_dir / f"{release_id}.json"
        if commit_path.exists():
            if commit_path.read_text(encoding="utf-8") != pointer_text:
                raise SyncError(
                    f"Immutable commit already exists with different content: {release_id}"
                )
        else:
            _fsync_write_text(commit_path, pointer_text)

        _fsync_write_text(self.output_dir / POINTER, pointer_text)


class MassiveR2(R2):
    """R2 publisher validating Massive release manifests instead of yfinance manifests."""

    def latest(self) -> dict[str, Any] | None:
        files = self._run("lsf", self.remote, "--files-only", "--include", f"/{POINTER}")
        if not files:
            return None
        try:
            raw = self._run("cat", f"{self.remote}/{POINTER}")
            payload = json.loads(raw)
        except (ValueError, TypeError):
            raise SyncError("R2 latest.json is invalid JSON") from None
        return validate_massive_manifest(
            payload,
            expected_dataset=self.dataset,
            expected_schema_version=self.schema_version,
        )


class MassiveFeishu(Feishu):
    """Feishu card sender clearly tagged for parallel Massive trial runs."""

    def send(self, release: dict[str, Any], remote: str) -> None:
        dataset = str(release.get("dataset", "us_dual")).strip() or "us_dual"
        title_tag = f"OMD {dataset.upper()} [Massive试验]"
        stitch = release.get("massive_stitch") or {}
        overlap_bps = stitch.get("overlap_max_close_rel_diff", 0.0) * 10000.0
        summary = [
            f"**交易日（美东）** {release['through_session']}",
            f"**覆盖** {len(release['symbols'])} 只 ETF",
            f"**日线** {release['bar_rows']:,} 条",
            f"**公司行动** {release['files']['corporate_actions.parquet']['rows']:,} 条",
            f"**方案A拼接** 基线截至 {stitch.get('baseline_end', 'n/a')} · 重叠 {stitch.get('overlap_rows', 0)} 行 · 最大收盘差 {overlap_bps:.2f} bp",
        ]
        payload = {
            "msg_type": "interactive",
            "card": {
                "schema": "2.0",
                "header": {
                    "template": "blue",
                    "title": {"tag": "plain_text", "content": f"{title_tag} · 美股日线同步成功"},
                },
                "body": {
                    "elements": [
                        {"tag": "markdown", "content": "\n".join(summary)},
                        {"tag": "hr"},
                        {
                            "tag": "markdown",
                            "content": (
                                f"**发布版本** `{release['release_id']}`\n"
                                f"**输出位置** `{remote}/{release['release_path']}`"
                            ),
                        },
                    ]
                },
            },
        }
        if self.secret:
            timestamp = str(int(time.time()))
            signature = hmac.digest(f"{timestamp}\n{self.secret}".encode(), b"", "sha256")
            payload.update(timestamp=timestamp, sign=base64.b64encode(signature).decode())

        try:
            with closing(http.client.HTTPSConnection("open.feishu.cn", timeout=15)) as conn:
                conn.request(
                    "POST",
                    self.path,
                    body=json.dumps(payload, ensure_ascii=False).encode(),
                    headers={"Content-Type": "application/json; charset=utf-8"},
                )
                response = conn.getresponse()
                if response.status != 200:
                    raise SyncError(f"Feishu failed (HTTP {response.status})")
                result = json.loads(response.read(16384))
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise SyncError(
                f"Feishu delivery could not be confirmed ({type(exc).__name__})"
            ) from None

        code = result.get("code", result.get("StatusCode")) if isinstance(result, dict) else None
        if type(code) is not int:
            raise SyncError("Feishu response has no numeric result code")
        if code:
            raise SyncError(f"Feishu rejected the message (code {code})")


def sanitize_output_target(raw_path: str) -> Path:
    """Validate local output directory path."""
    cleaned = raw_path.strip()
    if not cleaned or re.search(r"[\r\n]", cleaned):
        raise SyncError("OUTPUT_DIR must be a valid local directory path")
    return Path(cleaned)


__all__ = [
    "LocalPublisher",
    "MassiveFeishu",
    "MassiveR2",
    "sanitize_output_target",
    "validate_massive_manifest",
]
