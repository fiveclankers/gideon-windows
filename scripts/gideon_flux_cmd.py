"""Fast stdlib-only Named Pipe client for GIDEON Flux Launcher / Win+R commands.

Talks to GIDEON's silent command server on ``\\\\.\\pipe\\gideon-cmd`` using
newline-delimited UTF-8 JSON over Win32 Named Pipes.

Request schema:
    {"text": "...", "speak": false, "source": "flux"}\n
    {"cmd": "ping"}\n
    {"cmd": "status"}\n
    {"cmd": "mode", "mode": "live"|"classic"}\n
    {"cmd": "voice", "voice": "Kore"|"Zephyr"|"Fenrir"|"Charon"|"Puck"}\n

Response schema:
    {"ok": true, "reply": "...", "intent": "...", "engine": "...", "elapsed_s": 0.14}\n
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import json
import os
import sys
import time
from typing import Any, Optional


DEFAULT_CMD_PIPE = r"\\.\pipe\gideon-cmd"
DEFAULT_TIMEOUT_S = 15.0

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_ERROR_FILE_NOT_FOUND = 2
_ERROR_PIPE_BUSY = 231
_ERROR_BROKEN_PIPE = 109


class PipeClientError(RuntimeError):
    """Raised when the GIDEON command pipe is unavailable or times out."""


VALID_VOICE_MODES = ("live", "classic")
VALID_LIVE_VOICES = ("Kore", "Zephyr", "Fenrir", "Charon", "Puck")
_VOICE_MAP = {v.lower(): v for v in VALID_LIVE_VOICES}


def build_request_payload(
    *,
    text: str = "",
    speak: bool = False,
    source: str = "flux",
    ping: bool = False,
    status: bool = False,
    mode: Optional[str] = None,
    voice: Optional[str] = None,
) -> dict[str, Any]:
    if ping:
        return {"cmd": "ping"}
    if status:
        return {"cmd": "status"}
    if mode is not None:
        norm_mode = str(mode).strip().lower()
        if norm_mode not in VALID_VOICE_MODES:
            raise ValueError(f"Unsupported mode {mode!r}; choose 'live' or 'classic'.")
        return {"cmd": "mode", "mode": norm_mode}
    if voice is not None:
        norm_voice = _VOICE_MAP.get(str(voice).strip().lower())
        if norm_voice is None:
            raise ValueError(
                f"Unsupported voice {voice!r}; choose from {', '.join(VALID_LIVE_VOICES)}."
            )
        return {"cmd": "voice", "voice": norm_voice}
    clean_text = text.strip()
    if not clean_text:
        raise ValueError("Command text must not be empty unless --ping, --status, mode, or voice is set.")
    return {
        "text": clean_text,
        "speak": bool(speak),
        "source": str(source or "flux"),
    }


def _configure_kernel32() -> Any:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE

    k32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    k32.WaitNamedPipeW.restype = wintypes.BOOL

    k32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.WriteFile.restype = wintypes.BOOL

    k32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.ReadFile.restype = wintypes.BOOL

    k32.PeekNamedPipe.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    k32.PeekNamedPipe.restype = wintypes.BOOL

    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


def send_pipe_command(
    payload: dict[str, Any],
    *,
    pipe_name: Optional[str] = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Send one JSON command line over ``pipe_name`` and return parsed JSON reply."""
    if sys.platform != "win32":
        raise PipeClientError("Windows Named Pipes require win32.")

    target_pipe = pipe_name or os.environ.get("GIDEON_CMD_PIPE") or DEFAULT_CMD_PIPE
    timeout = max(0.1, float(timeout_s))
    deadline = time.monotonic() + timeout

    k32 = _configure_kernel32()
    invalid_handle = ctypes.c_void_p(-1).value
    handle = None

    # Open pipe (fast fail if missing; brief wait only if busy).
    while True:
        handle = k32.CreateFileW(
            target_pipe,
            _GENERIC_READ | _GENERIC_WRITE,
            0,
            None,
            _OPEN_EXISTING,
            0,
            None,
        )
        if handle and handle != invalid_handle:
            break

        err = ctypes.get_last_error()
        if err == _ERROR_FILE_NOT_FOUND:
            raise PipeClientError(
                f"GIDEON daemon is not running (pipe {target_pipe} unavailable)."
            )
        if err == _ERROR_PIPE_BUSY:
            remaining_ms = int(max(0.0, (deadline - time.monotonic()) * 1000.0))
            if remaining_ms <= 0 or not k32.WaitNamedPipeW(target_pipe, max(1, min(500, remaining_ms))):
                raise PipeClientError(f"GIDEON command pipe {target_pipe} is busy.")
            continue
        raise PipeClientError(f"Failed to open pipe {target_pipe} (WinError {err}).")

    try:
        wire_bytes = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        written = wintypes.DWORD(0)
        ok = k32.WriteFile(
            handle,
            wire_bytes,
            len(wire_bytes),
            ctypes.byref(written),
            None,
        )
        if not ok or written.value != len(wire_bytes):
            err = ctypes.get_last_error()
            raise PipeClientError(f"Failed writing to pipe {target_pipe} (WinError {err}).")

        buf = bytearray()
        chunk = ctypes.create_string_buffer(4096)
        avail = wintypes.DWORD(0)
        bytes_read = wintypes.DWORD(0)

        while True:
            peek_ok = k32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(avail), None)
            if not peek_ok:
                err = ctypes.get_last_error()
                if err == _ERROR_BROKEN_PIPE and buf:
                    break
                raise PipeClientError(f"Pipe {target_pipe} disconnected before reply (WinError {err}).")

            if avail.value > 0:
                to_read = min(4096, int(avail.value))
                read_ok = k32.ReadFile(handle, chunk, to_read, ctypes.byref(bytes_read), None)
                if not read_ok:
                    err = ctypes.get_last_error()
                    if err == _ERROR_BROKEN_PIPE and buf:
                        break
                    raise PipeClientError(f"Pipe read error on {target_pipe} (WinError {err}).")
                if bytes_read.value > 0:
                    buf.extend(chunk.raw[: bytes_read.value])
                    if b"\n" in buf:
                        break
                continue

            if time.monotonic() >= deadline:
                raise PipeClientError(f"Timed out after {timeout:.1f}s waiting for GIDEON reply.")
            time.sleep(0.005)

        line = bytes(buf).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
        if not line:
            raise PipeClientError("Received empty response from GIDEON command pipe.")
        try:
            resp = json.loads(line)
        except json.JSONDecodeError as exc:
            raise PipeClientError(f"Invalid JSON response from GIDEON: {exc}") from exc

        if not isinstance(resp, dict):
            raise PipeClientError("Unexpected non-object JSON response from GIDEON.")
        return resp
    finally:
        k32.CloseHandle(handle)


def _format_human_reply(resp: dict[str, Any], *, is_ping: bool = False, is_status: bool = False) -> str:
    if is_ping:
        if resp.get("ok"):
            return str(resp.get("reply") or "pong")
        return str(resp.get("error") or resp.get("reply") or "ping failed")
    if is_status:
        if resp.get("reply"):
            return str(resp["reply"])
        state = resp.get("state", "unknown")
        engine = resp.get("engine", "")
        voice_mode = resp.get("voice_mode", "")
        live_voice = resp.get("live_voice", "")
        parts = [f"state={state}"]
        if engine:
            parts.append(f"engine={engine}")
        if voice_mode:
            parts.append(f"mode={voice_mode}")
        if live_voice:
            parts.append(f"voice={live_voice}")
        return " ".join(parts)
    if resp.get("reply"):
        return str(resp["reply"])
    if resp.get("error"):
        return str(resp["error"])
    return "ok" if resp.get("ok") else "failed"


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gideon-cmd",
        description=(
            "Send a silent command, mode/voice switch (mode <live|classic>, "
            "voice <Kore|Zephyr|Fenrir|Charon|Puck>), or query to the running GIDEON Windows daemon."
        ),
    )
    p.add_argument(
        "text",
        nargs="*",
        help="Command/question, or subcommands: ping | status | mode <live|classic> | voice <name>",
    )
    p.add_argument("--speak", action="store_true", help="Allow GIDEON to speak the reply aloud")
    p.add_argument("--source", default="flux", help="Origin tag sent to GIDEON (default: flux)")
    p.add_argument("--ping", action="store_true", help="Ping the GIDEON command pipe")
    p.add_argument("--status", action="store_true", help="Fetch daemon status")
    p.add_argument("--json", action="store_true", help="Print raw JSON response")
    p.add_argument("--pipe", default=None, help=f"Named pipe path (default: {DEFAULT_CMD_PIPE})")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="Reply timeout in seconds")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    tokens = [tok.strip() for tok in args.text if tok.strip()]
    text = " ".join(tokens).strip()
    split_tokens = text.split()

    is_ping = bool(args.ping)
    is_status = bool(args.status)
    mode_arg: Optional[str] = None
    voice_arg: Optional[str] = None

    if not is_ping and not is_status and split_tokens:
        head = split_tokens[0].lower()
        if len(split_tokens) == 1 and head == "ping":
            is_ping = True
        elif len(split_tokens) == 1 and head == "status":
            is_status = True
        elif len(split_tokens) == 2 and head == "mode":
            mode_arg = split_tokens[1]
        elif len(split_tokens) == 2 and head == "voice":
            voice_arg = split_tokens[1]

    try:
        payload = build_request_payload(
            text=text,
            speak=args.speak,
            source=args.source,
            ping=is_ping,
            status=is_status,
            mode=mode_arg,
            voice=voice_arg,
        )
    except ValueError as exc:
        if mode_arg is not None or voice_arg is not None:
            print(str(exc), file=sys.stderr)
        else:
            parser.print_help(sys.stderr)
        return 2

    try:
        resp = send_pipe_command(payload, pipe_name=args.pipe, timeout_s=args.timeout)
    except PipeClientError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(str(exc), file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(resp, ensure_ascii=False))
    else:
        print(_format_human_reply(resp, is_ping=is_ping, is_status=is_status))
    return 0 if resp.get("ok", False) else 1


if __name__ == "__main__":
    raise SystemExit(main())
