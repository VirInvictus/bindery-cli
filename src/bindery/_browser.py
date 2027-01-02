"""An installed Chrome or Chromium, driven over its debugging pipe with the
standard library alone (#321).

The browser is optional and isolated. It gets a throwaway profile, scripts are
off, host names do not resolve, and every request a page makes is answered
here from the bytes the caller serves, so a book reaches neither the disk nor
the network. Nothing is installed, and the only process stopped is the one
started here.
"""

from __future__ import annotations

import base64
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote, urlsplit

NAMES = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "chrome",
)
_MAC_PATHS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)
ORIGIN = "http://book.invalid/"
FLAGS = (
    "--headless=new",
    "--remote-debugging-pipe",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-default-apps",
    "--disable-extensions",
    "--disable-sync",
    "--disable-gpu",
    "--hide-scrollbars",
    "--mute-audio",
    "--font-render-hinting=none",
    "--force-color-profile=srgb",
    "--force-device-scale-factor=1",
    "--lang=en-US",
    "--host-resolver-rules=MAP * ~NOTFOUND",
)
_START_SECONDS = 30
_REPLY_SECONDS = 60


class BrowserError(RuntimeError):
    """The browser is missing, did not start, or stopped answering."""


def find_browser(chosen: str | None = None) -> str | None:
    """The browser to run: the one asked for, or the first one installed."""
    if chosen:
        return shutil.which(os.path.expanduser(chosen))
    for name in NAMES:
        if found := shutil.which(name):
            return found
    return next((path for path in _MAC_PATHS if os.access(path, os.X_OK)), None)


class Browser:
    """One running browser with one page. Use it as a context manager."""

    def __init__(self, path: str, *, width: int, height: int) -> None:
        if sys.platform == "win32":
            raise BrowserError("rendering is not supported on Windows yet")
        self._path, self._size = path, (width, height)
        # Archive path -> (media type, bytes), or None when it has no such file.
        self.serve: Callable[[str], tuple[str, bytes] | None] = lambda _path: None
        self.missing: list[str] = []
        self.blocked: list[str] = []
        self.served: list[str] = []
        self.version = ""
        self._page = self._frame = self._wanted = ""
        # True once the browser can no longer be used at all.
        self.stopped = False
        self._buffer = b""
        self._next = 0
        self._loaded = False

    def __enter__(self) -> Browser:
        import fcntl

        self._home = tempfile.TemporaryDirectory(
            prefix="bindery-render-", ignore_cleanup_errors=True
        )
        child_in, self._out = os.pipe()
        self._in, child_out = os.pipe()
        # Above every descriptor the child uses, so 3 and 4 can be set freely.
        ends = [
            fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 10) for fd in (child_in, child_out)
        ]

        def attach() -> None:
            os.dup2(ends[0], 3)
            os.dup2(ends[1], 4)

        try:
            self._process = subprocess.Popen(
                [
                    self._path,
                    *FLAGS,
                    f"--user-data-dir={self._home.name}",
                    "about:blank",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                preexec_fn=attach,
                close_fds=False,
                start_new_session=True,
            )
        except OSError as e:
            self._home.cleanup()
            for fd in (self._in, self._out):
                os.close(fd)
            raise BrowserError(f"{self._path} did not start: {e.strerror or e}") from e
        finally:
            for fd in (child_in, child_out, *ends):
                os.close(fd)
        try:
            self._prepare()
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._process.poll() is None:
            try:
                self._send("Browser.close", {}, None)
                self._process.wait(5)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if self._process.poll() is None:
            # Its own session, so this reaches its helpers and nothing else.
            os.killpg(self._process.pid, signal.SIGKILL)
            self._process.wait()
        for fd in (self._in, self._out):
            os.close(fd)
        self._home.cleanup()

    def _prepare(self) -> None:
        version = self.call("Browser.getVersion", session=None, seconds=_START_SECONDS)
        self.version = version["product"]
        self.call("Browser.setDownloadBehavior", {"behavior": "deny"}, session=None)
        target = self.call("Target.createTarget", {"url": "about:blank"}, session=None)
        attached = self.call(
            "Target.attachToTarget",
            {"targetId": target["targetId"], "flatten": True},
            session=None,
        )
        self._page = attached["sessionId"]
        self._frame = target["targetId"]  # a page's main frame shares its id
        self.call("Emulation.setScriptExecutionDisabled", {"value": True})
        self.call("Network.enable")
        self.call("Network.setCacheDisabled", {"cacheDisabled": True})
        self.call("Fetch.enable", {"patterns": [{"urlPattern": "*"}]})
        self.call("Page.enable")
        for domain in ("DOM", "CSS"):
            self.call(f"{domain}.enable")
        width, height = self._size
        self.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
        )

    def _send(self, method: str, params: dict[str, Any], session: str | None) -> int:
        self._next += 1
        message = {"id": self._next, "method": method, "params": params}
        if session:
            message["sessionId"] = session
        data = memoryview(json.dumps(message).encode() + b"\0")
        while data:
            data = data[os.write(self._out, data) :]
        return self._next

    def _receive(self, deadline: float) -> dict[str, Any]:
        while b"\0" not in self._buffer:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self._in], [], [], left)[0]:
                self.stopped = True
                raise BrowserError("the browser stopped answering")
            chunk = os.read(self._in, 1 << 20)
            if not chunk:
                self.stopped = True
                raise BrowserError("the browser closed")
            self._buffer += chunk
        message, self._buffer = self._buffer.split(b"\0", 1)
        return json.loads(message)

    def _event(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        if method == "Page.loadEventFired":
            self._loaded = True
        elif method == "Fetch.requestPaused":
            self._answer(message["params"])

    def _answer(self, paused: dict[str, Any]) -> None:
        url = paused["request"]["url"]
        inside = url.startswith(ORIGIN)
        path = unquote(urlsplit(url).path).lstrip("/") if inside else ""
        main = (
            paused.get("resourceType") == "Document"
            and paused.get("frameId") == self._frame
        )
        if main and not (inside and path == self._wanted):
            # "No content" keeps the page that tried to go elsewhere.
            params = {"requestId": paused["requestId"], "responseCode": 204}
            self._send("Fetch.fulfillRequest", params, self._page)
            self.blocked.append(url[:500])
            return
        found = self.serve(path) if inside else None
        if inside:
            (self.served if found else self.missing).append(path)
        else:
            self.blocked.append(url[:500])
        if found is None:
            params = {
                "requestId": paused["requestId"],
                "errorReason": "BlockedByClient",
            }
            self._send("Fetch.failRequest", params, self._page)
            return
        media_type, data = found
        params = {
            "requestId": paused["requestId"],
            "responseCode": 200,
            "responseHeaders": [{"name": "Content-Type", "value": media_type}],
            "body": base64.b64encode(data).decode("ascii"),
        }
        self._send("Fetch.fulfillRequest", params, self._page)

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session: str | None = "",
        seconds: float = _REPLY_SECONDS,
    ) -> dict[str, Any]:
        """Send one command and answer page requests until its reply comes."""
        wanted = self._send(
            method, params or {}, self._page if session == "" else session
        )
        deadline = time.monotonic() + seconds
        while True:
            message = self._receive(deadline)
            if message.get("id") == wanted:
                if "error" in message:
                    raise BrowserError(f"{method}: {message['error'].get('message')}")
                return message["result"]
            self._event(message)

    def open(self, path: str, url: str, *, seconds: float) -> None:
        """Load the served document `path` and wait until it has settled."""
        self.missing, self.blocked, self.served = [], [], []
        self._wanted, self._loaded = path, False
        deadline = time.monotonic() + seconds
        result = self.call("Page.navigate", {"url": url}, seconds=seconds)
        if problem := result.get("errorText"):
            raise BrowserError(f"{path} did not load: {problem}")
        while not self._loaded:
            self._event(self._receive(deadline))
