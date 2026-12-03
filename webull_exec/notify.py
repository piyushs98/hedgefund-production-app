"""CRITICAL and status posts. The paper outbox is not written.

Trade lines are one line each and are not deduped. A drill writes them
to its notify file and does not post them.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

from webull_exec.broker import scrub
from webull_exec.mode import execution_mode


def channel_prefix() -> str:
    """Sandbox until execution is live. The build still refuses live orders."""
    if execution_mode() == "live":
        return "[WEBULL LIVE]"
    return "[WEBULL SANDBOX]"


class Notifier:
    def __init__(self, store, opener=None, *, drill=False, drill_log=None):
        self.store = store
        self.drill = bool(drill)
        self.drill_log = Path(drill_log) if drill_log else None
        self.opener = opener or urllib.request.urlopen
        self.sent: list[str] = []

    def critical(self, key: str, message: str) -> None:
        text = "CRITICAL webull: " + message
        if self.drill:
            text = "[DRILL] " + text
        if not self.store.alert_once(key, "CRITICAL", text):
            return
        self._emit(text)

    def info(self, key: str, message: str) -> None:
        text = str(message)
        if self.drill:
            text = "[DRILL] " + text
        if not self.store.alert_once(key, "INFO", text):
            return
        self._emit(text)

    def note(self, message: str) -> None:
        """One non-critical trade line. Drill stays on the file."""
        text = channel_prefix() + " " + " ".join(str(message).split())
        self.sent.append(text)
        print(text)
        if self.drill:
            self._write_drill(text)
            return
        self._discord(text)

    def heartbeat(self) -> None:
        if self.drill:
            self._write_drill("[DRILL] heartbeat")
            return
        url = (os.environ.get("WEBULL_HEARTBEAT_URL") or "").strip()
        if not url:
            return
        last = None
        for _attempt in (1, 2):
            try:
                self.opener(url, timeout=10)
                return
            except Exception as exc:
                last = exc
        print(f"[webull] heartbeat failed: {scrub(type(last).__name__ + ': ' + str(last))}")

    def _emit(self, text: str) -> None:
        print(text)
        if self.drill:
            self._write_drill(text)
            return
        self._discord(text)

    def _write_drill(self, text: str) -> None:
        if self.drill_log is None:
            return
        self.drill_log.parent.mkdir(parents=True, exist_ok=True)
        with self.drill_log.open("a", encoding="utf-8") as handle:
            handle.write(text + "\n")

    def _discord(self, text: str) -> None:
        url = (os.environ.get("DISCORD_WEBHOOK") or "").strip()
        if not url:
            return
        body = json.dumps({"content": text[:1900]}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": "webull-exec"},
        )
        try:
            self.opener(req, timeout=5)
        except urllib.error.HTTPError as exc:
            print(f"[webull] discord post failed HTTP {exc.code}")
        except Exception:
            print("[webull] discord post failed")
