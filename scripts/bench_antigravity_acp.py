"""Light, isolated Antigravity ACP benchmark for GIDEON Windows.

Runs ``WinAgyAcpEngine`` against the real ``agy acp`` server in a temporary
profile directory (or ``--profile``) and prints start phases, TTFT, token
overhead, and process-tree memory for a cold turn plus warm follow-ups. Uses
the engine's clean isolated workspace unless ``--workspace`` is passed.

Default run costs two short turns (cold + warm). Optional ``--image`` and
``--tool`` add one turn each. Never touches the user's Antigravity app data.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import shutil
import struct
import sys
import tempfile
import time
import zlib

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import acp_engine_win  # noqa: E402


class _Bus:
    def __init__(self) -> None:
        self.tool_labels: list[str] = []

    def set_state(self, state, **kw) -> None:
        if state == "thinking" and kw.get("detail"):
            self.tool_labels.append(str(kw["detail"]))


class _TTS:
    def __init__(self) -> None:
        self.sentences: list[str] = []
        self._gen = 1

    def current_gen(self) -> int:
        return self._gen

    def queue_sentence(self, text, gen=None) -> None:
        self.sentences.append(text)

    async def prewarm_ws(self) -> None:
        pass

    def interrupt(self) -> None:
        self._gen += 1


def _tree(pid: int | None) -> dict:
    if not pid:
        return {"rss_mb": 0.0, "private_mb": 0.0, "procs": []}
    try:
        import psutil  # type: ignore
    except Exception:
        return {"rss_mb": None, "private_mb": None, "procs": []}
    try:
        root = psutil.Process(pid)
    except Exception:
        return {"rss_mb": 0.0, "private_mb": 0.0, "procs": []}
    procs = [root] + root.children(recursive=True)
    rss = priv = 0
    names = []
    for p in procs:
        try:
            mi = p.memory_info()
            rss += mi.rss
            priv += getattr(mi, "private", 0) or 0
            names.append(f"{p.name()}:{p.pid}")
        except Exception:
            pass
    return {
        "rss_mb": round(rss / 1048576, 1),
        "private_mb": round(priv / 1048576, 1),
        "procs": names,
    }


def _tiny_png(path: Path, rgb=(255, 0, 0), size: int = 24) -> Path:
    raw = b"".join(b"\x00" + bytes(rgb) * size for _ in range(size))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )
    path.write_bytes(png)
    return path


async def run_bench(args: argparse.Namespace) -> dict:
    temp_dir: str | None = None
    if args.profile:
        home = Path(args.profile).expanduser().resolve()
        home.mkdir(parents=True, exist_ok=True)
    else:
        temp_dir = tempfile.mkdtemp(prefix="gideon-agy-acp-bench-")
        home = Path(temp_dir)
    bus = _Bus()
    tts = _TTS()
    include_preamble = not args.bare
    eng = acp_engine_win.WinAgyAcpEngine(
        bus,
        tts,
        home_dir=home,
        workspace_dir=Path(args.workspace).expanduser().resolve() if args.workspace else None,
        model=args.model,
        effort=args.effort,
        preamble=None if include_preamble else "",
    )
    result: dict = {
        "profile": "isolated-temp" if temp_dir else str(home),
        "workspace": str(eng.workspace_dir),
        "preamble_chars": len(eng.preamble),
        "requested_model": args.model,
        "requested_effort": args.effort,
        "turns": [],
        "memory": {},
        "start_meta": {},
    }
    t0 = time.monotonic()
    try:
        await eng.start()
        result["start_meta"] = dict(eng.last_start_meta)
        result["memory"]["after_start"] = _tree(eng.pid)

        async def _turn(label: str, prompt: str, *, speak: bool = False, image_paths=None, timeout_s: float = 120.0) -> None:
            tts.sentences.clear()
            labels_before = len(bus.tool_labels)
            t = time.monotonic()
            reply = await eng.send_prompt(
                prompt, speak=speak, timeout_s=timeout_s, image_paths=image_paths
            )
            elapsed = time.monotonic() - t
            meta = dict(eng.last_call_meta)
            turn_row = {
                    "label": label,
                    "elapsed_s": round(elapsed, 3),
                    "reply_chars": len(reply or ""),
                    "first_token_s": meta.get("first_token_s"),
                    "input_tokens": meta.get("input_tokens"),
                    "output_tokens": meta.get("output_tokens"),
                    "thought_tokens": meta.get("thought_tokens"),
                    "cached_read_tokens": meta.get("cached_read_tokens"),
                    "total_tokens": meta.get("total_tokens"),
                    "context_used": meta.get("context_used"),
                    "stop_reason": meta.get("stop_reason"),
                    "error": meta.get("error"),
                    "tts_chunks": len(tts.sentences),
                    "tool_labels": bus.tool_labels[labels_before:],
                    "model": meta.get("model"),
                    "effort": meta.get("effort"),
                }
            if label == "cold":
                start_s = float(result["start_meta"].get("start_s") or 0.0)
                first_s = float(meta.get("first_token_s") or 0.0)
                turn_row["first_word_from_launch_s"] = round(start_s + first_s, 3)
            result["turns"].append(turn_row)
            result["memory"][f"after_{label}"] = _tree(eng.pid)

        await _turn("cold", "Reply with one short sentence confirming you are online.")
        await _turn("warm", "Now reply with one short sentence confirming you are warm.")
        if args.image:
            img = _tiny_png(home / "bench_red.png")
            await _turn(
                "image",
                "What is the dominant color of this attached image? Reply with one word.",
                image_paths=[str(img)],
            )
        if args.tool:
            await _turn(
                "tool",
                "Use a terminal command to run: python -c \"print('ACP_TOOL_OK')\" and report its exact output.",
                speak=True,
                timeout_s=150.0,
            )
    finally:
        await eng.shutdown()
        result["total_s"] = round(time.monotonic() - t0, 3)
        result["is_running_after_shutdown"] = bool(eng.is_running)
        await asyncio.sleep(0.25)
        result["memory"]["after_shutdown"] = _tree(eng.pid)
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="gemini-helium")
    parser.add_argument("--effort", default="high")
    parser.add_argument("--profile", default="")
    parser.add_argument("--workspace", default="", help="override the engine's clean isolated workspace")
    parser.add_argument("--image", action="store_true", help="add one inline red-PNG image turn")
    parser.add_argument("--tool", action="store_true", help="add one terminal-tool permission turn")
    parser.add_argument(
        "--bare",
        action="store_true",
        help="omit the GIDEON_WIN.md system prompt append (measures base ACP overhead)",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    result = asyncio.run(run_bench(args))
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    sm = result["start_meta"]
    print(
        f"start: {sm.get('start_s')}s (init={sm.get('init_s')}s auth={sm.get('auth_s')}s "
        f"session={sm.get('session_s')}s config={sm.get('config_s')}s) "
        f"version={sm.get('version')} model={sm.get('model')} effort={sm.get('effort')}"
    )
    for turn in result["turns"]:
        print(
            f"{turn['label']:>6}: ttft={turn['first_token_s']}s elapsed={turn['elapsed_s']}s "
            f"in={turn['input_tokens']} cached={turn['cached_read_tokens']} "
            f"out={turn['output_tokens']} thought={turn['thought_tokens']} "
            f"total={turn['total_tokens']} tts={turn['tts_chunks']} "
            f"stop={turn['stop_reason']}"
        )
    for key, mem in result["memory"].items():
        print(f"mem {key}: rss={mem.get('rss_mb')}MB private={mem.get('private_mb')}MB procs={mem.get('procs')}")
    print(f"shutdown: {result['total_s']}s running={result['is_running_after_shutdown']} profile={result['profile']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
