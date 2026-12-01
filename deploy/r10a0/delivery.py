"""R2 publication and Feishu delivery for the OpenWrt job."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import subprocess
import time
from contextlib import closing
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

POINTER = "latest.json"
SCHEMA_VERSION = 1


class SyncError(RuntimeError):
    """An error safe to report in deployment logs."""


class R2:
    def __init__(self, remote: str) -> None:
        self.remote = remote
        self.env = {
            key: value for key, value in os.environ.items() if not key.startswith("FEISHU_")
        }

    def _run(self, command: str, *args: str) -> bytes:
        try:
            result = subprocess.run(
                ["rclone", "--config", "/dev/null", command, *args],
                env=self.env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=300,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SyncError(f"R2 {command} could not complete ({type(exc).__name__})") from None
        if result.returncode:
            raise SyncError(f"R2 {command} failed (rclone exit {result.returncode})")
        return result.stdout

    def latest(self) -> dict | None:
        files = self._run("lsf", self.remote, "--files-only", "--include", f"/{POINTER}")
        if not files:
            return None
        try:
            payload = json.loads(self._run("cat", f"{self.remote}/{POINTER}"))
            session = date.fromisoformat(payload["through_session"]).isoformat()
            if (
                payload["schema_version"] != SCHEMA_VERSION
                or payload["dataset"] != "r10a0"
                or not re.fullmatch(rf"{session}-[a-f0-9]{{32}}", payload["release_id"])
                or payload["release_path"] != f"releases/{payload['release_id']}"
                or type(payload["bar_rows"]) is not int
                or payload["bar_rows"] <= 0
                or date.fromisoformat(payload["start_date"]) > date.fromisoformat(session)
            ):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise SyncError("R2 latest.json is invalid or has an unsupported schema") from None
        return payload

    def publish(self, staged: Path, pointer: Path, release_path: str) -> None:
        destination = f"{self.remote}/{release_path}"
        release_id = release_path.removeprefix("releases/")
        self._run("copy", str(staged), destination, "--immutable", "--transfers", "1")
        self._run("check", str(staged), destination, "--download", "--checkers", "1")
        self._run("copyto", str(pointer), f"{self.remote}/commits/{release_id}.json", "--immutable")
        self._run("copyto", str(pointer), f"{self.remote}/{POINTER}", "--ignore-times")


class Feishu:
    def __init__(self, webhook: str, secret: str) -> None:
        url = urlsplit(webhook)
        if (
            url.scheme != "https"
            or url.netloc != "open.feishu.cn"
            or not re.fullmatch(r"/open-apis/bot/v2/hook/[A-Za-z0-9-]+", url.path)
            or url.query
            or url.fragment
        ):
            raise SyncError("FEISHU_WEBHOOK must be a Feishu custom bot HTTPS URL")
        self.path = url.path
        self.secret = secret

    def send(self, release: dict, remote: str) -> None:
        summary = [
            f"**交易日（美东）** {release['through_session']}",
            f"**覆盖** {len(release['symbols'])} 只 ETF",
            f"**日线** {release['bar_rows']:,} 条",
            f"**公司行动** {release['files']['corporate_actions.parquet']['rows']:,} 条",
        ]
        if analyst := release.get("analyst_estimates"):
            summary.append(
                f"**一致预期** {analyst['with_estimates']}/{len(analyst['symbols'])} 只股票有数据"
            )
        payload = {
            "msg_type": "interactive",
            "card": {
                "schema": "2.0",
                "header": {
                    "template": "green",
                    "title": {"tag": "plain_text", "content": "OMD R10A0 · 美股日线同步成功"},
                },
                "body": {
                    "elements": [
                        {"tag": "markdown", "content": "\n".join(summary)},
                        {"tag": "hr"},
                        {
                            "tag": "markdown",
                            "content": (
                                f"**发布版本** `{release['release_id']}`\n"
                                f"**R2 路径** `{remote}/{release['release_path']}`"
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


def digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()
