"""Size-bounded JSONL audit log: one record per non-clean detection."""

import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 2
MAX_BYTES = 4 * 1024 * 1024
BACKUPS = 1
MAX_DETAIL = 200

OUTCOMES = (
    "none",
    "shadow",
    "below_threshold",
    "not_configured",
    "stale",
    "exempt",
    "deduplicated",
    "rate_limited",
    "missing_permission",
    "ban_failed",
    "ban_succeeded",
    "action_failed",
    "action_succeeded",
)


class AuditLog:
    """Append-only JSONL with rotation, so the files never exceed ``(BACKUPS + 1) * MAX_BYTES``.

    Records never hold the raw message: only scores, matched terms (truncated) and ids.
    """

    def __init__(
        self, path: Path, max_bytes: int = MAX_BYTES, backups: int = BACKUPS
    ) -> None:
        """Log to ``path``."""
        self.path = path
        self.max_bytes = max_bytes
        self.backups = backups

    def _rotate(self) -> None:
        if not self.path.exists() or self.path.stat().st_size < self.max_bytes:
            return
        for i in range(self.backups, 0, -1):
            src = self.path if i == 1 else self.path.with_suffix(f".jsonl.{i - 1}")
            if src.exists():
                src.replace(self.path.with_suffix(f".jsonl.{i}"))
        if self.backups == 0:
            self.path.unlink()

    def append(self, record: dict[str, Any]) -> None:
        """Write one record, stamping time and schema version."""
        if record.get("outcomeReason", "none") not in OUTCOMES:
            msg = f"unknown outcomeReason {record.get('outcomeReason')!r}"
            raise ValueError(msg)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._rotate()
        line = json.dumps(
            {"ts": time.time(), "v": SCHEMA_VERSION, **record}, default=str
        )
        with self.path.open("a", encoding="utf-8") as fp:
            fp.write(line + "\n")

    def files(self) -> Iterator[Path]:
        """Yield existing log files, oldest first."""
        for i in range(self.backups, 0, -1):
            p = self.path.with_suffix(f".jsonl.{i}")
            if p.exists():
                yield p
        if self.path.exists():
            yield self.path

    def recent(
        self, seconds: float, guild_id: int | None = None
    ) -> list[dict[str, Any]]:
        """Return records newer than ``seconds`` ago, optionally for one guild."""
        cutoff = time.time() - seconds
        out: list[dict[str, Any]] = []
        for p in self.files():
            with p.open(encoding="utf-8") as fp:
                for line in fp:
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if rec.get("ts", 0) >= cutoff and guild_id in (
                        None,
                        rec.get("guild"),
                    ):
                        out.append(rec)
        return out


def scrub(log: AuditLog, user_id: int) -> int:
    """Rewrite every audit file without records for ``user_id``. Blocking."""
    removed = 0
    for p in list(log.files()):
        kept: list[str] = []
        with p.open(encoding="utf-8") as fp:
            for line in fp:
                try:
                    if json.loads(line).get("user") == user_id:
                        removed += 1
                        continue
                except json.JSONDecodeError:
                    continue
                kept.append(line)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text("".join(kept), encoding="utf-8")
        tmp.replace(p)
    return removed


def truncate(text: str, limit: int = MAX_DETAIL) -> str:
    """Clip evidence detail so matched text cannot balloon the log."""
    return text if len(text) <= limit else text[: limit - 1] + "…"
