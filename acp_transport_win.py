"""Newline-delimited JSON-RPC 2.0 stdio transport for ACP agents.

ACP uses newline-delimited JSON over UTF-8 stdio (not LSP Content-Length
framing). One JSON object per line. The stdout ``StreamReader`` uses a large
limit so big ``session/update`` frames do not truncate.

Inbound envelopes are classified in order: request (``method`` + ``id``),
notification (``method`` only), response (``id`` only). Notification handlers
run inline in receive order and must not block or await a request on this
transport. Inbound request handlers run in tracked tasks and answer each id
exactly once.
"""
from __future__ import annotations

import asyncio
from collections import deque
import json
import logging
from typing import Any, Awaitable, Callable, Optional

__all__ = [
    "ACPError",
    "ACPEOF",
    "ACPTransport",
    "DEFAULT_FRAME_LIMIT",
    "STDERR_TAIL_LINES",
]

DEFAULT_FRAME_LIMIT = 8 * 1024 * 1024
STDERR_TAIL_LINES = 200
DEFAULT_DRAIN_TIMEOUT_S = 5.0

RequestHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
NotificationHandler = Callable[[dict[str, Any]], Awaitable[None]]


class ACPError(Exception):
    """A JSON-RPC error object returned by the peer."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"ACP error {code}: {message}")
        self.code = code
        self.message = message
        self.data = data


class ACPEOF(Exception):
    """The ACP connection died (EOF, broken pipe, or process exit)."""


def _consume_future_exception(fut: asyncio.Future[Any]) -> None:
    if fut.cancelled():
        return
    try:
        fut.exception()
    except BaseException:
        pass


class ACPTransport:
    """Newline-delimited JSON-RPC 2.0 transport for an ACP agent subprocess."""

    def __init__(
        self,
        argv: list[str],
        cwd: str,
        env: Optional[dict[str, str]] = None,
        *,
        frame_limit: int = DEFAULT_FRAME_LIMIT,
        log: Optional[logging.Logger] = None,
        kill_tree_fn: Optional[Callable[[Any], Any]] = None,
        creationflags: int = 0,
    ) -> None:
        self._argv = list(argv)
        self._cwd = cwd
        self._env = dict(env) if env is not None else None
        self._frame_limit = frame_limit
        self._drain_timeout = DEFAULT_DRAIN_TIMEOUT_S
        self._kill_tree_fn = kill_tree_fn
        self._creationflags = creationflags
        self.log = log if log is not None else logging.getLogger(__name__)

        self._proc: Optional[asyncio.subprocess.Process] = None
        self._reader_task: Optional[asyncio.Task[None]] = None
        self._stderr_task: Optional[asyncio.Task[None]] = None

        self._pending: dict[Any, asyncio.Future[Any]] = {}
        self._next_id = 1

        self._write_lock = asyncio.Lock()
        self._request_handlers: dict[str, RequestHandler] = {}
        self._notification_handlers: dict[str, NotificationHandler] = {}
        self._inbound_tasks: set[asyncio.Task[None]] = set()
        self._answered_inbound: set[Any] = set()

        self._stderr_tail: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        self._closed = False
        self._closing = False
        self._close_done: Optional[asyncio.Future[None]] = None

    # ------------------------------------------------------------------ setup

    async def start(self) -> None:
        if self._proc is not None:
            raise RuntimeError("ACPTransport.start() called twice")
        if self._closed:
            raise RuntimeError("ACPTransport is already closed")

        kwargs: dict[str, Any] = {}
        if self._env is not None:
            kwargs["env"] = self._env
        if self._creationflags:
            kwargs["creationflags"] = self._creationflags

        self._proc = await asyncio.create_subprocess_exec(
            *self._argv,
            cwd=self._cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=self._frame_limit,
            **kwargs,
        )
        self._reader_task = asyncio.create_task(
            self._read_loop(), name="acp-stdout-reader"
        )
        self._stderr_task = asyncio.create_task(
            self._stderr_loop(), name="acp-stderr-reader"
        )

    # -------------------------------------------------------------- outbound

    async def request(
        self,
        method: str,
        params: Optional[dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        proc = self._require_proc()
        if self._closed:
            raise ACPEOF("ACP transport is closed")
        if proc.stdin is None or proc.stdin.is_closing():
            raise ACPEOF("ACP stdin is closed")

        loop = asyncio.get_running_loop()
        req_id = self._next_id
        self._next_id += 1

        fut: asyncio.Future[Any] = loop.create_future()
        fut.add_done_callback(_consume_future_exception)
        self._pending[req_id] = fut

        message: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
        }
        if params is not None:
            message["params"] = params

        try:
            await self._send(message)
            if timeout is None:
                return await fut
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(req_id, None)

    async def notify(
        self, method: str, params: Optional[dict[str, Any]] = None
    ) -> None:
        if self._closed:
            raise ACPEOF("ACP transport is closed")
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        await self._send(message)

    # --------------------------------------------------------------- handlers

    def on_request(self, method: str, handler: RequestHandler) -> None:
        self._request_handlers[method] = handler

    def on_notification(self, method: str, handler: NotificationHandler) -> None:
        self._notification_handlers[method] = handler

    # ------------------------------------------------------------------ state

    @property
    def is_closed(self) -> bool:
        if self._closed:
            return True
        proc = self._proc
        return proc is not None and proc.returncode is not None

    @property
    def stderr_tail(self) -> list[str]:
        return list(self._stderr_tail)

    @property
    def pid(self) -> Optional[int]:
        proc = self._proc
        if proc is not None and proc.returncode is None:
            return proc.pid
        return None

    # ---------------------------------------------------------------- reading

    async def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            self._fail_all(ACPEOF("ACP stdout is unavailable"))
            return
        stdout = proc.stdout
        try:
            while True:
                try:
                    line = await stdout.readline()
                except ValueError:
                    self.log.warning(
                        "acp: dropping oversized stdout frame (limit=%d bytes)",
                        self._frame_limit,
                    )
                    continue
                except (ConnectionResetError, BrokenPipeError):
                    break
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    self.log.warning(
                        "acp: dropping malformed stdout line (%d bytes)", len(line)
                    )
                    continue
                if not isinstance(message, dict):
                    self.log.warning(
                        "acp: dropping non-object stdout frame (%s)",
                        type(message).__name__,
                    )
                    continue
                await self._dispatch(message)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.log.exception("acp: stdout reader crashed")
        finally:
            self._fail_all(ACPEOF("ACP connection closed"))

    async def _stderr_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                try:
                    line = await proc.stderr.readline()
                except ValueError:
                    continue
                except (ConnectionResetError, BrokenPipeError):
                    break
                if not line:
                    break
                text = line.decode("utf-8", "replace").rstrip("\r\n")
                if text:
                    self._stderr_tail.append(text)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.log.debug("acp: stderr reader stopped", exc_info=True)

    async def _dispatch(self, message: dict[str, Any]) -> None:
        if "method" in message:
            method = message["method"]
            if not isinstance(method, str):
                self.log.warning("acp: dropping frame with non-string method")
                return
            params = message.get("params")
            if not isinstance(params, dict):
                params = {}

            if "id" in message:
                self._start_inbound_request(message["id"], method, params)
                return

            handler = self._notification_handlers.get(method)
            if handler is None:
                self.log.debug("acp: unhandled notification %s", method)
                return
            try:
                await handler(params)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.log.exception("acp: notification handler %s raised", method)
            return

        if "id" in message:
            self._resolve_response(message)
            return

        self.log.warning("acp: dropping frame with neither method nor id")

    def _resolve_response(self, message: dict[str, Any]) -> None:
        req_id = message["id"]
        try:
            fut = self._pending.pop(req_id, None)
        except TypeError:
            self.log.warning("acp: dropping response with unhashable id %r", req_id)
            return
        if fut is None:
            self.log.warning("acp: discarding response for unknown/late id %r", req_id)
            return
        if fut.done():
            return

        error = message.get("error")
        if error is not None:
            if isinstance(error, dict):
                code = error.get("code", -32603)
                text = error.get("message", "")
                data = error.get("data")
            else:
                code, text, data = -32603, str(error), None
            fut.set_exception(ACPError(code, text, data))
            return

        result = message.get("result")
        fut.set_result(result if isinstance(result, dict) else {})

    # ------------------------------------------------------ inbound requests

    def _start_inbound_request(
        self, req_id: Any, method: str, params: dict[str, Any]
    ) -> None:
        task = asyncio.create_task(
            self._handle_inbound(req_id, method, params),
            name=f"acp-inbound-{method}",
        )
        self._inbound_tasks.add(task)
        task.add_done_callback(self._inbound_tasks.discard)

    async def _handle_inbound(
        self, req_id: Any, method: str, params: dict[str, Any]
    ) -> None:
        if self._closed:
            return

        handler = self._request_handlers.get(method)
        if handler is None:
            await self._respond_error(req_id, -32601, f"Method not found: {method}")
            return

        try:
            result = await handler(params)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.log.exception("acp: inbound handler %s raised", method)
            await self._respond_error(req_id, -32603, f"Internal error: {exc}")
            return

        if result is None:
            result = {}
        if not isinstance(result, dict):
            await self._respond_error(
                req_id, -32603, "Handler returned a non-object result"
            )
            return
        await self._respond(req_id, result)

    async def _respond(self, req_id: Any, result: dict[str, Any]) -> None:
        if not self._claim_inbound_id(req_id):
            return
        await self._send_safe({"jsonrpc": "2.0", "id": req_id, "result": result})

    async def _respond_error(
        self, req_id: Any, code: int, message: str
    ) -> None:
        if not self._claim_inbound_id(req_id):
            return
        await self._send_safe(
            {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}
        )

    def _claim_inbound_id(self, req_id: Any) -> bool:
        try:
            if req_id in self._answered_inbound:
                self.log.warning(
                    "acp: refusing duplicate response for inbound id %r", req_id
                )
                return False
            self._answered_inbound.add(req_id)
        except TypeError:
            self.log.warning("acp: inbound id %r is unhashable", req_id)
            return False
        return True

    # ---------------------------------------------------------------- writing

    async def _send(self, message: dict[str, Any]) -> None:
        proc = self._require_proc()
        stdin = proc.stdin
        if stdin is None or stdin.is_closing():
            raise ACPEOF("ACP stdin is closed")

        data = (
            json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            + b"\n"
        )

        async with self._write_lock:
            if self._closed or stdin.is_closing():
                raise ACPEOF("ACP stdin is closed")
            try:
                stdin.write(data)
                await asyncio.wait_for(stdin.drain(), timeout=self._drain_timeout)
            except asyncio.TimeoutError as exc:
                self._fail_all(ACPEOF("timed out draining ACP stdin"))
                raise ACPEOF("timed out draining ACP stdin") from exc
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                self._fail_all(ACPEOF(f"ACP stdin write failed: {exc}"))
                raise ACPEOF(f"ACP stdin write failed: {exc}") from exc

    async def _send_safe(self, message: dict[str, Any]) -> None:
        try:
            await self._send(message)
        except ACPEOF as exc:
            self.log.debug("acp: dropping write after connection loss: %s", exc)

    def _require_proc(self) -> asyncio.subprocess.Process:
        if self._proc is None:
            raise ACPEOF("ACP transport has not been started")
        return self._proc

    # --------------------------------------------------------------- teardown

    def _fail_all(self, exc: BaseException) -> None:
        self._closed = True
        pending = list(self._pending.items())
        self._pending.clear()
        for req_id, fut in pending:
            if not fut.done():
                fut.set_exception(exc)
            self.log.debug("acp: failing pending request %r: %s", req_id, exc)

        reader = self._reader_task
        if (
            reader is not None
            and not reader.done()
            and reader is not asyncio.current_task()
        ):
            reader.cancel()

    async def close(self, graceful: bool = True) -> None:
        if self._closing:
            done = self._close_done
            if done is not None and not done.done():
                try:
                    await asyncio.wait_for(asyncio.shield(done), timeout=15.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
            return

        self._closing = True
        self._close_done = asyncio.get_running_loop().create_future()
        try:
            await self._close_impl(graceful)
        finally:
            done = self._close_done
            if done is not None and not done.done():
                done.set_result(None)

    async def _close_impl(self, graceful: bool) -> None:
        proc = self._proc
        self._fail_all(ACPEOF("ACP transport closed"))

        for task in list(self._inbound_tasks):
            task.cancel()
        if self._inbound_tasks:
            await asyncio.gather(*self._inbound_tasks, return_exceptions=True)
        self._inbound_tasks.clear()

        reader = self._reader_task
        if reader is not None and not reader.done():
            reader.cancel()
        if reader is not None:
            await asyncio.gather(reader, return_exceptions=True)
        self._reader_task = None

        if proc is None:
            await self._stop_stderr_task()
            return

        stdin = proc.stdin
        if stdin is not None and not stdin.is_closing():
            try:
                stdin.close()
            except (BrokenPipeError, OSError):
                pass

        if graceful:
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass

        if proc.returncode is None:
            if self._kill_tree_fn is not None:
                try:
                    res = self._kill_tree_fn(proc)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception:
                    self.log.debug("acp: kill tree callback failed", exc_info=True)
            else:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.5)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=4.0)
                except asyncio.TimeoutError:
                    self.log.warning("acp: agent survived kill")

        await self._stop_stderr_task()

    async def _stop_stderr_task(self) -> None:
        task = self._stderr_task
        self._stderr_task = None
        if task is None or task.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=0.5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
