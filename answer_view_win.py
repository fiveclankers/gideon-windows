#!/usr/bin/env python3
"""Compact validated Answer View schema, atomic state persistence, HTML/MathML & Tk viewer.

Designed for Priority 2A (written answers alongside Live speech + PDF walkthrough)
and Priority 3 (hold-to-circle screen questions with scrollable math explanations).
Zero third-party dependencies: uses Python stdlib plus lazy-imported ``tkinter``.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import ctypes
from ctypes import wintypes
import html
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Optional
import uuid
import webbrowser

LOCAL_APP_DATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
DEFAULT_ANSWER_VIEW_STATE_PATH = LOCAL_APP_DATA / "gideon-win" / "answer_view.json"
ANSWER_VIEW_STATE_PATH = DEFAULT_ANSWER_VIEW_STATE_PATH
DEFAULT_CMD_PIPE = r"\\.\pipe\gideon-cmd"
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_ERROR_FILE_NOT_FOUND = 2
_ERROR_PIPE_BUSY = 231
_ERROR_BROKEN_PIPE = 109
_PENDING_DISMISS_THREADS: list[threading.Thread] = []

_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n(.*?)\n\s*```\s*$", re.DOTALL | re.IGNORECASE)

_SYMBOL_MAP: dict[str, str] = {
    r"\partial": "∂",
    r"\nabla": "∇",
    r"\cdot": "·",
    r"\times": "×",
    r"\pm": "±",
    r"\mp": "∓",
    r"\neq": "≠",
    r"\ne": "≠",
    r"\leq": "≤",
    r"\le": "≤",
    r"\geq": "≥",
    r"\ge": "≥",
    r"\approx": "≈",
    r"\equiv": "≡",
    r"\propto": "∝",
    r"\infty": "∞",
    r"\pi": "π",
    r"\theta": "θ",
    r"\phi": "φ",
    r"\varphi": "φ",
    r"\alpha": "α",
    r"\beta": "β",
    r"\gamma": "γ",
    r"\delta": "δ",
    r"\epsilon": "ε",
    r"\varepsilon": "ε",
    r"\rho": "ρ",
    r"\varrho": "ρ",
    r"\tau": "τ",
    r"\eta": "η",
    r"\zeta": "ζ",
    r"\chi": "χ",
    r"\kappa": "κ",
    r"\nu": "ν",
    r"\xi": "ξ",
    r"\psi": "ψ",
    r"\Psi": "Ψ",
    r"\Phi": "Φ",
    r"\Theta": "Θ",
    r"\Lambda": "Λ",
    r"\Pi": "Π",
    r"\Gamma": "Γ",
    r"\lambda": "λ",
    r"\mu": "μ",
    r"\sigma": "σ",
    r"\omega": "ω",
    r"\Delta": "Δ",
    r"\Sigma": "Σ",
    r"\Omega": "Ω",
    r"\int": "∫",
    r"\oint": "∮",
    r"\sum": "∑",
    r"\prod": "∏",
    r"\in": "∈",
    r"\notin": "∉",
    r"\subset": "⊂",
    r"\subseteq": "⊆",
    r"\cup": "∪",
    r"\cap": "∩",
    r"\Rightarrow": "⇒",
    r"\Leftrightarrow": "⇔",
    r"\rightarrow": "→",
    r"\to": "→",
    r"\leftarrow": "←",
    r"\forall": "∀",
    r"\exists": "∃",
    r"\quad": "  ",
    r"\qquad": "    ",
    r"\,": " ",
    r"\;": " ",
    r"\!": "",
}

_HAT_UNICODE_MAP: dict[str, str] = {
    "i": "î",
    r"\imath": "î",
    "j": "ĵ",
    r"\jmath": "ĵ",
    "k": "k̂",
    "n": "n̂",
    "r": "r̂",
    "x": "x̂",
    "y": "ŷ",
    "z": "ẑ",
    "u": "û",
    "v": "v̂",
}


# ---------------------------------------------------------------------------
# Schema Dataclasses & Validation
# ---------------------------------------------------------------------------

@dataclass
class AnswerItem:
    index: int
    name: str
    size: str = ""
    detail: str = ""
    path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AnswerEquation:
    latex: str
    display: bool = True
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AnswerDocument:
    answer_id: str = ""
    title: str = "Answer"
    question: str = ""
    short_answer: str = ""
    prose: str = ""
    items: list[AnswerItem] = field(default_factory=list)
    equations: list[AnswerEquation] = field(default_factory=list)
    note: str = ""
    speech_summary: str = ""
    attachment: Optional[dict[str, Any]] = None
    list_id: str = ""
    provider: str = ""
    status: str = "ok"
    domain: str = ""
    revision: int = 0
    created_ts: float = field(default_factory=time.time)
    expires_at: float = 0.0

    def __post_init__(self) -> None:
        if not self.answer_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.answer_id):
            self.answer_id = f"ans_{uuid.uuid4().hex[:10]}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "answer_id": self.answer_id,
            "title": self.title,
            "question": self.question,
            "short_answer": self.short_answer,
            "prose": self.prose,
            "items": [it.to_dict() for it in self.items],
            "equations": [eq.to_dict() for eq in self.equations],
            "note": self.note,
            "speech_summary": self.speech_summary,
            "attachment": dict(self.attachment) if isinstance(self.attachment, dict) else None,
            "list_id": self.list_id,
            "provider": self.provider,
            "status": self.status,
            "domain": self.domain,
            "revision": int(self.revision),
            "created_ts": float(self.created_ts),
            "expires_at": float(self.expires_at),
        }


def _safe_str(val: Any, default: str = "") -> str:
    if val is None:
        return default
    if isinstance(val, (str, int, float, bool)):
        return str(val).strip()
    return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _short_speech_from_text(text: str, max_chars: int = 220) -> str:
    clean = " ".join(str(text or "").split()).strip()
    if not clean:
        return ""
    if len(clean) <= max_chars:
        return clean
    cut = clean[:max_chars].rsplit(" ", 1)[0].rstrip(",;:")
    return (cut or clean[:max_chars]).rstrip() + "..."


def _fallback_text_doc(raw_text: str, *, reason: str = "") -> AnswerDocument:
    text = str(raw_text or "").strip()
    return AnswerDocument(
        title="Answer",
        short_answer="",
        prose=text,
        speech_summary=_short_speech_from_text(text),
        note=reason,
        status="fallback_text",
    )


def validate_answer_payload(payload: Any) -> tuple[bool, list[str], AnswerDocument]:
    """Validate a raw dict against the Answer View schema without ever raising.

    Returns ``(is_valid, warnings, doc)`` where ``doc`` is always a safe
    :class:`AnswerDocument` suitable for display or HTML rendering.
    """
    warnings: list[str] = []
    if isinstance(payload, AnswerDocument):
        return True, [], payload

    if not isinstance(payload, dict):
        warnings.append(f"Expected JSON object, got {type(payload).__name__}.")
        return False, warnings, _fallback_text_doc(str(payload or ""), reason="Malformed answer payload.")

    def _str_field(key: str, default: str = "") -> str:
        val = payload.get(key)
        if val is None:
            return default
        if not isinstance(val, str):
            warnings.append(f"Field '{key}' expected string, got {type(val).__name__}.")
            if isinstance(val, (int, float, bool)):
                return str(val)
            return default
        return val.strip()

    raw_items = payload.get("items")
    items: list[AnswerItem] = []
    if raw_items is not None:
        if not isinstance(raw_items, list):
            warnings.append(f"Field 'items' expected list, got {type(raw_items).__name__}.")
        else:
            for pos, entry in enumerate(raw_items, start=1):
                if isinstance(entry, str):
                    items.append(AnswerItem(index=pos, name=entry.strip()))
                    continue
                if not isinstance(entry, dict):
                    warnings.append(f"items[{pos - 1}] expected object, got {type(entry).__name__}.")
                    continue
                raw_idx = entry.get("index", pos)
                try:
                    idx = int(raw_idx) if not isinstance(raw_idx, bool) else pos
                except (TypeError, ValueError):
                    warnings.append(f"items[{pos - 1}].index is invalid; using {pos}.")
                    idx = pos
                name = _safe_str(entry.get("name") or entry.get("filename"))
                if not name:
                    warnings.append(f"items[{pos - 1}] is missing a name.")
                    continue
                items.append(
                    AnswerItem(
                        index=idx,
                        name=name,
                        size=_safe_str(entry.get("size")),
                        detail=_safe_str(entry.get("detail")),
                        path=_safe_str(entry.get("path")),
                    )
                )

    raw_eqs = payload.get("equations")
    equations: list[AnswerEquation] = []
    if raw_eqs is not None:
        if not isinstance(raw_eqs, list):
            warnings.append(f"Field 'equations' expected list, got {type(raw_eqs).__name__}.")
        else:
            for pos, entry in enumerate(raw_eqs):
                if isinstance(entry, str):
                    latex = entry.strip()
                    if latex:
                        equations.append(AnswerEquation(latex=latex, display=True))
                    continue
                if not isinstance(entry, dict):
                    warnings.append(f"equations[{pos}] expected object, got {type(entry).__name__}.")
                    continue
                latex = _safe_str(entry.get("latex") or entry.get("expr"))
                if not latex:
                    warnings.append(f"equations[{pos}] is missing latex.")
                    continue
                disp_raw = entry.get("display", True)
                display = bool(disp_raw) if isinstance(disp_raw, bool) else True
                equations.append(
                    AnswerEquation(
                        latex=latex,
                        display=display,
                        label=_safe_str(entry.get("label")),
                    )
                )

    raw_att = payload.get("attachment")
    attachment: Optional[dict[str, Any]] = None
    if raw_att is not None:
        if isinstance(raw_att, dict):
            attachment = {str(k): v for k, v in raw_att.items() if isinstance(v, (str, int, float, bool)) or v is None}
        else:
            warnings.append(f"Field 'attachment' expected object or null, got {type(raw_att).__name__}.")

    prose = _str_field("prose")
    short_answer = _str_field("short_answer")
    speech_summary = _str_field("speech_summary") or _short_speech_from_text(short_answer or prose)
    title = _str_field("title", default="Answer") or "Answer"
    created_raw = payload.get("created_ts")
    created_ts = _safe_float(created_raw, default=time.time()) if created_raw is not None else time.time()
    expires_raw = payload.get("expires_at")
    expires_at = _safe_float(expires_raw, default=0.0)
    if created_raw is not None and not isinstance(created_raw, (int, float)):
        warnings.append("Field 'created_ts' expected number.")
    if expires_raw is not None and not isinstance(expires_raw, (int, float)):
        warnings.append("Field 'expires_at' expected number.")

    rev_raw = payload.get("revision")
    revision = 0
    if rev_raw is not None:
        if isinstance(rev_raw, bool) or not isinstance(rev_raw, int):
            warnings.append("Field 'revision' expected integer.")
        else:
            revision = max(0, int(rev_raw))

    doc = AnswerDocument(
        answer_id=_str_field("answer_id") or f"ans_{uuid.uuid4().hex[:10]}",
        title=title,
        question=_str_field("question"),
        short_answer=short_answer,
        prose=prose,
        items=items,
        equations=equations,
        note=_str_field("note"),
        speech_summary=speech_summary,
        attachment=attachment,
        list_id=_str_field("list_id"),
        provider=_str_field("provider"),
        status=_str_field("status", default="ok") or "ok",
        domain=_str_field("domain"),
        revision=revision,
        created_ts=created_ts,
        expires_at=expires_at,
    )
    return len(warnings) == 0, warnings, doc


def parse_answer_payload(raw: str | bytes | dict[str, Any] | AnswerDocument) -> AnswerDocument:
    """Parse JSON string/bytes/dict into a validated :class:`AnswerDocument`.

    Malformed JSON or unexpected shapes never raise; they degrade cleanly to a
    readable plain-text ``AnswerDocument`` with ``status="fallback_text"``.
    """
    if isinstance(raw, AnswerDocument):
        return raw
    if isinstance(raw, dict):
        _, _, doc = validate_answer_payload(raw)
        return doc
    if isinstance(raw, bytes):
        raw_text = raw.decode("utf-8", errors="replace")
    else:
        raw_text = str(raw if raw is not None else "")

    stripped = raw_text.strip()
    if not stripped:
        return _fallback_text_doc("")

    fence_m = _FENCE_RE.match(stripped)
    candidate = fence_m.group(1).strip() if fence_m else stripped

    try:
        parsed = json.loads(candidate)
    except Exception:
        return _fallback_text_doc(raw_text)

    if not isinstance(parsed, dict):
        return _fallback_text_doc(raw_text)

    _, warnings, doc = validate_answer_payload(parsed)
    if warnings and doc.status == "ok":
        doc.status = "degraded"
    return doc


# ---------------------------------------------------------------------------
# Atomic State Persistence
# ---------------------------------------------------------------------------

def resolve_answer_state_path(path: Optional[Path] = None) -> Path:
    """Resolve Answer View JSON path, honoring ``GIDEON_ANSWER_VIEW_PATH`` at call time."""
    if path is not None:
        return Path(path)
    if Path(ANSWER_VIEW_STATE_PATH) != DEFAULT_ANSWER_VIEW_STATE_PATH:
        return Path(ANSWER_VIEW_STATE_PATH)
    env_val = os.environ.get("GIDEON_ANSWER_VIEW_PATH", "").strip()
    if env_val:
        return Path(env_val)
    return Path(ANSWER_VIEW_STATE_PATH)


_REVISION_LOCK = threading.Lock()
_LAST_ANSWER_REVISION = 0


def _read_existing_revision(target: Path) -> int:
    if not target.is_file():
        return 0
    try:
        raw = target.read_text(encoding="utf-8", errors="replace")
        obj = json.loads(raw)
        if isinstance(obj, dict):
            rev = obj.get("revision")
            if isinstance(rev, int) and not isinstance(rev, bool) and rev > 0:
                return rev
    except Exception:
        return 0
    return 0


def write_answer_state(
    doc_or_payload: AnswerDocument | dict[str, Any] | str,
    *,
    path: Optional[Path] = None,
) -> Path:
    """Atomically persist an Answer View document to JSON (``tmp`` + ``os.replace``)."""
    global _LAST_ANSWER_REVISION
    target = resolve_answer_state_path(path)
    doc = parse_answer_payload(doc_or_payload)
    target.parent.mkdir(parents=True, exist_ok=True)
    with _REVISION_LOCK:
        if doc.revision and doc.revision > 0:
            doc.revision = int(doc.revision)
            if doc.revision > _LAST_ANSWER_REVISION:
                _LAST_ANSWER_REVISION = doc.revision
        else:
            prev_file_rev = _read_existing_revision(target)
            next_rev = max(prev_file_rev, _LAST_ANSWER_REVISION) + 1
            doc.revision = next_rev
            _LAST_ANSWER_REVISION = next_rev
        serialized = json.dumps(doc.to_dict(), ensure_ascii=False, indent=2)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(target.parent),
            prefix=f".{target.stem}_",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(serialized)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            for attempt in range(4):
                try:
                    os.replace(tmp_name, target)
                    break
                except PermissionError:
                    if attempt >= 3:
                        raise
                    time.sleep(0.015)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    return target


def read_answer_state(*, path: Optional[Path] = None) -> Optional[AnswerDocument]:
    """Read the persisted Answer View document; return ``None`` if absent or empty."""
    target = resolve_answer_state_path(path)
    if not target.is_file():
        return None
    try:
        raw = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not raw.strip():
        return None
    return parse_answer_payload(raw)


def clear_answer_state(*, path: Optional[Path] = None) -> None:
    """Remove the persisted Answer View state file if present."""
    target = resolve_answer_state_path(path)
    try:
        target.unlink(missing_ok=True)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Lightweight LaTeX -> Unicode & MathML Formatting (Zero Dependencies)
# ---------------------------------------------------------------------------

def _read_braced_group(src: str, pos: int) -> tuple[str, int]:
    """Read ``{...}`` starting at *pos* (handling nested braces); return ``(inner, next_pos)``."""
    n = len(src)
    while pos < n and src[pos].isspace():
        pos += 1
    if pos >= n:
        return "", n
    if src[pos] != "{":
        if src[pos] == "\\":
            cmd_m = re.match(r"\\[A-Za-z]+|\\.", src[pos:])
            if cmd_m:
                tok = cmd_m.group(0)
                return tok, pos + len(tok)
        return src[pos], pos + 1
    depth = 0
    start = pos + 1
    i = pos
    while i < n:
        ch = src[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[start:i], i + 1
        i += 1
    return src[start:], n


def _replace_cmd_1arg(src: str, cmd: str, transform: Callable[[str], str]) -> str:
    needle = f"\\{cmd}"
    out: list[str] = []
    i = 0
    n = len(src)
    while i < n:
        idx = src.find(needle, i)
        if idx < 0:
            out.append(src[i:])
            break
        after = idx + len(needle)
        if after < n and src[after].isalpha():
            out.append(src[i:after])
            i = after
            continue
        out.append(src[i:idx])
        arg, next_pos = _read_braced_group(src, after)
        out.append(transform(arg))
        i = next_pos
    return "".join(out)


def _replace_cmd_2arg(src: str, cmd: str, transform: Callable[[str, str], str]) -> str:
    needle = f"\\{cmd}"
    out: list[str] = []
    i = 0
    n = len(src)
    while i < n:
        idx = src.find(needle, i)
        if idx < 0:
            out.append(src[i:])
            break
        after = idx + len(needle)
        if after < n and src[after].isalpha():
            out.append(src[i:after])
            i = after
            continue
        out.append(src[i:idx])
        arg1, p1 = _read_braced_group(src, after)
        arg2, p2 = _read_braced_group(src, p1)
        out.append(transform(arg1, arg2))
        i = p2
    return "".join(out)


def _format_hat_unicode(arg: str) -> str:
    key = arg.strip()
    if key in _HAT_UNICODE_MAP:
        return _HAT_UNICODE_MAP[key]
    if len(key) == 1 and key.isalpha():
        return key + "\u0302"
    return f"({format_latex_unicode(key)})\u0302"


_SUBSCRIPT_MAP: dict[str, str] = {
    "0": "₀", "1": "₁", "2": "₂", "3": "₃", "4": "₄",
    "5": "₅", "6": "₆", "7": "₇", "8": "₈", "9": "₉",
    "+": "₊", "-": "₋", "=": "₌", "(": "₍", ")": "₎",
    "a": "ₐ", "e": "ₑ", "h": "ₕ", "i": "ᵢ", "j": "ⱼ",
    "k": "ₖ", "l": "ₗ", "m": "ₘ", "n": "ₙ", "o": "ₒ",
    "p": "ₚ", "r": "ᵣ", "s": "ₛ", "t": "ₜ", "u": "ᵤ",
    "v": "ᵥ", "x": "ₓ",
}

_SUPERSCRIPT_MAP: dict[str, str] = {
    "0": "⁰", "1": "¹", "2": "²", "3": "³", "4": "⁴",
    "5": "⁵", "6": "⁶", "7": "⁷", "8": "⁸", "9": "⁹",
    "+": "⁺", "-": "⁻", "=": "⁼", "(": "⁽", ")": "⁾",
    "i": "ⁱ", "n": "ⁿ",
}


def _to_unicode_script(text: str, table: dict[str, str]) -> Optional[str]:
    clean = text.strip()
    if not clean:
        return None
    mapped: list[str] = []
    for ch in clean:
        if ch not in table:
            return None
        mapped.append(table[ch])
    return "".join(mapped)


def _format_frac_unicode(num_raw: str, den_raw: str) -> str:
    num = format_latex_unicode(num_raw)
    den = format_latex_unicode(den_raw)
    needs_num_parens = bool(re.search(r"[\s+\-−*/]", num))
    needs_den_parens = bool(re.search(r"[\s+\-−*/]", den))
    n_s = f"({num})" if needs_num_parens else num
    d_s = f"({den})" if needs_den_parens else den
    return f"{n_s} / {d_s}"


def format_latex_unicode(latex: str) -> str:
    """Convert common LaTeX math snippets into readable Unicode text."""
    s = str(latex or "").strip()
    if not s:
        return ""
    s = re.sub(r"\\(?:left|right)\b", "", s)
    s = _replace_cmd_1arg(s, "text", lambda a: a)
    s = _replace_cmd_1arg(s, "mathrm", lambda a: a)
    s = _replace_cmd_1arg(s, "mathbf", lambda a: a)
    s = _replace_cmd_1arg(s, "hat", _format_hat_unicode)
    s = _replace_cmd_1arg(s, "vec", lambda a: a.strip() + "\u20d7" if len(a.strip()) == 1 else f"vec({a.strip()})")
    s = _replace_cmd_1arg(s, "boxed", lambda a: f"[ {format_latex_unicode(a)} ]")
    s = _replace_cmd_1arg(s, "sqrt", lambda a: f"√({format_latex_unicode(a)})")
    s = _replace_cmd_2arg(s, "frac", _format_frac_unicode)
    for cmd, sym in sorted(_SYMBOL_MAP.items(), key=lambda kv: len(kv[0]), reverse=True):
        s = s.replace(cmd, sym)

    # Convert simple subscripts (_0, _{0}, _i, _{max}) and superscripts (^2, ^{-1})
    def _sub_repl(m: re.Match[str]) -> str:
        raw = m.group(1) if m.group(1) is not None else m.group(2)
        converted = _to_unicode_script(raw, _SUBSCRIPT_MAP)
        return converted if converted is not None else m.group(0)

    def _sup_repl(m: re.Match[str]) -> str:
        raw = m.group(1) if m.group(1) is not None else m.group(2)
        converted = _to_unicode_script(raw, _SUPERSCRIPT_MAP)
        return converted if converted is not None else m.group(0)

    s = re.sub(r"_(?:\{([^{}]+)\}|([0-9aehijklmnoprstuvx]))", _sub_repl, s)
    s = re.sub(r"\^(?:\{([^{}]+)\}|([0-9in]))", _sup_repl, s)
    # Remove trivial grouping braces
    s = s.replace("{", "").replace("}", "")
    # Use proper typographic minus sign (−) for subtraction and unary negation
    s = re.sub(r"(?<![A-Za-z])-(?=\s*[\dA-Za-z(∂∇îĵ√])", "−", s)
    s = re.sub(r"\s+-\s+", " − ", s)
    return " ".join(s.split())


def _latex_to_mathml_nodes(src: str) -> str:
    """Recursively convert a LaTeX subset into MathML child nodes."""
    out: list[str] = []
    i = 0
    n = len(src)

    while i < n:
        ch = src[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "{":
            inner, i = _read_braced_group(src, i)
            out.append(f"<mrow>{_latex_to_mathml_nodes(inner)}</mrow>")
            continue
        if ch == "\\":
            cmd_m = re.match(r"\\([A-Za-z]+|[,;!])", src[i:])
            if cmd_m:
                name = cmd_m.group(1)
                cmd = "\\" + name
                i += len(cmd)
                if name in {"left", "right"}:
                    continue
                if name == "frac":
                    num, i = _read_braced_group(src, i)
                    den, i = _read_braced_group(src, i)
                    out.append(
                        f"<mfrac><mrow>{_latex_to_mathml_nodes(num)}</mrow>"
                        f"<mrow>{_latex_to_mathml_nodes(den)}</mrow></mfrac>"
                    )
                    continue
                if name == "sqrt":
                    arg, i = _read_braced_group(src, i)
                    out.append(f"<msqrt><mrow>{_latex_to_mathml_nodes(arg)}</mrow></msqrt>")
                    continue
                if name == "boxed":
                    arg, i = _read_braced_group(src, i)
                    out.append(
                        f'<menclose notation="box" class="eq-boxed">'
                        f"<mrow>{_latex_to_mathml_nodes(arg)}</mrow></menclose>"
                    )
                    continue
                if name == "hat":
                    arg, i = _read_braced_group(src, i)
                    key = arg.strip()
                    if key in {"i", r"\imath"}:
                        out.append('<mover accent="true"><mi>ı</mi><mo>^</mo></mover>')
                    elif key in {"j", r"\jmath"}:
                        out.append('<mover accent="true"><mi>ȷ</mi><mo>^</mo></mover>')
                    else:
                        out.append(
                            f'<mover accent="true"><mrow>{_latex_to_mathml_nodes(key)}</mrow><mo>^</mo></mover>'
                        )
                    continue
                if name == "vec":
                    arg, i = _read_braced_group(src, i)
                    out.append(
                        f'<mover accent="true"><mrow>{_latex_to_mathml_nodes(arg)}</mrow><mo>→</mo></mover>'
                    )
                    continue
                if name in {"text", "mathrm", "mathbf"}:
                    arg, i = _read_braced_group(src, i)
                    out.append(f"<mtext>{html.escape(arg)}</mtext>")
                    continue
                if cmd in _SYMBOL_MAP:
                    sym = _SYMBOL_MAP[cmd]
                    tag = "mi" if sym in {"π", "θ", "φ", "α", "β", "γ", "δ", "ε", "λ", "μ", "σ", "ω"} else "mo"
                    out.append(f"<{tag}>{html.escape(sym)}</{tag}>")
                    continue
                if name in {"imath", "jmath"}:
                    out.append(f"<mi>{'ı' if name == 'imath' else 'ȷ'}</mi>")
                    continue
                out.append(f"<mi>{html.escape(name)}</mi>")
                continue
            out.append(f"<mo>{html.escape(ch)}</mo>")
            i += 1
            continue

        if ch in {"^", "_"} and out:
            base = out.pop()
            arg, i = _read_braced_group(src, i + 1)
            tag = "msup" if ch == "^" else "msub"
            # Handle combined sub + super
            if i < n and src[i] in {"^", "_"} and src[i] != ch:
                other = src[i]
                arg2, i = _read_braced_group(src, i + 1)
                sub_html = _latex_to_mathml_nodes(arg if ch == "_" else arg2)
                sup_html = _latex_to_mathml_nodes(arg2 if ch == "_" else arg)
                out.append(f"<msubsup>{base}<mrow>{sub_html}</mrow><mrow>{sup_html}</mrow></msubsup>")
            else:
                out.append(f"<{tag}>{base}<mrow>{_latex_to_mathml_nodes(arg)}</mrow></{tag}>")
            continue

        if ch == "-":
            out.append("<mo>−</mo>")
            i += 1
            continue
        if ch.isdigit():
            num_m = re.match(r"\d+(?:\.\d+)?", src[i:])
            tok = num_m.group(0) if num_m else ch
            out.append(f"<mn>{html.escape(tok)}</mn>")
            i += len(tok)
            continue
        if ch.isalpha():
            out.append(f"<mi>{html.escape(ch)}</mi>")
            i += 1
            continue
        if ch in "+=()[],;:/|":
            out.append(f"<mo>{html.escape(ch)}</mo>")
            i += 1
            continue
        out.append(f"<mtext>{html.escape(ch)}</mtext>")
        i += 1

    return "".join(out)


def latex_to_mathml(latex: str, *, display: bool = True) -> str:
    """Wrap LaTeX converted nodes in a MathML ``<math>`` element."""
    mode = "block" if display else "inline"
    body = _latex_to_mathml_nodes(str(latex or "").strip())
    return f'<math display="{mode}" xmlns="http://www.w3.org/1998/Math/MathML"><mrow>{body}</mrow></math>'


# ---------------------------------------------------------------------------
# Self-Contained Dark HTML Renderer
# ---------------------------------------------------------------------------

def _attachment_label(attachment: Optional[dict[str, Any]]) -> str:
    if not isinstance(attachment, dict):
        return ""
    explicit = _safe_str(attachment.get("label"))
    if explicit:
        return explicit
    kind = _safe_str(attachment.get("kind") or "Cropped selection")
    target = _safe_str(attachment.get("provider") or attachment.get("destination") or "")
    return f"{kind} → {target}" if target else kind


def render_answer_html(doc_or_payload: AnswerDocument | dict[str, Any] | str) -> str:
    """Render an :class:`AnswerDocument` as dark self-contained HTML with MathML."""
    doc = parse_answer_payload(doc_or_payload)

    title_html = html.escape(doc.title or "Answer")
    provider_html = (
        f'<span class="pill provider">{html.escape(doc.provider)}</span>' if doc.provider else ""
    )
    att_text = _attachment_label(doc.attachment)
    att_html = f'<span class="pill attachment">{html.escape(att_text)}</span>' if att_text else ""
    question_html = f'<div class="question">{html.escape(doc.question)}</div>' if doc.question else ""
    short_html = (
        f'<div class="short-answer">{html.escape(doc.short_answer)}</div>' if doc.short_answer else ""
    )

    items_html = ""
    if doc.items:
        rows: list[str] = []
        for it in doc.items:
            rows.append(
                "<tr>"
                f'<td class="col-idx">{int(it.index)}</td>'
                f'<td class="col-name">{html.escape(it.name)}</td>'
                f'<td class="col-size">{html.escape(it.size)}</td>'
                "</tr>"
            )
        items_html = (
            '<section class="card">'
            '<table class="file-table">'
            "<thead><tr><th>#</th><th>Name</th><th>Size</th></tr></thead>"
            "<tbody>" + "".join(rows) + "</tbody>"
            "</table>"
            "</section>"
        )

    prose_html = ""
    if doc.prose:
        paras = [p.strip() for p in re.split(r"\n{2,}", doc.prose) if p.strip()]
        inner = "".join(
            f"<p>{html.escape(p).replace(chr(10), '<br>')}</p>" for p in paras
        )
        prose_html = f'<section class="card prose">{inner}</section>'

    eq_html = ""
    if doc.equations:
        blocks: list[str] = []
        for eq in doc.equations:
            lbl = f'<div class="eq-label">{html.escape(eq.label)}</div>' if eq.label else ""
            mathml = latex_to_mathml(eq.latex, display=eq.display)
            cls = "eq-block eq-display" if eq.display else "eq-block eq-inline"
            blocks.append(f'<div class="{cls}">{lbl}<div class="eq-scroll">{mathml}</div></div>')
        eq_html = f'<section class="card equations">{"".join(blocks)}</section>'

    note_html = f'<footer class="note">{html.escape(doc.note)}</footer>' if doc.note else ""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title_html}</title>
<style>
  :root {{
    color-scheme: dark;
    --bg: #0A0A0D;
    --surface: #14151B;
    --chip: #1A1C24;
    --border: #262834;
    --text: #F4F6FA;
    --muted: #94A3B8;
    --accent: #38BDF8;
    --banner: #141B26;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 24px;
    background: var(--bg);
    color: var(--text);
    font: 15px/1.6 "Segoe UI Variable Text", "Segoe UI", "Cambria Math", system-ui, sans-serif;
  }}
  .wrap {{ max-width: 780px; margin: 0 auto; }}
  header {{ display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-bottom: 12px; }}
  h1 {{ margin: 0; font-size: 20px; font-weight: 600; }}
  .pill {{
    font-size: 12px;
    padding: 3px 10px;
    border-radius: 999px;
    border: 1px solid var(--border);
    color: var(--muted);
    background: var(--surface);
  }}
  .pill.attachment {{ color: #8ec5ff; border-color: #2f4d73; background: #142235; }}
  .question {{ color: var(--muted); margin: 0 0 12px; font-size: 14px; }}
  .short-answer {{
    background: var(--banner);
    border: 1px solid #2e4a6d;
    border-left: 3px solid var(--accent);
    border-radius: 8px;
    padding: 10px 14px;
    margin-bottom: 14px;
    font-weight: 600;
  }}
  .card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px;
    margin-bottom: 14px;
  }}
  .file-table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
  .file-table th, .file-table td {{ padding: 8px 10px; text-align: left; border-bottom: 1px solid var(--border); }}
  .file-table th {{ color: var(--muted); font-weight: 600; font-size: 12px; text-transform: uppercase; letter-spacing: 0.04em; }}
  .file-table tbody tr:last-child td {{ border-bottom: none; }}
  .col-idx {{ width: 42px; color: var(--muted); }}
  .col-size {{ width: 96px; color: var(--muted); text-align: right; white-space: nowrap; }}
  .prose p {{ margin: 0 0 10px; }}
  .prose p:last-child {{ margin-bottom: 0; }}
  .eq-block {{ margin: 10px 0; }}
  .eq-label {{ font-size: 12px; color: var(--muted); margin-bottom: 4px; }}
  .eq-scroll {{
    overflow-x: auto;
    padding: 10px 12px;
    border-radius: 8px;
    background: #10141c;
    border: 1px solid var(--border);
    font-family: "Cambria Math", "STIX Two Math", "Segoe UI Symbol", serif;
    font-size: 18px;
  }}
  math {{ color: var(--text); }}
  .eq-boxed {{
    display: inline-block;
    padding: 4px 10px;
    border: 1.5px solid var(--accent);
    border-radius: 6px;
  }}
  .note {{ margin-top: 10px; color: var(--muted); font-size: 12.5px; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>{title_html}</h1>
    {provider_html}
    {att_html}
  </header>
  {question_html}
  {short_html}
  {items_html}
  {prose_html}
  {eq_html}
  {note_html}
</div>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# WinCmdPipeServer Named Pipe Client & Default Callbacks
# ---------------------------------------------------------------------------

def _configure_pipe_kernel32() -> Any:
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


def send_daemon_cmd(
    payload: dict[str, Any],
    *,
    pipe_name: Optional[str] = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Send one newline-delimited JSON command to ``WinCmdPipeServer`` and return reply."""
    if sys.platform != "win32":
        raise RuntimeError("Windows Named Pipes require win32.")

    target_pipe = (pipe_name or os.environ.get("GIDEON_CMD_PIPE", "").strip() or DEFAULT_CMD_PIPE)
    timeout = max(0.1, float(timeout_s))
    deadline = time.monotonic() + timeout

    k32 = _configure_pipe_kernel32()
    invalid_handle = ctypes.c_void_p(-1).value
    handle = None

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
            raise RuntimeError(f"GIDEON daemon is not running (pipe {target_pipe} unavailable).")
        if err == _ERROR_PIPE_BUSY:
            remaining_ms = (deadline - time.monotonic()) * 1000.0
            if remaining_ms <= 0.0:
                raise RuntimeError(f"GIDEON command pipe {target_pipe} is busy.")
            wait_ms = int(min(500.0, max(1.0, remaining_ms)))
            if not k32.WaitNamedPipeW(target_pipe, wait_ms):
                raise RuntimeError(f"GIDEON command pipe {target_pipe} is busy.")
            continue
        raise RuntimeError(f"Failed to open pipe {target_pipe} (WinError {err}).")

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
            raise RuntimeError(f"Failed writing to pipe {target_pipe} (WinError {err}).")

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
                raise RuntimeError(f"Pipe {target_pipe} disconnected before reply (WinError {err}).")

            if avail.value > 0:
                to_read = min(4096, int(avail.value))
                read_ok = k32.ReadFile(handle, chunk, to_read, ctypes.byref(bytes_read), None)
                if not read_ok:
                    err = ctypes.get_last_error()
                    if err == _ERROR_BROKEN_PIPE and buf:
                        break
                    raise RuntimeError(f"Pipe read error on {target_pipe} (WinError {err}).")
                if bytes_read.value > 0:
                    buf.extend(chunk.raw[: bytes_read.value])
                    if b"\n" in buf:
                        break
                continue

            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out after {timeout:.1f}s waiting for GIDEON reply.")
            time.sleep(0.005)

        line = bytes(buf).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
        if not line:
            raise RuntimeError("Received empty response from GIDEON command pipe.")
        resp = json.loads(line)
        if not isinstance(resp, dict):
            raise RuntimeError("Unexpected non-object JSON response from GIDEON.")
        return resp
    finally:
        k32.CloseHandle(handle)


def _has_active_circle_attachment(doc: AnswerDocument) -> bool:
    """Return True when ``doc`` carries an active, non-expired circle attachment."""
    if str(doc.status or "").strip().lower() == "crop_expired":
        return False
    now = time.time()
    doc_exp = _safe_float(doc.expires_at, default=0.0)
    if doc_exp > 0.0 and now > doc_exp:
        return False
    att = doc.attachment
    if not isinstance(att, dict) or not att:
        return False
    if att.get("active") is False or att.get("expired") is True:
        return False
    att_exp = _safe_float(att.get("expires_at"), default=0.0)
    if att_exp > 0.0 and now > att_exp:
        return False
    return True


def create_default_pipe_callbacks(
    send_fn: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
    *,
    pipe_name: Optional[str] = None,
    on_followup_result: Optional[Callable[[dict[str, Any]], None]] = None,
) -> dict[str, Callable[..., None]]:
    """Build non-blocking daemon pipe callbacks for :class:`AnswerViewApp`.

    All commands dispatch on background daemon threads so the Tk event loop is
    never blocked. Pass ``send_fn`` to inject a fake transport in unit tests.
    """
    sender: Callable[[dict[str, Any]], dict[str, Any]]
    if send_fn is not None:
        sender = send_fn
    else:
        sender = lambda payload: send_daemon_cmd(payload, pipe_name=pipe_name)  # noqa: E731

    def _on_submit_followup(question: str) -> None:
        clean_q = str(question or "").strip()
        if not clean_q:
            return

        def _worker() -> None:
            try:
                resp = sender({"cmd": "circle_followup", "question": clean_q})
            except Exception as exc:
                resp = {"ok": False, "status": "error", "error": str(exc)}
            if not isinstance(resp, dict):
                resp = {"ok": False, "status": "error", "error": "Invalid daemon response."}
            if on_followup_result is not None:
                try:
                    on_followup_result(resp)
                except Exception:
                    pass

        threading.Thread(
            target=_worker,
            name="answer-view-followup",
            daemon=True,
        ).start()

    def _on_stop() -> None:
        def _worker() -> None:
            try:
                sender({"cmd": "circle_cancel"})
            except Exception:
                pass

        threading.Thread(
            target=_worker,
            name="answer-view-cancel",
            daemon=True,
        ).start()

    def _on_dismiss() -> None:
        def _worker() -> None:
            try:
                sender({"cmd": "circle_dismiss"})
            except Exception:
                pass

        t = threading.Thread(
            target=_worker,
            name="answer-view-dismiss",
            daemon=True,
        )
        _PENDING_DISMISS_THREADS[:] = [th for th in _PENDING_DISMISS_THREADS if th.is_alive()]
        _PENDING_DISMISS_THREADS.append(t)
        t.start()

    return {
        "on_submit_followup": _on_submit_followup,
        "on_stop": _on_stop,
        "on_dismiss": _on_dismiss,
    }


# ---------------------------------------------------------------------------
# Persistent Scrollable Dark-Mode Tkinter Viewer
# ---------------------------------------------------------------------------

def _apply_win11_dwm_style(root: Any) -> None:
    """Best-effort Win11 DWM dark mode, rounded corners, and subtle border."""
    if sys.platform != "win32":
        return
    try:
        root.update_idletasks()
        hwnd = int(root.winfo_id())
        if hwnd <= 0:
            return
        user32 = ctypes.windll.user32
        parent = int(user32.GetParent(hwnd) or 0)
        target_hwnd = parent if parent > 0 else hwnd
        dwmapi = ctypes.windll.dwmapi
        dwmapi.DwmSetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20
        dark = ctypes.c_int(1)
        dwmapi.DwmSetWindowAttribute(target_hwnd, 20, ctypes.byref(dark), ctypes.sizeof(dark))
        # DWMWA_WINDOW_CORNER_PREFERENCE = 33 -> DWMWCP_ROUND = 2
        round_pref = ctypes.c_int(2)
        dwmapi.DwmSetWindowAttribute(target_hwnd, 33, ctypes.byref(round_pref), ctypes.sizeof(round_pref))
        # DWMWA_BORDER_COLOR = 34 -> COLORREF 0x00BBGGRR for #262834 => 0x00342826
        border_color = ctypes.c_int(0x00342826)
        dwmapi.DwmSetWindowAttribute(target_hwnd, 34, ctypes.byref(border_color), ctypes.sizeof(border_color))
    except Exception:
        pass


def _short_crop_pill(attachment: Optional[dict[str, Any]]) -> str:
    """Return compact pill text (e.g., ``1 crop``) for the question chip."""
    if not isinstance(attachment, dict) or not attachment:
        return ""
    explicit = _safe_str(attachment.get("label"))
    if explicit:
        low = explicit.lower()
        if "1 crop" in low:
            return "1 crop"
        return explicit[:22]
    return "1 crop"


def _get_work_area() -> Optional[tuple[int, int, int, int]]:
    """Return ``(left, top, right, bottom)`` of primary Windows monitor work area."""
    if sys.platform != "win32":
        return None
    try:
        class _RECT(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_long),
                ("top", ctypes.c_long),
                ("right", ctypes.c_long),
                ("bottom", ctypes.c_long),
            ]

        rect = _RECT()
        # SPI_GETWORKAREA = 0x0030
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            if rect.right > rect.left and rect.bottom > rect.top:
                return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        pass
    return None


class AnswerViewApp:
    """Frameless obsidian popover Tkinter viewer synced with ``answer_view.json``."""

    BG = "#0A0A0D"
    SURFACE = "#14151B"
    CHIP = "#1A1C24"
    BORDER = "#262834"
    TEXT = "#F4F6FA"
    MUTED = "#94A3B8"
    ACCENT = "#38BDF8"
    BANNER = "#141B26"
    QUESTION_BG = "#161820"
    EQ_BG = "#0F1016"

    DEFAULT_WIDTH = 460
    DEFAULT_HEIGHT = 540

    def __init__(
        self,
        doc: Optional[AnswerDocument] = None,
        *,
        state_path: Optional[Path] = None,
        poll_state_ms: int = 400,
        on_submit_followup: Optional[Callable[[str], None]] = None,
        on_stop: Optional[Callable[[], None]] = None,
        on_dismiss: Optional[Callable[[], None]] = None,
    ) -> None:
        import tkinter as tk
        from tkinter import ttk

        self._tk = tk
        self._ttk = ttk
        self.state_path = resolve_answer_state_path(state_path)
        self.poll_state_ms = max(0, int(poll_state_ms))
        self.on_submit_followup = on_submit_followup
        self.on_stop = on_stop
        self.on_dismiss = on_dismiss
        self._last_mtime: float = -1.0
        self._topmost_after_id: Any = None
        self._dismiss_called: bool = False
        self._circle_controls_shown: bool = False
        self._drag_offset: tuple[int, int] = (0, 0)
        self._font_family: str = "Segoe UI Variable Text"
        self.followup_entry: Any = None
        self.ask_btn: Any = None
        self.stop_btn: Any = None
        self.close_btn: Any = None
        self._doc: AnswerDocument = doc or read_answer_state(path=self.state_path) or AnswerDocument(title="GIDEON Answer")

        self.root = tk.Tk()
        self.root.title("GIDEON — Answer View")
        try:
            self.root.overrideredirect(True)
        except Exception:
            pass
        self._position_popover()
        self.root.minsize(380, 280)
        self.root.configure(bg=self.BORDER)
        self.root.attributes("-topmost", False)
        self.root.bind("<Escape>", lambda _e: self.dismiss())
        self.root.protocol("WM_DELETE_WINDOW", self.dismiss)

        self._build_ui()
        _apply_win11_dwm_style(self.root)
        self.update_document(self._doc)
        self.bring_to_front()
        if self.poll_state_ms > 0:
            self._schedule_poll()

    def _position_popover(self) -> None:
        w, h = self.DEFAULT_WIDTH, self.DEFAULT_HEIGHT
        work = _get_work_area()
        if work is not None:
            left, top, right, bottom = work
            x = max(left + 16, right - w - 28)
            y = max(top + 16, min(top + 48, bottom - h - 24))
            self.root.geometry(f"{w}x{h}+{x}+{y}")
            return
        try:
            sw = int(self.root.winfo_screenwidth())
            sh = int(self.root.winfo_screenheight())
            x = max(16, sw - w - 28)
            y = max(16, min(48, sh - h - 48))
            self.root.geometry(f"{w}x{h}+{x}+{y}")
        except Exception:
            self.root.geometry(f"{w}x{h}")

    def _font(self, size: int, weight: str = "") -> tuple[Any, ...]:
        if weight:
            return (self._font_family, size, weight)
        return (self._font_family, size)

    def _start_drag(self, event: Any) -> None:
        try:
            self._drag_offset = (
                int(event.x_root) - int(self.root.winfo_x()),
                int(event.y_root) - int(self.root.winfo_y()),
            )
        except Exception:
            self._drag_offset = (0, 0)

    def _on_drag(self, event: Any) -> None:
        try:
            dx, dy = self._drag_offset
            nx = int(event.x_root) - dx
            ny = int(event.y_root) - dy
            self.root.geometry(f"+{nx}+{ny}")
        except Exception:
            pass

    def _build_ui(self) -> None:
        tk = self._tk
        # Outer 1px obsidian border shell
        self.shell_frame = tk.Frame(self.root, bg=self.BG, highlightthickness=0, bd=0)
        self.shell_frame.pack(fill="both", expand=True, padx=1, pady=1)

        # Frameless draggable top bar: luminous orb | title | stop | close
        self.header_frame = tk.Frame(self.shell_frame, bg=self.BG, padx=16, pady=12)
        self.header_frame.pack(fill="x")
        self.header_frame.bind("<ButtonPress-1>", self._start_drag)
        self.header_frame.bind("<B1-Motion>", self._on_drag)

        orb = tk.Canvas(
            self.header_frame,
            width=22,
            height=22,
            bg=self.BG,
            highlightthickness=0,
            bd=0,
        )
        orb.pack(side="left", padx=(0, 10))
        if hasattr(orb, "create_oval"):
            orb.create_oval(1, 1, 21, 21, fill="#0D223A", outline="#1E4E79", width=1)
            orb.create_oval(4, 4, 18, 18, fill="#1D6FA5", outline="")
            orb.create_oval(6, 5, 13, 12, fill=self.ACCENT, outline="")
            orb.create_oval(8, 6, 11, 9, fill="#E0F2FE", outline="")
        orb.bind("<ButtonPress-1>", self._start_drag)
        orb.bind("<B1-Motion>", self._on_drag)
        self.orb_canvas = orb

        self.title_lbl = tk.Label(
            self.header_frame,
            text="",
            bg=self.BG,
            fg=self.TEXT,
            font=self._font(11, "bold"),
            anchor="w",
        )
        self.title_lbl.pack(side="left", fill="x", expand=True)
        self.title_lbl.bind("<ButtonPress-1>", self._start_drag)
        self.title_lbl.bind("<B1-Motion>", self._on_drag)

        self.badge_lbl = tk.Label(
            self.header_frame,
            text="",
            bg=self.CHIP,
            fg=self.MUTED,
            font=self._font(8),
            padx=7,
            pady=2,
        )

        # Header action controls (right side): sleek Stop square & Close ×
        self.close_btn = tk.Button(
            self.header_frame,
            text="×",
            command=self.dismiss,
            bg=self.BG,
            fg=self.MUTED,
            activebackground=self.CHIP,
            activeforeground=self.TEXT,
            relief="flat",
            bd=0,
            font=self._font(13),
            padx=6,
            pady=0,
            cursor="hand2",
        )
        self.close_btn.pack(side="right", padx=(4, 0))

        if self.on_stop is not None:
            self.stop_btn = tk.Button(
                self.header_frame,
                text="■",
                command=self.on_stop,
                bg=self.CHIP,
                fg=self.TEXT,
                activebackground=self.BORDER,
                activeforeground=self.TEXT,
                disabledforeground="#475569",
                relief="flat",
                bd=0,
                font=self._font(8),
                padx=7,
                pady=4,
                cursor="hand2",
            )
            self.stop_btn.pack(side="right", padx=(6, 2))

        # Scrollable content area (mouse-wheel scrolling — zero classic grey scrollbar!)
        body_outer = tk.Frame(self.shell_frame, bg=self.BG)
        body_outer.pack(fill="both", expand=True, padx=18, pady=(0, 8))

        self.canvas = tk.Canvas(body_outer, bg=self.BG, highlightthickness=0, bd=0)
        self.scrollbar = None
        self.content_frame = tk.Frame(self.canvas, bg=self.BG)
        self.content_frame.bind(
            "<Configure>",
            lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")),
        )
        self._canvas_win = self.canvas.create_window((0, 0), window=self.content_frame, anchor="nw")
        self.canvas.bind(
            "<Configure>",
            lambda e: self.canvas.itemconfigure(self._canvas_win, width=e.width),
        )
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.bind_all(
            "<MouseWheel>",
            lambda e: self.canvas.yview_scroll(int(-1 * (e.delta / 120)), "units"),
        )

        # Pinned footer container separated by a crisp 1px border hairline
        self.footer_container = tk.Frame(self.shell_frame, bg=self.BG)
        self.footer_container.pack(fill="x", side="bottom")

        tk.Frame(self.footer_container, bg=self.BORDER, height=1).pack(fill="x")

        self.status_lbl = tk.Label(
            self.footer_container,
            text="",
            bg="#261D12",
            fg="#F6C86E",
            font=self._font(9),
            anchor="w",
            justify="left",
            wraplength=420,
            padx=16,
            pady=6,
        )

        footer = tk.Frame(self.footer_container, bg=self.BG, padx=16, pady=10)
        footer.pack(fill="x")
        self.footer = footer

        # Action pill row: "↗ Open answer" + subtle "Copy"
        self.btn_right = tk.Frame(footer, bg=self.BG)
        self.btn_right.pack(side="top", fill="x")
        tk.Button(
            self.btn_right,
            text="↗ Open answer",
            command=self.open_full_view,
            bg=self.CHIP,
            fg=self.TEXT,
            activebackground=self.BORDER,
            activeforeground=self.TEXT,
            relief="flat",
            bd=0,
            highlightbackground=self.BORDER,
            highlightthickness=1,
            font=self._font(9),
            padx=11,
            pady=5,
            cursor="hand2",
        ).pack(side="left")
        tk.Button(
            self.btn_right,
            text="Copy",
            command=self.copy_text,
            bg=self.BG,
            fg=self.MUTED,
            activebackground=self.CHIP,
            activeforeground=self.TEXT,
            relief="flat",
            bd=0,
            font=self._font(9),
            padx=9,
            pady=5,
            cursor="hand2",
        ).pack(side="left", padx=(6, 0))

        # Follow-up input row (shown only when a circle attachment is active)
        self.circle_controls_frame = tk.Frame(footer, bg=self.BG)

        if self.on_submit_followup is not None:
            self.followup_var = tk.StringVar()
            tk.Label(
                self.circle_controls_frame,
                text="Ask a follow-up...",
                bg=self.BG,
                fg=self.MUTED,
                font=self._font(8),
                anchor="w",
            ).pack(fill="x", pady=(0, 3))
            input_shell = tk.Frame(
                self.circle_controls_frame,
                bg=self.SURFACE,
                highlightbackground=self.BORDER,
                highlightthickness=1,
                padx=8,
                pady=3,
            )
            input_shell.pack(fill="x")
            self.followup_entry = tk.Entry(
                input_shell,
                textvariable=self.followup_var,
                bg=self.SURFACE,
                fg=self.TEXT,
                insertbackground=self.ACCENT,
                disabledbackground=self.SURFACE,
                disabledforeground=self.MUTED,
                relief="flat",
                bd=0,
                font=self._font(9),
            )
            self.followup_entry.pack(side="left", fill="x", expand=True, padx=(2, 6), ipady=4)
            self.followup_entry.bind("<Return>", lambda _e: self._submit_followup())
            self.ask_btn = tk.Button(
                input_shell,
                text="Ask",
                command=self._submit_followup,
                bg=self.ACCENT,
                fg="#06101A",
                activebackground="#7DD3FC",
                activeforeground="#06101A",
                disabledforeground="#475569",
                relief="flat",
                bd=0,
                font=self._font(9, "bold"),
                padx=10,
                pady=3,
                cursor="hand2",
            )
            self.ask_btn.pack(side="right")

    def _set_circle_controls_visible(self, visible: bool) -> None:
        if not (self.on_submit_followup is not None or self.on_stop is not None):
            return
        state = "normal" if visible else "disabled"
        if self.followup_entry is not None:
            self.followup_entry.configure(state=state)
        if self.ask_btn is not None:
            self.ask_btn.configure(state=state)
        if self.stop_btn is not None:
            self.stop_btn.configure(state=state, bg=self.CHIP if visible else self.BG)
        if visible:
            if not self._circle_controls_shown:
                self.circle_controls_frame.pack(side="top", fill="x", pady=(10, 0))
                self._circle_controls_shown = True
        else:
            if self._circle_controls_shown:
                self.circle_controls_frame.pack_forget()
                self._circle_controls_shown = False

    def _set_status_message(self, message: str, *, is_error: bool = False) -> None:
        text = str(message or "").strip()
        if not text:
            self.status_lbl.configure(text="")
            self.status_lbl.pack_forget()
            return
        bg = "#2A1418" if is_error else "#261D12"
        fg = "#FCA5A5" if is_error else "#F6C86E"
        self.status_lbl.configure(text=text, bg=bg, fg=fg)
        self.status_lbl.pack(fill="x", before=self.footer)

    def bring_to_front(self, duration_ms: int = 300) -> None:
        """Briefly raise Answer View above other windows without staying pinned."""
        try:
            if self._topmost_after_id is not None:
                try:
                    self.root.after_cancel(self._topmost_after_id)
                except Exception:
                    pass
                self._topmost_after_id = None
            self.root.attributes("-topmost", True)
            self.root.lift()

            def _clear_topmost() -> None:
                self._topmost_after_id = None
                try:
                    self.root.attributes("-topmost", False)
                except Exception:
                    pass

            self._topmost_after_id = self.root.after(max(1, int(duration_ms)), _clear_topmost)
        except Exception:
            pass

    def handle_followup_response(self, resp: dict[str, Any]) -> None:
        """Marshal a daemon follow-up response onto the Tk thread and update status UI."""
        if not isinstance(resp, dict):
            return
        try:
            self.root.after(0, lambda: self._apply_followup_response(resp))
        except Exception:
            pass

    def _apply_followup_response(self, resp: dict[str, Any]) -> None:
        status = str(resp.get("status") or "").strip().lower()
        ok = bool(resp.get("ok", status in {"ok", "fallback_text"}))
        res_obj = resp.get("result") if isinstance(resp.get("result"), dict) else {}
        if status == "crop_expired":
            msg = str(
                resp.get("error")
                or res_obj.get("short_answer")
                or resp.get("reply")
                or "Selection expired. Please circle a new region."
            ).strip()
            self._set_circle_controls_visible(False)
            self._set_status_message(msg, is_error=False)
            return
        if not ok:
            msg = str(
                resp.get("error")
                or res_obj.get("short_answer")
                or resp.get("reply")
                or status
                or "Follow-up request failed."
            ).strip()
            self._set_status_message(msg, is_error=True)
            return
        self._set_status_message("")

    def update_document(self, doc: AnswerDocument | dict[str, Any] | str) -> None:
        tk = self._tk
        self._doc = parse_answer_payload(doc)
        self.title_lbl.configure(text=self._doc.title or "Answer")

        att_text = _attachment_label(self._doc.attachment)
        pill_text = _short_crop_pill(self._doc.attachment)
        if att_text and not self._doc.question:
            self.badge_lbl.configure(text=pill_text or att_text)
            self.badge_lbl.pack(side="right", padx=(6, 4))
        else:
            self.badge_lbl.pack_forget()

        for child in self.content_frame.winfo_children():
            child.destroy()

        # Top question chip (#161820) with subtle "1 crop" pill when attachment is active
        if self._doc.question:
            q_chip = tk.Frame(
                self.content_frame,
                bg=self.QUESTION_BG,
                highlightbackground=self.BORDER,
                highlightthickness=1,
                padx=14,
                pady=10,
            )
            q_chip.pack(fill="x", pady=(0, 14))
            tk.Label(
                q_chip,
                text=self._doc.question,
                bg=self.QUESTION_BG,
                fg=self.TEXT,
                font=self._font(10),
                wraplength=310 if pill_text else 390,
                justify="left",
                anchor="w",
            ).pack(side="left", fill="x", expand=True)
            if pill_text:
                tk.Label(
                    q_chip,
                    text=pill_text,
                    bg=self.CHIP,
                    fg=self.MUTED,
                    font=self._font(8),
                    padx=8,
                    pady=2,
                ).pack(side="right", padx=(8, 0))

        # Short answer highlight with thin accent bar
        if self._doc.short_answer:
            banner = tk.Frame(
                self.content_frame,
                bg=self.BANNER,
                highlightbackground="#1F344D",
                highlightthickness=1,
            )
            banner.pack(fill="x", pady=(0, 12))
            tk.Frame(banner, bg=self.ACCENT, width=3).pack(side="left", fill="y")
            tk.Label(
                banner,
                text=self._doc.short_answer,
                bg=self.BANNER,
                fg=self.TEXT,
                font=self._font(10, "bold"),
                wraplength=390,
                justify="left",
                anchor="w",
                padx=12,
                pady=9,
            ).pack(side="left", fill="x", expand=True)

        # Clean numbered file rows (# | Name | Size) with subtle horizontal dividers
        if self._doc.items:
            tbl = tk.Frame(
                self.content_frame,
                bg=self.SURFACE,
                highlightbackground=self.BORDER,
                highlightthickness=1,
                padx=10,
                pady=6,
            )
            tbl.pack(fill="x", pady=(0, 12))
            hdr = tk.Frame(tbl, bg=self.SURFACE)
            hdr.pack(fill="x", pady=(2, 4))
            tk.Label(hdr, text="#", bg=self.SURFACE, fg=self.MUTED, font=self._font(8, "bold"), width=3, anchor="w").pack(side="left", padx=(2, 4))
            tk.Label(hdr, text="NAME", bg=self.SURFACE, fg=self.MUTED, font=self._font(8, "bold"), anchor="w").pack(side="left", fill="x", expand=True)
            tk.Label(hdr, text="SIZE", bg=self.SURFACE, fg=self.MUTED, font=self._font(8, "bold"), width=8, anchor="e").pack(side="right", padx=(4, 2))
            for idx_pos, item in enumerate(self._doc.items):
                tk.Frame(tbl, bg=self.BORDER, height=1).pack(fill="x")
                row = tk.Frame(tbl, bg=self.SURFACE)
                row.pack(fill="x", pady=5)
                tk.Label(row, text=str(item.index), bg=self.SURFACE, fg=self.MUTED, font=self._font(9), width=3, anchor="w").pack(side="left", padx=(2, 4))
                tk.Label(row, text=item.name, bg=self.SURFACE, fg=self.TEXT, font=self._font(9), anchor="w", justify="left", wraplength=280).pack(side="left", fill="x", expand=True)
                tk.Label(row, text=item.size, bg=self.SURFACE, fg=self.MUTED, font=self._font(9), width=8, anchor="e").pack(side="right", padx=(4, 2))

        # Clean scrollable body prose directly on pure obsidian ground
        if self._doc.prose:
            tk.Label(
                self.content_frame,
                text=self._doc.prose,
                bg=self.BG,
                fg=self.TEXT,
                font=self._font(10),
                wraplength=416,
                justify="left",
                anchor="w",
            ).pack(fill="x", pady=(0, 12))

        # Crisp Cambria Math equation blocks
        if self._doc.equations:
            for eq in self._doc.equations:
                if eq.label:
                    tk.Label(
                        self.content_frame,
                        text=eq.label,
                        bg=self.BG,
                        fg=self.MUTED,
                        font=self._font(8),
                        anchor="w",
                    ).pack(fill="x", pady=(2, 3))
                eq_box = tk.Frame(
                    self.content_frame,
                    bg=self.EQ_BG,
                    highlightbackground=self.BORDER,
                    highlightthickness=1,
                    padx=12,
                    pady=10,
                )
                eq_box.pack(fill="x", pady=(0, 10))
                tk.Label(
                    eq_box,
                    text=format_latex_unicode(eq.latex),
                    bg=self.EQ_BG,
                    fg=self.TEXT,
                    font=("Cambria Math", 12),
                    anchor="w",
                    justify="left",
                    wraplength=390,
                ).pack(fill="x")

        if self._doc.note:
            tk.Label(
                self.content_frame,
                text=self._doc.note,
                bg=self.BG,
                fg=self.MUTED,
                font=self._font(8),
                wraplength=416,
                justify="left",
                anchor="w",
            ).pack(fill="x", pady=(2, 4))

        self.canvas.yview_moveto(0.0)
        self._set_circle_controls_visible(_has_active_circle_attachment(self._doc))
        if _has_active_circle_attachment(self._doc):
            self._set_status_message("")

    def copy_text(self) -> None:
        parts = [self._doc.title]
        if self._doc.short_answer:
            parts.append(self._doc.short_answer)
        for item in self._doc.items:
            parts.append(f"{item.index}. {item.name}" + (f" ({item.size})" if item.size else ""))
        if self._doc.prose:
            parts.append(self._doc.prose)
        for eq in self._doc.equations:
            parts.append(format_latex_unicode(eq.latex))
        if self._doc.note:
            parts.append(self._doc.note)
        self.root.clipboard_clear()
        self.root.clipboard_append("\n".join(parts))

    def open_full_view(self) -> Path:
        out_path = self.state_path.parent / f"{self._doc.answer_id}.html"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(render_answer_html(self._doc), encoding="utf-8")
        webbrowser.open(out_path.as_uri())
        return out_path

    def _submit_followup(self) -> None:
        if self.on_submit_followup is None:
            return
        text = self.followup_var.get().strip()
        if not text:
            return
        self.followup_var.set("")
        self.on_submit_followup(text)

    def _schedule_poll(self) -> None:
        try:
            self.root.after(self.poll_state_ms, self._poll_state)
        except Exception:
            pass

    def _poll_state(self) -> None:
        try:
            if self.state_path.is_file():
                mtime = self.state_path.stat().st_mtime
                if mtime > self._last_mtime:
                    self._last_mtime = mtime
                    doc = read_answer_state(path=self.state_path)
                    if doc is not None:
                        self.update_document(doc)
                        self.bring_to_front()
        except Exception:
            pass
        if self.poll_state_ms > 0:
            self._schedule_poll()

    def dismiss(self) -> None:
        if not self._dismiss_called:
            self._dismiss_called = True
            if self.on_dismiss is not None:
                try:
                    self.on_dismiss()
                except Exception:
                    pass
        self.close()

    def close(self) -> None:
        if self._topmost_after_id is not None:
            try:
                self.root.after_cancel(self._topmost_after_id)
            except Exception:
                pass
            self._topmost_after_id = None
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> None:
        self.root.mainloop()


if __name__ == "__main__":
    _app_holder: list[Optional[AnswerViewApp]] = [None]

    def _on_followup_result(resp: dict[str, Any]) -> None:
        _app = _app_holder[0]
        if _app is not None:
            _app.handle_followup_response(resp)

    _callbacks = create_default_pipe_callbacks(on_followup_result=_on_followup_result)
    _app = AnswerViewApp(**_callbacks)
    _app_holder[0] = _app
    _app.run()
    for _t in list(_PENDING_DISMISS_THREADS):
        if _t.is_alive():
            _t.join(timeout=0.5)
