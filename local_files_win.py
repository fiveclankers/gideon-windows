#!/usr/bin/env python3
"""Shared Windows local file discovery, working-memory context, and opener.

Addresses Astra UX Audit H01, H07, H08:
1. ``SessionObjectContext``: thread-safe shared working memory for the current
   GIDEON session (``last_selected_file``, ``last_opened_file``,
   ``last_sent_file``, ``last_pulled_file``, ``last_file_results``,
   WhatsApp context, focused window, active Codex job) with strict
   recency-based pronoun resolution (``"it"`` / ``"that"`` / ``"second one"``)
   so a newly discovered local file always beats a stale pulled phone file.
2. Multi-representation local file discovery (``find_local_files``,
   ``list_recent_files``, ``resolve_local_file``):
   - Win32 ``SHGetKnownFolderPath`` resolution (with ``Path.home()`` test-safe
     fallback) for Downloads, Desktop, Documents, Pictures.
   - Filters out partial downloads (``.crdownload``, ``.part``, ``.tmp``,
     ``.partial``, ``~$``), 0-byte files, directories, and OneDrive/cloud
     reparse placeholders.
   - Computes Downloads arrival/recency timestamp via ``max(st_ctime, st_mtime)``
     so files downloaded today with older preserved mtimes still rank new.
   - Multi-representation matching (case-folded, punctuation-split, compact
     alphanumeric, acronym/initial expansion, singular/plural, spoken
     number/unit normalization, and phonetic/edit-distance similarity).
   - Preserves explicit folder, file-type/extension, supplier/entity, and
     calendar-date constraints during ranking.
3. First-class file/folder opener (``open_local_file``): opens validated
   documents/media via ``os.startfile``, reveals files via ``explorer.exe
   /select,<path>``, opens known folders directly, and blocks executables/scripts.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
import importlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from typing import Any, Optional
import unicodedata
import uuid

import win_tools

# ---------------------------------------------------------------------------
# Constants & Extension Classification
# ---------------------------------------------------------------------------

PARTIAL_DOWNLOAD_SUFFIXES = frozenset(
    {
        ".tmp",
        ".crdownload",
        ".part",
        ".partial",
        ".download",
        ".opdownload",
        ".!ut",
        ".bc!",
    }
)

_IGNORED_FILENAMES = frozenset({"desktop.ini", "thumbs.db", ".ds_store"})

DEFAULT_DISPLAYED_LIST_TTL_S = 1800.0
DOWNLOAD_TIMESTAMP_CAVEAT = (
    "File dates use local filesystem timestamps (ctime/mtime), which can differ "
    "from browser download history if files were copied, moved, or re-saved."
)
_READABLE_TEXT_EXTS = frozenset(
    {
        ".txt",
        ".md",
        ".markdown",
        ".csv",
        ".json",
        ".yaml",
        ".yml",
        ".log",
        ".py",
        ".js",
        ".ts",
        ".tsx",
        ".jsx",
        ".html",
        ".htm",
        ".xml",
        ".ini",
        ".cfg",
        ".toml",
        ".rst",
        ".tex",
        ".sql",
        ".sh",
        ".ps1",
        ".bat",
    }
)

_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})
_MEDIA_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic", ".bmp"})
_VIDEO_EXTS = frozenset({".mp4", ".mkv", ".mov", ".webm", ".avi"})
_ARCHIVE_EXTS = frozenset({".zip", ".7z", ".rar", ".tar", ".gz"})
_AUDIO_EXTS = frozenset({".mp3", ".flac", ".wav", ".m4a", ".ogg", ".opus"})
_WORD_EXTS = frozenset({".doc", ".docx", ".rtf", ".odt"})
_SHEET_EXTS = frozenset({".xls", ".xlsx", ".csv", ".ods"})
_SLIDE_EXTS = frozenset({".ppt", ".pptx", ".odp"})
_DOC_EXTS = frozenset(
    {".pdf", ".docx", ".doc", ".txt", ".md", ".xlsx", ".xls", ".pptx", ".ppt", ".csv", ".rtf"}
)

_BLOCKED_EXECUTABLE_EXTS = frozenset(
    {
        ".exe",
        ".bat",
        ".cmd",
        ".ps1",
        ".psm1",
        ".psd1",
        ".vbs",
        ".vbe",
        ".js",
        ".jse",
        ".wsf",
        ".wsh",
        ".msi",
        ".msp",
        ".msix",
        ".scr",
        ".com",
        ".pif",
        ".lnk",
        ".hta",
        ".reg",
        ".cpl",
        ".dll",
        ".sys",
        ".url",
        ".scf",
        ".application",
        ".appref-ms",
        ".jar",
        ".msc",
        ".chm",
        ".msixbundle",
    }
)

# Windows file attribute flags for cloud / OneDrive online-only placeholders
_FILE_ATTRIBUTE_OFFLINE = 0x00001000
_FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x00040000
_FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x00400000
_CLOUD_PLACEHOLDER_MASK = (
    _FILE_ATTRIBUTE_OFFLINE | _FILE_ATTRIBUTE_RECALL_ON_OPEN | _FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
)

_KNOWN_FOLDER_GUIDS = {
    "downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
    "desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
    "documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "pictures": "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
}

_KNOWN_FOLDER_SUBDIRS = {
    "downloads": "Downloads",
    "desktop": "Desktop",
    "documents": "Documents",
    "pictures": "Pictures",
}

_FOLDER_ALIASES: dict[str, str] = {
    "download": "downloads",
    "downloads": "downloads",
    "my downloads": "downloads",
    "downloads folder": "downloads",
    "dl": "downloads",
    "desktop": "desktop",
    "my desktop": "desktop",
    "desktop folder": "desktop",
    "document": "documents",
    "documents": "documents",
    "my documents": "documents",
    "documents folder": "documents",
    "docs": "documents",
    "picture": "pictures",
    "pictures": "pictures",
    "my pictures": "pictures",
    "pictures folder": "pictures",
    "screenshot": "screenshots",
    "screenshots": "screenshots",
}

_SPOKEN_NUMBERS: dict[str, str] = {
    "zero": "0",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
    "ten": "10",
    "eleven": "11",
    "twelve": "12",
    "thirteen": "13",
    "fourteen": "14",
    "fifteen": "15",
    "sixteen": "16",
    "seventeen": "17",
    "eighteen": "18",
    "nineteen": "19",
    "twenty": "20",
}

_SPOKEN_UNITS: dict[str, str] = {
    "inch": "in",
    "inches": "in",
    "millimeter": "mm",
    "millimeters": "mm",
    "millimetre": "mm",
    "millimetres": "mm",
    "centimeter": "cm",
    "centimeters": "cm",
    "centimetre": "cm",
    "centimetres": "cm",
    "meter": "m",
    "meters": "m",
    "metre": "m",
    "metres": "m",
    "foot": "ft",
    "feet": "ft",
    "kilogram": "kg",
    "kilograms": "kg",
    "gram": "g",
    "grams": "g",
    "liter": "l",
    "liters": "l",
    "litre": "l",
    "litres": "l",
}

_STOP_WORDS = frozenset(
    {
        "the",
        "my",
        "a",
        "an",
        "this",
        "that",
        "find",
        "search",
        "locate",
        "look",
        "get",
        "open",
        "show",
        "reveal",
        "me",
        "for",
        "in",
        "from",
        "on",
        "at",
        "to",
        "of",
        "with",
        "folder",
        "directory",
        "file",
        "files",
        "document",
        "documents",
        "doc",
        "docs",
        "picture",
        "pictures",
        "photo",
        "photos",
        "image",
        "images",
        "pic",
        "pics",
        "video",
        "videos",
        "archive",
        "download",
        "downloads",
        "downloaded",
        "desktop",
        "recent",
        "recently",
        "latest",
        "newest",
        "most",
        "last",
        "just",
        "now",
        "today",
        "yesterday",
        "everything",
        "all",
        "any",
        "please",
        "named",
        "called",
        "where",
        "saved",
        "stored",
        "i",
        "is",
        "it",
        "pdf",
        "pdfs",
        "png",
        "jpg",
        "jpeg",
        "webp",
        "docx",
        "xlsx",
        "pptx",
        "csv",
        "txt",
        "zip",
        "mp3",
        "mp4",
        "apk",
        "older",
        "earlier",
        "previous",
        "what",
        "where",
        "which",
        "who",
        "did",
        "do",
        "does",
        "have",
        "has",
        "had",
        "are",
        "was",
        "were",
        "there",
        "here",
        "any",
        "some",
    }
)

_SOFT_DOC_NOUNS = frozenset(
    {
        "quotation",
        "quotations",
        "quote",
        "quotes",
        "quot",
        "invoice",
        "invoices",
        "inv",
        "bill",
        "bills",
        "receipt",
        "receipts",
        "estimate",
        "estimates",
        "proforma",
    }
)

_BUSINESS_ALIASES: dict[str, str] = {
    "number": "no",
    "num": "no",
    "no": "no",
    "drawing": "drg",
    "dwg": "drg",
    "drg": "drg",
    "quotation": "quote",
    "quot": "quote",
    "quote": "quote",
    "invoice": "inv",
    "inv": "inv",
    "revision": "rev",
    "rev": "rev",
    "letterhead": "lh",
    "lh": "lh",
    "po": "po",
    "updated": "updated",
    "upd": "updated",
}


def _canonicalize_business_tokens(tokens: list[str]) -> list[str]:
    """Collapse multi-word business terms (e.g. 'purchase order' -> 'po') and apply aliases."""
    out: list[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "purchase" and i + 1 < n and tokens[i + 1] in {"order", "orders"}:
            out.append("po")
            i += 2
            continue
        out.append(_BUSINESS_ALIASES.get(tok, tok))
        i += 1
    return out

_ORDINAL_MAP: dict[str, int] = {
    "first": 0,
    "1st": 0,
    "one": 0,
    "second": 1,
    "2nd": 1,
    "two": 1,
    "third": 2,
    "3rd": 2,
    "three": 2,
    "fourth": 3,
    "4th": 3,
    "four": 3,
    "fifth": 4,
    "5th": 4,
    "five": 4,
    "sixth": 5,
    "6th": 5,
    "seventh": 6,
    "7th": 6,
    "eighth": 7,
    "8th": 7,
    "ninth": 8,
    "9th": 8,
    "tenth": 9,
    "10th": 9,
}

_PRONOUN_REF_RE = re.compile(
    r"^(?:it|that|this|that\s+one|this\s+one|the\s+same|same\s+one|same\s+file|"
    r"(?:the|that|this)\s+(?:file|document|doc|pdf|picture|photo|image|pic|screenshot|quotation|invoice|attachment|download))$",
    re.IGNORECASE,
)

_ORDINAL_REF_RE = re.compile(
    r"^(?:the\s+)?(first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|sixth|6th|seventh|7th|eighth|8th|ninth|9th|tenth|10th|last)"
    r"(?:\s+(?:one|file|item|result|doc|document|pdf|picture|image|photo))?$",
    re.IGNORECASE,
)

_PREVIOUS_REF_RE = re.compile(
    r"^(?:the\s+)?(?:one\s+before\s+that|previous\s+(?:one|file|item|result)|before\s+that)$",
    re.IGNORECASE,
)

_COUNT_WORDS: dict[str, int] = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "couple": 2,
}

_MULTI_TRAILING_NOISE_RE = re.compile(
    r"\s+(?:(?:to|on|over\s+to)\s+(?:my\s+)?phone|please|for\s+me|right\s+now|now)$",
    re.IGNORECASE,
)

_MULTI_LEADING_VERB_RE = re.compile(
    r"^(?:please\s+)?(?:send|share|open|show|read|summarize|transfer|get|pick|select)\s+",
    re.IGNORECASE,
)

_MULTI_FIRST_LAST_RE = re.compile(
    r"^(?:the\s+)?(first|top|last|bottom)\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|couple)"
    r"(?:\s+(?:ones?|files?|items?|results?|pdfs?|docs?|documents?|pictures?|images?|photos?|rows?))?$",
    re.IGNORECASE,
)

_MULTI_ITEM_TOKEN = (
    r"(?:the\s+)?(?:rows?|items?|files?|numbers?|#)?\s*"
    r"(\d+|first|1st|one|second|2nd|two|third|3rd|three|fourth|4th|four|fifth|5th|five|"
    r"sixth|6th|six|seventh|7th|seven|eighth|8th|eight|ninth|9th|nine|tenth|10th|ten)"
    r"(?:\s+(?:one|ones|file|item|result|doc|document|pdf|picture|image|photo))?"
)

_MULTI_RANGE_RE = re.compile(
    r"^(?:the\s+)?(?:rows?|items?|files?|numbers?|#)?\s*"
    r"(\d+|first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|sixth|6th|seventh|7th|eighth|8th|ninth|9th|tenth|10th)"
    r"\s*(?:to|through|thru|[-–—])\s*"
    r"(?:the\s+)?(?:rows?|items?|files?|numbers?|#)?\s*"
    r"(\d+|first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|sixth|6th|seventh|7th|eighth|8th|ninth|9th|tenth|10th)"
    r"(?:\s+(?:ones?|files?|items?|results?|pdfs?|docs?|documents?|pictures?|images?|photos?|rows?))?$",
    re.IGNORECASE,
)

_OLDER_MODIFIER_RE = re.compile(r"\b(?:older|earlier|previous)\b", re.IGNORECASE)
_LATEST_MODIFIER_RE = re.compile(
    r"\b(?:latest|last|newest|most\s+recent|recent|just\s+now|just\s+downloaded)\b",
    re.IGNORECASE,
)
_ALL_TODAY_RE = re.compile(
    r"\b(?:everything|all(?:\s+(?:the\s+)?(?:files|downloads|items))?)\b.*\btoday\b"
    r"|\btoday'?s\s+(?:downloads|files|all)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Helpers & Path Validation
# ---------------------------------------------------------------------------

def _norm_path_key(path: Path | str) -> str:
    try:
        return os.path.normcase(str(Path(path).resolve(strict=False)))
    except Exception:
        return os.path.normcase(os.path.abspath(str(path)))


def _is_path_home_patched() -> bool:
    env_home = os.environ.get("USERPROFILE", "").strip()
    if not env_home:
        return False
    try:
        return _norm_path_key(Path.home()) != _norm_path_key(Path(env_home))
    except Exception:
        return False


def _sh_get_known_folder_path(guid_str: str) -> Optional[Path]:
    """Query Win32 SHGetKnownFolderPath for a GUID string."""
    if os.name != "nt":
        return None
    try:
        import uuid

        guid_bytes = uuid.UUID(guid_str).bytes_le
        guid_buf = (ctypes.c_ubyte * 16).from_buffer_copy(guid_bytes)
        p_path = ctypes.c_wchar_p()
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        shell32.SHGetKnownFolderPath.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_wchar_p),
        ]
        shell32.SHGetKnownFolderPath.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None

        hr = shell32.SHGetKnownFolderPath(ctypes.byref(guid_buf), 0, None, ctypes.byref(p_path))
        try:
            if hr == 0 and p_path.value:
                return Path(p_path.value)
        finally:
            if p_path.value:
                ole32.CoTaskMemFree(p_path)
    except Exception:
        return None
    return None


def get_known_folder(name: str) -> Path:
    """Resolve a standard Windows folder using SHGetKnownFolderPath with fallback."""
    key = str(name or "").strip().lower()
    canonical = _FOLDER_ALIASES.get(key, key)
    subdir = _KNOWN_FOLDER_SUBDIRS.get(canonical, "Downloads")
    if not _is_path_home_patched() and canonical in _KNOWN_FOLDER_GUIDS:
        resolved = _sh_get_known_folder_path(_KNOWN_FOLDER_GUIDS[canonical])
        if resolved is not None and resolved.exists():
            return resolved
    return Path.home() / subdir


def get_known_folders() -> dict[str, Path]:
    """Return resolved Paths for Downloads, Desktop, Documents, and Pictures."""
    return {k: get_known_folder(k) for k in ("downloads", "desktop", "documents", "pictures")}


def resolve_known_folder(
    name: str,
    *,
    downloads_dir: Optional[Path] = None,
    desktop_dir: Optional[Path] = None,
    documents_dir: Optional[Path] = None,
    pictures_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Resolve a user folder name or alias to an existing/known Path."""
    cleaned = re.sub(r"^(?:my|the)\s+", "", str(name or "").strip().lower())
    cleaned = re.sub(r"\s+folder$", "", cleaned).strip()
    canonical = _FOLDER_ALIASES.get(cleaned)
    if canonical is None:
        return None
    if canonical == "downloads":
        return Path(downloads_dir) if downloads_dir is not None else get_known_folder("downloads")
    if canonical == "desktop":
        return Path(desktop_dir) if desktop_dir is not None else get_known_folder("desktop")
    if canonical == "documents":
        return Path(documents_dir) if documents_dir is not None else get_known_folder("documents")
    if canonical == "pictures":
        return Path(pictures_dir) if pictures_dir is not None else get_known_folder("pictures")
    if canonical == "screenshots":
        pic = Path(pictures_dir) if pictures_dir is not None else get_known_folder("pictures")
        cand = pic / "Screenshots"
        if cand.is_dir():
            return cand
        onedrive_shots = Path.home() / "OneDrive" / "Pictures" / "Screenshots"
        if onedrive_shots.is_dir():
            return onedrive_shots
        return win_tools.CAPTURES_DIR
    return None


_DENIED_SENSITIVE_FILENAMES = frozenset(
    {
        "creds.json",
        "auth.json",
        "gemini_keys.txt",
        "gideon.env",
        "id_rsa",
        "id_ed25519",
        ".env",
    }
)

_DENIED_HOME_SUBDIRS = (
    (".config", "gideon"),
    (".ssh",),
    (".aws",),
    (".gnupg",),
    (".codex",),
    (".kube",),
)


def is_denied_sensitive_path(path: Path | str) -> bool:
    """Return True if *path* targets a hard-denied secret, credential, or app-state file/dir."""
    try:
        resolved = Path(path).expanduser().resolve(strict=False)
    except Exception:
        return True

    name_cf = resolved.name.casefold()
    if name_cf in _DENIED_SENSITIVE_FILENAMES:
        return True

    # Deny %LOCALAPPDATA%\gideon-win EXCEPT win_tools.CAPTURES_DIR
    local_app_raw = os.environ.get("LOCALAPPDATA", "").strip()
    local_app = Path(local_app_raw).expanduser() if local_app_raw else (Path.home() / "AppData" / "Local")
    try:
        gideon_state_root = (local_app / "gideon-win").resolve(strict=False)
        captures_root = Path(win_tools.CAPTURES_DIR).expanduser().resolve(strict=False)
        if resolved.is_relative_to(gideon_state_root) and not resolved.is_relative_to(captures_root):
            return True
    except (OSError, ValueError):
        pass

    # Also deny GIDEON_WA_SESSION_DIR override if set
    wa_sess_env = os.environ.get("GIDEON_WA_SESSION_DIR", "").strip()
    if wa_sess_env:
        try:
            wa_sess_root = Path(wa_sess_env).expanduser().resolve(strict=False)
            if resolved.is_relative_to(wa_sess_root):
                return True
        except (OSError, ValueError):
            pass

    # Deny sensitive dirs under home (~/.config/gideon, ~/.ssh, ~/.aws, ~/.gnupg, ~/.codex, ~/.kube)
    home = Path.home()
    for parts in _DENIED_HOME_SUBDIRS:
        try:
            denied_root = home.joinpath(*parts).resolve(strict=False)
            if resolved.is_relative_to(denied_root):
                return True
        except (OSError, ValueError):
            continue

    # Defense-in-depth: also deny path segments matching whatsapp_session or .config/gideon
    parts_cf = [p.casefold() for p in resolved.parts]
    if "whatsapp_session" in parts_cf:
        return True
    for idx in range(len(parts_cf) - 1):
        if parts_cf[idx] == ".config" and parts_cf[idx + 1] == "gideon":
            return True

    return False


def is_allowed_user_file_path(
    path: Path | str,
    *,
    extra_roots: Optional[list[Path]] = None,
) -> tuple[bool, str]:
    """Check canonical containment against allowed user roots and hard-deny sensitive files."""
    try:
        resolved = Path(path).expanduser().resolve(strict=False)
    except Exception:
        return False, "Invalid file path."

    if is_denied_sensitive_path(resolved):
        return False, f"Access denied to protected or sensitive file '{resolved.name}'."

    allowed_roots: list[Path] = []
    for folder_name in ("downloads", "desktop", "documents", "pictures"):
        try:
            allowed_roots.append(get_known_folder(folder_name).resolve(strict=False))
        except Exception:
            continue
    try:
        allowed_roots.append(Path(win_tools.CAPTURES_DIR).expanduser().resolve(strict=False))
    except Exception:
        pass
    try:
        allowed_roots.append(Path(tempfile.gettempdir()).resolve(strict=False))
    except Exception:
        pass
    if extra_roots:
        for root in extra_roots:
            if root is None:
                continue
            try:
                allowed_roots.append(Path(root).expanduser().resolve(strict=False))
            except Exception:
                continue

    for root in allowed_roots:
        try:
            if resolved.is_relative_to(root):
                return True, ""
        except (OSError, ValueError):
            continue

    return False, f"Access denied: '{resolved.name}' is outside allowed user folders."


def _is_ignored_search_path(path: Path) -> bool:
    if is_denied_sensitive_path(path):
        return True
    parts_cf = [p.casefold() for p in path.parts]
    if "nectarlink" in parts_cf or "transfer_staging" in parts_cf:
        return True
    noisy = {".git", "node_modules", "__pycache__", ".venv", "venv", "$recycle.bin"}
    return any(p in noisy for p in parts_cf)


def _is_cloud_placeholder(st: os.stat_result) -> bool:
    attrs = int(getattr(st, "st_file_attributes", 0) or 0)
    return bool(attrs & _CLOUD_PLACEHOLDER_MASK)


def validate_local_file(path: Path, *, check_readable: bool = False) -> tuple[bool, str]:
    """Validate that *path* is an existing, non-empty, completed, hydrated local file."""
    try:
        if not path.exists():
            return False, f"File does not exist: {path.name}"
        if path.is_dir():
            return False, f"'{path.name}' is a folder, not a file."
        if not path.is_file():
            return False, f"'{path.name}' is not a regular file."
        name_cf = path.name.casefold()
        if name_cf in _IGNORED_FILENAMES or path.name.startswith("~$"):
            return False, f"'{path.name}' is a temporary/system file."
        if path.suffix.lower() in PARTIAL_DOWNLOAD_SUFFIXES:
            return False, f"'{path.name}' appears to be an incomplete download ({path.suffix})."
        st = path.stat()
        if _is_cloud_placeholder(st):
            return False, f"'{path.name}' is an offline cloud placeholder and not downloaded locally."
        if st.st_size <= 0:
            return False, f"'{path.name}' is empty (0 bytes)."
        if check_readable:
            try:
                with path.open("rb"):
                    pass
            except PermissionError as exc:
                return False, f"'{path.name}' is currently locked by another program ({exc})."
        return True, ""
    except OSError as exc:
        return False, f"Cannot access '{path.name}': {exc}"


def _file_recency_ts(st: os.stat_result, *, in_downloads: bool) -> float:
    mtime = float(st.st_mtime)
    if in_downloads:
        return max(float(st.st_ctime), mtime)
    return mtime


def _is_in_dir(path: Path, directory: Path) -> bool:
    try:
        return _norm_path_key(path.parent) == _norm_path_key(directory)
    except Exception:
        return False


def _file_record_dict(path: Path, *, in_downloads: bool = False) -> dict[str, Any]:
    st = path.stat()
    mtime = float(st.st_mtime)
    ctime = float(st.st_ctime)
    recency = max(ctime, mtime) if in_downloads else mtime
    return {
        "path": str(path),
        "filename": path.name,
        "name": path.name,
        "short_name": path.stem,
        "ext": path.suffix.lower(),
        "size_bytes": int(st.st_size),
        "modified_ts": mtime,
        "created_ts": ctime,
        "recency_ts": recency,
        "parent_name": path.parent.name,
    }


def _looks_like_explicit_path(raw: str) -> bool:
    s = str(raw or "").strip().strip('"').strip("'")
    if not s:
        return False
    if re.match(r"^[A-Za-z]:[\\/]", s):
        return True
    if s.startswith(("\\\\", "~/", "~\\")):
        return True
    return ("\\" in s or "/" in s) and not s.startswith(("http://", "https://"))


# ---------------------------------------------------------------------------
# SessionObjectContext (Shared Working Memory)
# ---------------------------------------------------------------------------

class SessionObjectContext:
    """Thread-safe shared session working memory for files, WhatsApp, windows, and Codex."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._seq: int = 0
        self.last_selected_file: Optional[dict[str, Any]] = None
        self.last_opened_file: Optional[dict[str, Any]] = None
        self.last_sent_file: Optional[dict[str, Any]] = None
        self.last_pulled_file: Optional[dict[str, Any]] = None
        self.last_file_results: list[dict[str, Any]] = []
        self.last_file_results_meta: Optional[dict[str, Any]] = None
        self.displayed_file_results: list[dict[str, Any]] = []
        self.displayed_list_id: str = ""
        self.displayed_list_meta: Optional[dict[str, Any]] = None
        self.displayed_expires_at: float = 0.0
        self.last_whatsapp_results: list[dict[str, Any]] = []
        self.last_whatsapp_recipient: Optional[dict[str, Any]] = None
        self.last_whatsapp_send_batch: Optional[dict[str, Any]] = None
        self.last_focused_window: Optional[dict[str, Any]] = None
        self.active_codex_job: Optional[dict[str, Any]] = None

    def reset(self) -> None:
        with self._lock:
            self._seq = 0
            self.last_selected_file = None
            self.last_opened_file = None
            self.last_sent_file = None
            self.last_pulled_file = None
            self.last_file_results = []
            self.last_file_results_meta = None
            self.displayed_file_results = []
            self.displayed_list_id = ""
            self.displayed_list_meta = None
            self.displayed_expires_at = 0.0
            self.last_whatsapp_results = []
            self.last_whatsapp_recipient = None
            self.last_whatsapp_send_batch = None
            self.last_focused_window = None
            self.active_codex_job = None

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _build_file_ref(
        self,
        path: Path | str,
        *,
        source: str,
        ts: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        p = Path(path)
        ok, _ = validate_local_file(p)
        if not ok:
            return None
        resolved = p.resolve(strict=False)
        st = resolved.stat()
        now_ts = float(ts if ts is not None else time.time())
        return {
            "path": str(resolved),
            "name": resolved.name,
            "filename": resolved.name,
            "source": str(source or "local"),
            "ts": now_ts,
            "seq": self._next_seq(),
            "size": int(st.st_size),
            "mtime": float(st.st_mtime),
            "ctime": float(st.st_ctime),
            "ext": resolved.suffix.lower(),
        }

    def record_selected_file(
        self,
        path: Path | str,
        *,
        source: str = "local_search",
        ts: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        with self._lock:
            ref = self._build_file_ref(path, source=source, ts=ts)
            if ref is not None:
                self.last_selected_file = dict(ref)
            return dict(ref) if ref is not None else None

    def record_opened_file(
        self,
        path: Path | str,
        *,
        source: str = "open_local_file",
        ts: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        with self._lock:
            ref = self._build_file_ref(path, source=source, ts=ts)
            if ref is not None:
                self.last_opened_file = dict(ref)
                self.last_selected_file = dict(ref)
            return dict(ref) if ref is not None else None

    def record_sent_file(
        self,
        path: Path | str,
        *,
        source: str = "send",
        ts: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        with self._lock:
            ref = self._build_file_ref(path, source=source, ts=ts)
            if ref is not None:
                self.last_sent_file = dict(ref)
                self.last_selected_file = dict(ref)
            return dict(ref) if ref is not None else None

    def record_pulled_file(
        self,
        path: Path | str,
        *,
        source: str = "phone_pull",
        ts: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        with self._lock:
            ref = self._build_file_ref(path, source=source, ts=ts)
            if ref is not None:
                self.last_pulled_file = dict(ref)
                self.last_selected_file = dict(ref)
            return dict(ref) if ref is not None else None

    def record_file_results(
        self,
        paths: list[Path | str],
        *,
        source: str = "local_search",
        query: str = "",
        select_top: bool = False,
        pin_displayed: bool = True,
        list_id: str = "",
        ttl_s: float = DEFAULT_DISPLAYED_LIST_TTL_S,
        ts: Optional[float] = None,
    ) -> list[dict[str, Any]]:
        now_ts = float(ts if ts is not None else time.time())
        with self._lock:
            refs: list[dict[str, Any]] = []
            for p in paths:
                ref = self._build_file_ref(p, source=source, ts=now_ts)
                if ref is not None:
                    ref["index"] = len(refs) + 1
                    refs.append(ref)
            seq = self._next_seq()
            self.last_file_results = [dict(r) for r in refs]
            self.last_file_results_meta = {
                "source": source,
                "query": query,
                "ts": now_ts,
                "seq": seq,
                "count": len(refs),
            }
            if pin_displayed:
                pinned_id = str(list_id or "").strip() or f"list_{seq}_{uuid.uuid4().hex[:6]}"
                expires_at = now_ts + max(0.0, float(ttl_s))
                self.displayed_list_id = pinned_id
                self.displayed_expires_at = expires_at
                self.displayed_file_results = [dict(r) for r in refs]
                self.displayed_list_meta = {
                    "list_id": pinned_id,
                    "source": source,
                    "query": query,
                    "ts": now_ts,
                    "expires_at": expires_at,
                    "seq": seq,
                    "count": len(refs),
                }
            if refs and (select_top or len(refs) == 1):
                self.last_selected_file = dict(refs[0])
            return [dict(r) for r in refs]

    def pin_displayed_file_results(
        self,
        paths: list[Path | str],
        *,
        source: str = "displayed",
        query: str = "",
        list_id: str = "",
        ttl_s: float = DEFAULT_DISPLAYED_LIST_TTL_S,
        ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """Pin an ordered displayed file list with TTL without changing active pronoun selection."""
        now_ts = float(ts if ts is not None else time.time())
        with self._lock:
            refs: list[dict[str, Any]] = []
            for p in paths:
                ref = self._build_file_ref(p, source=source, ts=now_ts)
                if ref is not None:
                    ref["index"] = len(refs) + 1
                    refs.append(ref)
            seq = self._next_seq()
            pinned_id = str(list_id or "").strip() or f"list_{seq}_{uuid.uuid4().hex[:6]}"
            expires_at = now_ts + max(0.0, float(ttl_s))
            self.displayed_list_id = pinned_id
            self.displayed_expires_at = expires_at
            self.displayed_file_results = [dict(r) for r in refs]
            self.displayed_list_meta = {
                "list_id": pinned_id,
                "source": source,
                "query": query,
                "ts": now_ts,
                "expires_at": expires_at,
                "seq": seq,
                "count": len(refs),
            }
            return {
                "list_id": pinned_id,
                "expires_at": expires_at,
                "count": len(refs),
                "items": [dict(r) for r in refs],
            }

    def get_displayed_file_results(
        self,
        *,
        now_ts: Optional[float] = None,
    ) -> tuple[list[dict[str, Any]], bool, dict[str, Any]]:
        """Return ``(items, is_expired, meta)`` for the pinned displayed list."""
        now = float(now_ts if now_ts is not None else time.time())
        with self._lock:
            items = [dict(r) for r in self.displayed_file_results]
            expires_at = float(self.displayed_expires_at or 0.0)
            expired = bool(items) and expires_at > 0.0 and now > expires_at
            meta = dict(self.displayed_list_meta) if self.displayed_list_meta else {}
            if not meta and self.displayed_list_id:
                meta = {
                    "list_id": self.displayed_list_id,
                    "expires_at": expires_at,
                    "count": len(items),
                }
            meta["expired"] = expired
            return items, expired, meta

    def record_whatsapp_results(
        self,
        results: list[dict[str, Any]],
        *,
        recipient: Optional[dict[str, Any]] = None,
    ) -> None:
        with self._lock:
            self.last_whatsapp_results = [dict(r) for r in results]
            if recipient is not None:
                self.last_whatsapp_recipient = dict(recipient)

    def record_whatsapp_recipient(self, recipient: Optional[dict[str, Any]]) -> None:
        with self._lock:
            self.last_whatsapp_recipient = dict(recipient) if recipient is not None else None

    def record_whatsapp_send_batch(self, batch: Optional[dict[str, Any]]) -> None:
        with self._lock:
            self.last_whatsapp_send_batch = dict(batch) if batch is not None else None

    def record_focused_window(self, window_info: Optional[dict[str, Any]]) -> None:
        with self._lock:
            self.last_focused_window = dict(window_info) if window_info is not None else None

    def set_active_codex_job(self, job: Optional[dict[str, Any]]) -> None:
        with self._lock:
            self.active_codex_job = dict(job) if job is not None else None

    def _ordered_active_refs(self) -> list[dict[str, Any]]:
        with self._lock:
            refs = [
                r
                for r in (
                    self.last_selected_file,
                    self.last_opened_file,
                    self.last_sent_file,
                    self.last_pulled_file,
                )
                if isinstance(r, dict) and r.get("path")
            ]
            refs.sort(key=lambda r: (float(r.get("ts") or 0.0), int(r.get("seq") or 0)), reverse=True)
            return [dict(r) for r in refs]

    def get_file_results(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self.last_file_results]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "last_selected_file": dict(self.last_selected_file) if self.last_selected_file else None,
                "last_opened_file": dict(self.last_opened_file) if self.last_opened_file else None,
                "last_sent_file": dict(self.last_sent_file) if self.last_sent_file else None,
                "last_pulled_file": dict(self.last_pulled_file) if self.last_pulled_file else None,
                "last_file_results": [dict(r) for r in self.last_file_results],
                "displayed_file_results": [dict(r) for r in self.displayed_file_results],
                "displayed_list_id": self.displayed_list_id,
                "displayed_expires_at": self.displayed_expires_at,
                "last_whatsapp_results": [dict(r) for r in self.last_whatsapp_results],
                "last_whatsapp_recipient": dict(self.last_whatsapp_recipient) if self.last_whatsapp_recipient else None,
                "last_whatsapp_send_batch": dict(self.last_whatsapp_send_batch) if self.last_whatsapp_send_batch else None,
                "last_focused_window": dict(self.last_focused_window) if self.last_focused_window else None,
                "active_codex_job": dict(self.active_codex_job) if self.active_codex_job else None,
            }


SESSION_CONTEXT = SessionObjectContext()


def get_session_context() -> SessionObjectContext:
    return SESSION_CONTEXT


def reset_session_context() -> None:
    SESSION_CONTEXT.reset()


def _revalidate_ref(ref: dict[str, Any], *, strict_unchanged: bool = False) -> dict[str, Any]:
    raw_path = str(ref.get("path") or "")
    p = Path(raw_path)
    ok, err = validate_local_file(p)
    if not ok:
        return {
            "ok": False,
            "status": "missing_reference",
            "path": raw_path,
            "filename": p.name or str(ref.get("name") or ""),
            "error": err or f"Referenced file '{p.name}' is no longer available.",
        }
    st = p.stat()
    cur_mtime = float(st.st_mtime)
    cur_size = int(st.st_size)
    orig_mtime = float(ref.get("mtime") or cur_mtime)
    orig_size = int(ref.get("size") or cur_size)
    modified = (abs(cur_mtime - orig_mtime) > 1e-3) or (cur_size != orig_size)
    if strict_unchanged and modified:
        return {
            "ok": False,
            "status": "modified_since_selected",
            "path": str(p),
            "filename": p.name,
            "name": p.name,
            "orig_size": orig_size,
            "current_size": cur_size,
            "orig_mtime": orig_mtime,
            "current_mtime": cur_mtime,
            "modified_since_selected": True,
            "needs_confirmation": True,
            "error": (
                f"'{p.name}' was modified or replaced since the list was shown. "
                "Please confirm before opening, reading, or sending it, or ask me to refresh the list."
            ),
        }
    return {
        "ok": True,
        "status": "resolved",
        "path": str(p),
        "filename": p.name,
        "name": p.name,
        "short_name": p.stem,
        "ext": p.suffix.lower(),
        "size_bytes": cur_size,
        "modified_ts": cur_mtime,
        "created_ts": float(st.st_ctime),
        "source": ref.get("source", "session_context"),
        "revalidated": True,
        "modified_since_selected": modified,
    }


def _strip_multi_ref_framing(text: str) -> str:
    s = " ".join(str(text or "").split()).strip()
    if not s:
        return ""
    s = _MULTI_LEADING_VERB_RE.sub("", s).strip()
    for _ in range(3):
        updated = _MULTI_TRAILING_NOISE_RE.sub("", s).strip(" ,.;:!?")
        if updated == s:
            break
        s = updated
    return s


def _parse_1based_token(token: str) -> Optional[int]:
    t = str(token or "").strip().lower()
    if not t:
        return None
    if t.isdigit():
        val = int(t)
        return val if val >= 1 else None
    if t in _ORDINAL_MAP:
        return _ORDINAL_MAP[t] + 1
    if t in _COUNT_WORDS:
        return _COUNT_WORDS[t]
    return None


def parse_multi_ordinal_indices(text: str, count: int) -> Optional[list[int]]:
    """Parse natural single/multi-item ordinal references into 0-based indices.

    Supports ``"the first two"``, ``"first 2"``, ``"top two"``, ``"the last two"``,
    ``"1 to 3"``, ``"2 through 4"``, ``"rows 1 and 2"``, ``"the first and second"``,
    ``"1 and 3"``, ``"2, 3, and 4"``, and single ordinals like ``"the second one"``.
    Returns ``None`` if *text* is not an ordinal expression.
    """
    cleaned = _strip_multi_ref_framing(text)
    if not cleaned:
        return None

    # 1. "the first two" / "first 2" / "top three" / "the last two"
    fl_m = _MULTI_FIRST_LAST_RE.match(cleaned)
    if fl_m:
        direction = fl_m.group(1).lower()
        n = _parse_1based_token(fl_m.group(2))
        if n is None or n <= 0:
            return None
        if direction in {"first", "top"}:
            return list(range(n))
        # "last N" / "bottom N"
        if count <= 0:
            return []
        if n > count:
            # Keep out-of-range explicit so caller reports it honestly
            return list(range(count)) + [count + i for i in range(n - count)]
        return list(range(count - n, count))

    # 2. Range: "1 to 3", "2 through 4", "rows 1-3", "first through third"
    rng_m = _MULTI_RANGE_RE.match(cleaned)
    if rng_m:
        start_1 = _parse_1based_token(rng_m.group(1))
        end_1 = _parse_1based_token(rng_m.group(2))
        if start_1 is None or end_1 is None:
            return None
        step = 1 if end_1 >= start_1 else -1
        return [i - 1 for i in range(start_1, end_1 + step, step)]

    # 3. Single ordinal ("the second one", "last one")
    ord_m = _ORDINAL_REF_RE.match(cleaned)
    if ord_m:
        tok = ord_m.group(1).lower()
        if tok == "last":
            return [count - 1] if count > 0 else [0]
        idx = _ORDINAL_MAP.get(tok)
        if idx is not None:
            return [idx]

    # 4. Explicit conjunction / comma list: "rows 1 and 2", "the first and second", "2, 3, and 4"
    if re.search(r"(?:,|\band\b|&)", cleaned, re.IGNORECASE):
        normalized = re.sub(r"\s*&\s*", ", ", cleaned)
        normalized = re.sub(r"\s*,?\s*\band\b\s+", ", ", normalized, flags=re.IGNORECASE)
        normalized = re.sub(r"\s+(?:ones?|files?|items?|results?|pdfs?|docs?|documents?|pictures?|images?|photos?|rows?)$", "", normalized, flags=re.IGNORECASE).strip()
        parts = [p.strip() for p in normalized.split(",") if p.strip()]
        if len(parts) >= 2:
            out: list[int] = []
            seen: set[int] = set()
            for part in parts:
                pm = re.match(
                    r"^(?:the\s+)?(?:rows?|items?|files?|numbers?|#)?\s*"
                    r"(\d+|first|1st|one|second|2nd|two|third|3rd|three|fourth|4th|four|fifth|5th|five|"
                    r"sixth|6th|six|seventh|7th|seven|eighth|8th|eight|ninth|9th|nine|tenth|10th|ten|last)"
                    r"(?:\s+(?:one|ones|file|item|result|doc|document|pdf|picture|image|photo))?$",
                    part,
                    re.IGNORECASE,
                )
                if not pm:
                    return None
                raw_tok = pm.group(1).lower()
                if raw_tok == "last":
                    idx = (count - 1) if count > 0 else 0
                else:
                    num = _parse_1based_token(raw_tok)
                    if num is None:
                        return None
                    idx = num - 1
                if idx not in seen:
                    seen.add(idx)
                    out.append(idx)
            if out:
                return out

    return None


def is_multi_ordinal_query(query: str) -> bool:
    return parse_multi_ordinal_indices(query, 10) is not None


def _get_active_list_for_ordinals(
    context: SessionObjectContext,
    *,
    now_ts: Optional[float] = None,
) -> tuple[list[dict[str, Any]], bool, dict[str, Any]]:
    items, expired, meta = context.get_displayed_file_results(now_ts=now_ts)
    if items:
        return items, expired, meta
    fallback = context.get_file_results()
    return fallback, False, {"list_id": "", "expired": False, "count": len(fallback)}


def revalidate_displayed_reference(
    index_0based: int,
    *,
    ctx: Optional[SessionObjectContext] = None,
    strict_unchanged: bool = True,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Revalidate a single 0-based index against the pinned displayed file list."""
    context = ctx if ctx is not None else SESSION_CONTEXT
    displayed, expired, meta = _get_active_list_for_ordinals(context, now_ts=now_ts)
    list_id = str(meta.get("list_id") or "")
    if not displayed:
        return {
            "ok": False,
            "status": "not_found",
            "index": index_0based + 1,
            "list_id": list_id,
            "error": "I don't have a displayed file list to pick from.",
        }
    if expired:
        return {
            "ok": False,
            "status": "list_expired",
            "index": index_0based + 1,
            "list_id": list_id,
            "needs_refresh": True,
            "error": "That file list has expired. Should I refresh it before picking a file?",
        }
    if index_0based < 0 or index_0based >= len(displayed):
        return {
            "ok": False,
            "status": "out_of_range",
            "index": index_0based + 1,
            "list_id": list_id,
            "error": f"There are only {len(displayed)} files in the displayed list.",
        }
    reval = _revalidate_ref(displayed[index_0based], strict_unchanged=strict_unchanged)
    reval["index"] = index_0based + 1
    reval["list_id"] = list_id
    return reval


def resolve_file_references_multi(
    query: str,
    *,
    ctx: Optional[SessionObjectContext] = None,
    strict_unchanged: bool = True,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Resolve natural multi-ordinal expressions against the pinned displayed list."""
    context = ctx if ctx is not None else SESSION_CONTEXT
    q = " ".join(str(query or "").split()).strip()
    displayed, expired, meta = _get_active_list_for_ordinals(context, now_ts=now_ts)
    list_id = str(meta.get("list_id") or "")

    indices = parse_multi_ordinal_indices(q, len(displayed))
    if indices is None:
        return {
            "ok": False,
            "status": "not_a_reference",
            "query": q,
            "list_id": list_id,
            "count": 0,
            "requested_count": 0,
            "items": [],
            "resolved": [],
            "errors": [],
            "error": f"'{q}' is not an ordinal file reference.",
        }

    if not displayed:
        return {
            "ok": False,
            "status": "not_found",
            "query": q,
            "list_id": list_id,
            "count": 0,
            "requested_count": len(indices),
            "items": [],
            "resolved": [],
            "errors": [],
            "error": "I don't have a displayed file list to pick from.",
        }

    if expired:
        return {
            "ok": False,
            "status": "list_expired",
            "query": q,
            "list_id": list_id,
            "needs_refresh": True,
            "count": 0,
            "requested_count": len(indices),
            "items": [],
            "resolved": [],
            "errors": [],
            "error": "That file list has expired. Should I refresh it before picking those files?",
        }

    items: list[dict[str, Any]] = []
    for idx in indices:
        if idx < 0 or idx >= len(displayed):
            items.append(
                {
                    "ok": False,
                    "status": "out_of_range",
                    "index": idx + 1,
                    "list_id": list_id,
                    "error": f"Row {idx + 1} is out of range (only {len(displayed)} files displayed).",
                }
            )
            continue
        reval = _revalidate_ref(displayed[idx], strict_unchanged=strict_unchanged)
        reval["index"] = idx + 1
        reval["list_id"] = list_id
        if reval.get("ok"):
            reval["resolution"] = "ordinal_reference"
        items.append(reval)

    resolved = [it for it in items if it.get("ok")]
    errors = [it for it in items if not it.get("ok")]
    ok = bool(items) and not errors
    if ok:
        status = "resolved"
        err_msg = ""
    elif resolved and errors:
        status = "partial_errors"
        err_msg = "; ".join(str(e.get("error") or "Error") for e in errors)
    else:
        statuses = {str(e.get("status") or "error") for e in errors}
        status = next(iter(statuses)) if len(statuses) == 1 else "error"
        err_msg = "; ".join(str(e.get("error") or "Error") for e in errors)

    out: dict[str, Any] = {
        "ok": ok,
        "status": status,
        "query": q,
        "list_id": list_id,
        "count": len(resolved),
        "requested_count": len(items),
        "items": items,
        "resolved": resolved,
        "errors": errors,
        "error": err_msg,
    }
    if any(e.get("needs_confirmation") for e in errors):
        out["needs_confirmation"] = True
    return out


def is_session_reference_query(query: str) -> bool:
    q = " ".join(str(query or "").split()).strip()
    if not q:
        return True
    return bool(_PRONOUN_REF_RE.match(q) or _ORDINAL_REF_RE.match(q) or _PREVIOUS_REF_RE.match(q))


def resolve_file_reference(
    query: str = "it",
    *,
    ctx: Optional[SessionObjectContext] = None,
    allowed_exts: Optional[frozenset[str]] = None,
    strict_unchanged: bool = False,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Resolve pronoun/ordinal references (``"it"``, ``"that"``, ``"second one"``) safely."""
    context = ctx if ctx is not None else SESSION_CONTEXT
    q = " ".join(str(query or "").split()).strip()

    # 1. Explicit ordinal against pinned displayed_file_results ("the second one", "first", "last one")
    ord_m = _ORDINAL_REF_RE.match(q)
    if ord_m:
        results, expired, meta = _get_active_list_for_ordinals(context, now_ts=now_ts)
        list_id = str(meta.get("list_id") or "")
        if not results:
            return {
                "ok": False,
                "status": "not_found",
                "error": "I don't have a recent file list to pick from.",
            }
        if expired:
            return {
                "ok": False,
                "status": "list_expired",
                "list_id": list_id,
                "needs_refresh": True,
                "error": "That file list has expired. Should I refresh it before picking a file?",
            }
        token = ord_m.group(1).lower()
        idx = (len(results) - 1) if token == "last" else _ORDINAL_MAP.get(token, -1)
        if idx < 0 or idx >= len(results):
            return {
                "ok": False,
                "status": "not_found",
                "list_id": list_id,
                "error": f"There are only {len(results)} files in the recent results.",
            }
        chosen = results[idx]
        reval = _revalidate_ref(chosen, strict_unchanged=strict_unchanged)
        reval["index"] = idx + 1
        reval["list_id"] = list_id
        if reval.get("ok"):
            context.record_selected_file(reval["path"], source="ordinal_reference")
            reval["resolution"] = "ordinal_reference"
        return reval

    # 2. "the one before that" / "previous one"
    if _PREVIOUS_REF_RE.match(q):
        results, expired, meta = _get_active_list_for_ordinals(context, now_ts=now_ts)
        if expired:
            return {
                "ok": False,
                "status": "list_expired",
                "list_id": str(meta.get("list_id") or ""),
                "needs_refresh": True,
                "error": "That file list has expired. Should I refresh it before picking a file?",
            }
        if len(results) < 2:
            return {
                "ok": False,
                "status": "not_found",
                "error": "There isn't an earlier file in the recent results.",
            }
        active_refs = context._ordered_active_refs()
        cur_key = _norm_path_key(active_refs[0]["path"]) if active_refs else ""
        target_ref = results[1]
        for idx, item in enumerate(results):
            if _norm_path_key(item["path"]) == cur_key and idx + 1 < len(results):
                target_ref = results[idx + 1]
                break
        reval = _revalidate_ref(target_ref, strict_unchanged=strict_unchanged)
        if reval.get("ok"):
            context.record_selected_file(reval["path"], source="previous_reference")
            reval["resolution"] = "previous_reference"
        return reval

    # 3. Pronoun ("it", "that", "this", "that pdf", "that picture")
    if not q or _PRONOUN_REF_RE.match(q):
        req_exts = allowed_exts if allowed_exts is not None else _extract_exts_from_text(q)
        refs = context._ordered_active_refs()
        if not refs:
            results = context.get_file_results()
            if results:
                refs = [results[0]]
        if not refs:
            return {
                "ok": False,
                "status": "not_found",
                "error": "No recent file is selected in this session.",
            }

        # Check most recent ref first; only filter by explicit type hint when user named one (e.g. "that pdf")
        chosen: Optional[dict[str, Any]] = None
        if req_exts is None:
            chosen = refs[0]
        else:
            for r in refs:
                if Path(str(r["path"])).suffix.lower() in req_exts:
                    chosen = r
                    break
            if chosen is None:
                for r in context.get_file_results():
                    if Path(str(r["path"])).suffix.lower() in req_exts:
                        chosen = r
                        break
            if chosen is None:
                return {
                    "ok": False,
                    "status": "not_found",
                    "error": f"No recent matching file found for '{q}'.",
                }

        reval = _revalidate_ref(chosen, strict_unchanged=strict_unchanged)
        if reval.get("ok"):
            reval["resolution"] = "session_reference"
        return reval

    return {
        "ok": False,
        "status": "not_a_reference",
        "error": f"'{q}' is not a session file reference.",
    }


# ---------------------------------------------------------------------------
# Multi-Representation Normalization & Matching
# ---------------------------------------------------------------------------

def _fold_unicode(text: str) -> str:
    raw = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in raw if not unicodedata.combining(ch)).casefold()


def _singularize(tok: str) -> str:
    if len(tok) > 4 and tok.endswith("ies"):
        return tok[:-3] + "y"
    if len(tok) > 4 and tok.endswith(("ches", "shes", "xes", "zes", "sses")):
        return tok[:-2]
    if len(tok) > 3 and tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
        return tok[:-1]
    return tok


def _filename_phonetic_key(token: str) -> str:
    t = _fold_unicode(token)
    t = re.sub(r"[^a-z0-9]", "", t)
    if not t:
        return ""
    t = t.replace("chh", "c").replace("ch", "c").replace("sh", "s").replace("zh", "z")
    t = t.replace("ph", "f").replace("bh", "b").replace("dh", "d").replace("gh", "g")
    t = t.replace("jh", "j").replace("kh", "k").replace("th", "t")
    t = t.replace("x", "ks").replace("ck", "k").replace("qu", "k").replace("q", "k")
    t = re.sub(r"c(?=[ei])", "s", t)
    t = t.replace("c", "k").replace("w", "v")
    t = re.sub(r"ai|ay", "e", t)
    t = re.sub(r"ee|ii|iy", "i", t)
    t = re.sub(r"oo|uu", "u", t)
    t = t.replace("aa", "a")
    t = re.sub(r"au|ou|ow", "o", t)
    t = re.sub(r"([a-z])\1+", r"\1", t)
    t = re.sub(r"(?<=[a-z])h$", "", t)
    return t


def _split_alnum_subtokens(tokens: list[str]) -> list[str]:
    out: list[str] = []
    for tok in tokens:
        out.append(tok)
        parts = re.findall(r"[a-z]+|[0-9]+", tok)
        if len(parts) > 1:
            out.extend(parts)
    return out


def _collapse_initials(tokens: list[str]) -> list[str]:
    """Collapse adjacent single-letter tokens (e.g. ['a', 'f'] -> 'af', ['s','r','j'] -> 'srj')."""
    merged: list[str] = []
    buf: list[str] = []
    for tok in tokens:
        if len(tok) == 1 and tok.isalpha():
            buf.append(tok)
        else:
            if len(buf) >= 2:
                merged.append("".join(buf))
            buf.clear()
    if len(buf) >= 2:
        merged.append("".join(buf))
    return merged


def _damerau_levenshtein_le1(a: str, b: str) -> bool:
    """Fast check whether edit distance between *a* and *b* is <= 1."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        diffs = [i for i in range(la) if a[i] != b[i]]
        if len(diffs) <= 1:
            return True
        if len(diffs) == 2:
            i, j = diffs
            return j == i + 1 and a[i] == b[j] and a[j] == b[i]
        return False
    if la > lb:
        a, b = b, a
        la, lb = lb, la
    i = j = 0
    skipped = False
    while i < la and j < lb:
        if a[i] == b[j]:
            i += 1
            j += 1
        elif not skipped:
            skipped = True
            j += 1
        else:
            return False
    return True


class _FileRepresentation:
    __slots__ = (
        "path",
        "name_cf",
        "stem_cf",
        "ext",
        "tokens",
        "subtokens",
        "stems",
        "merged_initials",
        "adjacent_pairs",
        "compact",
        "phonetic_tokens",
    )

    def __init__(self, path: Path) -> None:
        self.path = path
        self.name_cf = _fold_unicode(path.name)
        self.stem_cf = _fold_unicode(path.stem)
        self.ext = path.suffix.lower()
        base_tokens = _canonicalize_business_tokens(
            [t for t in re.split(r"[^a-z0-9]+", self.stem_cf) if t]
        )
        self.tokens = base_tokens
        self.subtokens = _canonicalize_business_tokens(_split_alnum_subtokens(base_tokens))
        self.stems = [_BUSINESS_ALIASES.get(_singularize(t), _singularize(t)) for t in self.subtokens]
        self.merged_initials = _collapse_initials(base_tokens)
        self.adjacent_pairs = [
            base_tokens[i] + base_tokens[i + 1] for i in range(len(base_tokens) - 1)
        ] + [
            _singularize(base_tokens[i]) + _singularize(base_tokens[i + 1])
            for i in range(len(base_tokens) - 1)
        ]
        self.compact = "".join(base_tokens)
        self.phonetic_tokens = [_filename_phonetic_key(t) for t in self.subtokens if t]


def _extract_exts_from_text(text: str) -> Optional[frozenset[str]]:
    low = _fold_unicode(text)
    if re.search(r"\bpdfs?\b", low) or low.endswith(".pdf"):
        return frozenset({".pdf"})
    if re.search(r"\bpngs?\b", low) or low.endswith(".png"):
        return frozenset({".png"})
    if re.search(r"\b(?:jpg|jpeg)\b", low) or low.endswith((".jpg", ".jpeg")):
        return frozenset({".jpg", ".jpeg"})
    if re.search(r"\b(?:image|images|photo|photos|picture|pictures|pic|pics|webp)\b", low):
        return _MEDIA_IMAGE_EXTS
    if re.search(r"\b(?:excel|xlsx?|spreadsheet|csv)\b", low):
        return _SHEET_EXTS
    if re.search(r"\b(?:word|docx)\b", low):
        return _WORD_EXTS
    if re.search(r"\b(?:ppt|pptx|powerpoint|presentation|slides?)\b", low):
        return _SLIDE_EXTS
    if re.search(r"\b(?:video|videos|mp4|mkv|mov|avi|webm)\b", low):
        return _VIDEO_EXTS
    if re.search(r"\b(?:zip|archive|rar|7z)\b", low):
        return _ARCHIVE_EXTS
    if re.search(r"\b(?:mp3|audio|flac|wav|song|recording)\b", low):
        return _AUDIO_EXTS
    if re.search(r"\b(?:document|documents|doc|docs)\b", low):
        return _DOC_EXTS
    return None


def _extract_folder_from_text(text: str) -> Optional[str]:
    low = _fold_unicode(text)
    if re.search(
        r"\b(?:in|from|on|inside)\s+(?:my\s+)?downloads?\b"
        r"|\b(?:my\s+)?downloads\b"
        r"|\bdownloads?\s+folder\b"
        r"|\bdownloaded\b",
        low,
    ):
        return "downloads"
    if re.search(r"\b(?:in|from|on|inside)\s+(?:my\s+)?desktop\b|\b(?:my\s+)?desktop\b", low):
        return "desktop"
    if re.search(
        r"\b(?:in|from|on|inside)\s+(?:my\s+)?documents?\b"
        r"|\bmy\s+documents\b"
        r"|\bdocuments?\s+folder\b",
        low,
    ):
        return "documents"
    if re.search(
        r"\b(?:in|from|on|inside)\s+(?:my\s+)?pictures?\b"
        r"|\bmy\s+pictures\b"
        r"|\bpictures?\s+folder\b",
        low,
    ):
        return "pictures"
    return None


def _parse_date_filter(value: Optional[date | str]) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = _fold_unicode(str(value).strip())
    if not s:
        return None
    today = datetime.now().date()
    if s in {"today", "today's", "todays"}:
        return today
    if s in {"yesterday", "yesterday's", "yesterdays"}:
        return today - timedelta(days=1)
    try:
        return date.fromisoformat(s)
    except ValueError:
        return _extract_date_from_text(s)


def _local_day_bounds(target_date: date) -> tuple[float, float]:
    """Return inclusive local midnight-to-end-of-day POSIX timestamp bounds."""
    start_dt = datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0, 0)
    end_dt = datetime(target_date.year, target_date.month, target_date.day, 23, 59, 59, 999999)
    return start_dt.timestamp(), end_dt.timestamp()


def _extract_date_from_text(text: str) -> Optional[date]:
    low = _fold_unicode(text)
    today = datetime.now().date()
    if re.search(r"\btoday'?s?\b", low):
        return today
    if re.search(r"\byesterday'?s?\b", low):
        return today - timedelta(days=1)
    iso_m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", low)
    if iso_m:
        try:
            return date.fromisoformat(iso_m.group(1))
        except ValueError:
            pass
    return None


def _parse_query_constraints(
    query: str,
    *,
    folder: str = "",
    allowed_exts: Optional[frozenset[str]] = None,
    date_filter: Optional[date | str] = None,
) -> dict[str, Any]:
    raw = str(query or "").strip().strip('"').strip("'")
    explicit_folder = resolve_known_folder(folder) if folder else None
    folder_key = _FOLDER_ALIASES.get(folder.strip().lower(), folder.strip().lower()) if folder else ""
    if not folder_key:
        folder_key = _extract_folder_from_text(raw) or ""

    exts = allowed_exts if allowed_exts is not None else _extract_exts_from_text(raw)
    target_date = _parse_date_filter(date_filter) if date_filter is not None else _extract_date_from_text(raw)
    wants_latest = bool(_LATEST_MODIFIER_RE.search(raw))
    wants_older = bool(_OLDER_MODIFIER_RE.search(raw))
    all_today = bool(_ALL_TODAY_RE.search(raw))

    # Strip English contractions before splitting so "what's" -> "what" (stopword) instead of "what" + "s"
    folded = _fold_unicode(raw)
    folded = re.sub(r"['’](?:s|ve|re|ll|d|m|t)\b", "", folded)
    raw_tokens = [t for t in re.split(r"[^a-z0-9]+", folded) if t]

    # Normalize spoken numbers & units while building subject tokens
    normalized_tokens: list[str] = []
    for tok in raw_tokens:
        if tok in _STOP_WORDS:
            continue
        mapped = _SPOKEN_NUMBERS.get(tok) or _SPOKEN_UNITS.get(tok) or tok
        normalized_tokens.append(mapped)

    # Apply business/document alias canonicalization (e.g. "number"->"no", "drawing"->"drg", "purchase order"->"po")
    normalized_tokens = _canonicalize_business_tokens(normalized_tokens)

    # Collapse spaced single-letter acronyms (e.g. "S R J" -> "srj")
    collapsed_tokens: list[str] = []
    letter_run: list[str] = []
    for tok in normalized_tokens:
        if len(tok) == 1 and tok.isalpha():
            letter_run.append(tok)
        else:
            if len(letter_run) >= 2:
                collapsed_tokens.append("".join(letter_run))
            elif len(letter_run) == 1:
                collapsed_tokens.append(letter_run[0])
            letter_run.clear()
            collapsed_tokens.append(tok)
    if len(letter_run) >= 2:
        collapsed_tokens.append("".join(letter_run))
    elif len(letter_run) == 1:
        collapsed_tokens.append(letter_run[0])

    # Split into distinctive core tokens and soft business-document nouns
    non_soft = [t for t in collapsed_tokens if t not in _SOFT_DOC_NOUNS]
    if non_soft:
        core_tokens = non_soft
        soft_tokens = [t for t in collapsed_tokens if t in _SOFT_DOC_NOUNS]
    else:
        core_tokens = collapsed_tokens
        soft_tokens = []

    return {
        "raw": raw,
        "folded": folded,
        "folder": folder_key,
        "explicit_folder": explicit_folder,
        "allowed_exts": exts,
        "date_filter": target_date,
        "wants_latest": wants_latest,
        "wants_older": wants_older,
        "all_today": all_today,
        "core_tokens": core_tokens,
        "soft_tokens": soft_tokens,
        "all_subject_tokens": collapsed_tokens,
    }


def _score_single_token(qt: str, cand: _FileRepresentation, *, total_core_tokens: int) -> float:
    """Score one query token against a candidate file's multi-representations."""
    # Keep numeric identifiers (e.g. 39, 2482, 8280) strictly exact — never fuzzy/prefix match numbers.
    if qt.isdigit():
        if qt in cand.tokens or qt in cand.subtokens:
            return 1.0
        return 0.0

    qt_stem = _BUSINESS_ALIASES.get(_singularize(qt), _singularize(qt))
    qt_phon = _filename_phonetic_key(qt)

    if qt in cand.tokens or qt in cand.subtokens:
        return 1.0
    if qt_stem in cand.stems:
        return 0.96
    if qt in cand.merged_initials:
        return 0.95
    if qt in cand.adjacent_pairs or qt_stem in cand.adjacent_pairs:
        return 0.94
    if len(qt) >= 4 and (qt in cand.compact or qt_stem in cand.compact):
        return 0.92

    # Single-letter initial (e.g. "J Jagdamba" -> "Jay-Jagdamba")
    if len(qt) == 1 and qt.isalpha():
        if total_core_tokens >= 2 and any(t.startswith(qt) for t in cand.tokens):
            return 0.82
        return 0.0

    # Token prefix or stem prefix (e.g. "fire" in "firebricks", "brick" in "firebricks")
    for ct, ct_stem in zip(cand.subtokens, cand.stems):
        if len(qt) >= 3 and (ct.startswith(qt) or ct_stem.startswith(qt_stem)):
            return 0.85
        if len(qt_stem) >= 4 and qt_stem in ct:
            return 0.84

    # Phonetic match (e.g. "jai" vs "jay")
    if qt_phon and len(qt_phon) >= 2 and qt_phon in cand.phonetic_tokens:
        return 0.88

    # Modest spelling / edit distance
    if len(qt) >= 4:
        for ct in cand.subtokens:
            if len(ct) >= 4 and (_damerau_levenshtein_le1(qt, ct) or SequenceMatcher(None, qt, ct).ratio() >= 0.82):
                return 0.80

    return 0.0


def _score_candidate(cand: _FileRepresentation, parsed: dict[str, Any]) -> tuple[int, float]:
    """Return ``(tier, score)`` for candidate; ``(0, 0.0)`` means rejected."""
    core_tokens: list[str] = parsed["core_tokens"]
    soft_tokens: list[str] = parsed["soft_tokens"]
    raw_cf = parsed["folded"]

    # Exact full filename or stem match
    if raw_cf and cand.name_cf == raw_cf:
        return 4, 100.0
    if raw_cf and cand.stem_cf == raw_cf:
        return 3, 95.0

    # Recency-only query (no subject tokens, e.g. "latest pdf", "what's in my downloads")
    if not core_tokens:
        return 1, 50.0

    # Adjacent merged core token check (e.g. "fire"+"brick" -> "firebrick" in "firebricks")
    merged_pairs_hit: set[int] = set()
    for i in range(len(core_tokens) - 1):
        pair = core_tokens[i] + core_tokens[i + 1]
        pair_stem = _singularize(core_tokens[i]) + _singularize(core_tokens[i + 1])
        if len(pair) >= 5 and (pair in cand.compact or pair_stem in cand.compact):
            merged_pairs_hit.add(i)
            merged_pairs_hit.add(i + 1)

    token_scores: list[float] = []
    for idx, qt in enumerate(core_tokens):
        sc = _score_single_token(qt, cand, total_core_tokens=len(core_tokens))
        if sc < 0.75 and idx in merged_pairs_hit:
            sc = 0.90
        if sc < 0.75:
            return 0, 0.0
        token_scores.append(sc)

    avg_core = sum(token_scores) / len(token_scores)
    soft_bonus = 0.0
    if soft_tokens:
        soft_hits = sum(
            1.0
            for st in soft_tokens
            if _score_single_token(st, cand, total_core_tokens=len(core_tokens) + len(soft_tokens)) >= 0.75
        )
        soft_bonus = 0.5 * (soft_hits / len(soft_tokens))

    # Tier 2 if all core tokens matched cleanly at >= 0.90, else Tier 1
    tier = 2 if min(token_scores) >= 0.90 else 1
    return tier, avg_core * 10.0 + soft_bonus


# ---------------------------------------------------------------------------
# Discovery, Recency Listing, and Resolution
# ---------------------------------------------------------------------------

def _scan_directory(
    directory: Path,
    *,
    in_downloads: bool = False,
    allowed_exts: Optional[frozenset[str]] = None,
    date_filter: Optional[date] = None,
) -> list[dict[str, Any]]:
    if not directory or not directory.is_dir():
        return []
    out: list[dict[str, Any]] = []
    try:
        with os.scandir(directory) as it:
            for entry in it:
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    p = Path(entry.path)
                    if allowed_exts is not None and p.suffix.lower() not in allowed_exts:
                        continue
                    ok, _ = validate_local_file(p)
                    if not ok:
                        continue
                    meta = _file_record_dict(p, in_downloads=in_downloads)
                    if date_filter is not None:
                        start_ts, end_ts = _local_day_bounds(date_filter)
                        rec_ts = float(meta["recency_ts"])
                        if rec_ts < start_ts or rec_ts > end_ts:
                            continue
                    out.append(meta)
                except OSError:
                    continue
    except OSError:
        return []
    out.sort(key=lambda m: (m["recency_ts"], m["modified_ts"]), reverse=True)
    return out


def _default_scoped_dirs(
    *,
    folder: str = "",
    downloads_dir: Optional[Path] = None,
    desktop_dir: Optional[Path] = None,
    documents_dir: Optional[Path] = None,
    pictures_dir: Optional[Path] = None,
    screenshot_dirs: Optional[list[Path]] = None,
) -> tuple[list[tuple[Path, bool]], Optional[Path]]:
    dl = Path(downloads_dir) if downloads_dir is not None else get_known_folder("downloads")
    desk = Path(desktop_dir) if desktop_dir is not None else get_known_folder("desktop")
    docs = Path(documents_dir) if documents_dir is not None else get_known_folder("documents")
    pics = Path(pictures_dir) if pictures_dir is not None else get_known_folder("pictures")

    if folder:
        target = resolve_known_folder(
            folder,
            downloads_dir=dl,
            desktop_dir=desk,
            documents_dir=docs,
            pictures_dir=pics,
        )
        if target is not None:
            return [(target, _norm_path_key(target) == _norm_path_key(dl))], dl

    dirs: list[tuple[Path, bool]] = [
        (dl, True),
        (desk, False),
        (docs, False),
    ]
    if screenshot_dirs is not None:
        for sd in screenshot_dirs:
            dirs.append((Path(sd), False))
    else:
        dirs.append((pics / "Screenshots", False))
        dirs.append((pics, False))
        dirs.append((win_tools.CAPTURES_DIR, False))

    deduped: list[tuple[Path, bool]] = []
    seen: set[str] = set()
    for d, is_dl in dirs:
        k = _norm_path_key(d)
        if k not in seen:
            seen.add(k)
            deduped.append((d, is_dl))
    return deduped, dl


def list_recent_files(
    folder: str = "downloads",
    *,
    limit: Optional[int] = None,
    all_today: bool = False,
    date_filter: Optional[date | str] = None,
    full_day: bool = False,
    query: str = "",
    allowed_exts: Optional[frozenset[str]] = None,
    downloads_dir: Optional[Path] = None,
    desktop_dir: Optional[Path] = None,
    documents_dir: Optional[Path] = None,
    pictures_dir: Optional[Path] = None,
    pin_displayed: bool = True,
    ttl_s: float = DEFAULT_DISPLAYED_LIST_TTL_S,
    now_ts: Optional[float] = None,
    ctx: Optional[SessionObjectContext] = None,
) -> dict[str, Any]:
    """List recent completed files in a known folder (defaults to top 3 when undated)."""
    context = ctx if ctx is not None else SESSION_CONTEXT
    parsed = _parse_query_constraints(
        query,
        folder=folder,
        allowed_exts=allowed_exts,
        date_filter=date_filter,
    )
    effective_folder = parsed["folder"] or "downloads"
    effective_all_today = bool(all_today or parsed["all_today"])
    effective_date = datetime.now().date() if effective_all_today else parsed["date_filter"]
    effective_full_day = bool(full_day or effective_all_today or (effective_date is not None))
    effective_exts = parsed["allowed_exts"]

    dl = Path(downloads_dir) if downloads_dir is not None else get_known_folder("downloads")
    target_dir = resolve_known_folder(
        effective_folder,
        downloads_dir=dl,
        desktop_dir=desktop_dir,
        documents_dir=documents_dir,
        pictures_dir=pictures_dir,
    )
    if target_dir is None or not target_dir.is_dir():
        return {
            "ok": False,
            "folder": effective_folder,
            "error": f"Folder '{effective_folder}' was not found.",
            "files": [],
        }

    is_dl = _norm_path_key(target_dir) == _norm_path_key(dl)
    items = _scan_directory(
        target_dir,
        in_downloads=is_dl,
        allowed_exts=effective_exts,
        date_filter=effective_date,
    )

    total_matching = len(items)
    if limit is not None:
        cap = max(1, int(limit))
        items = items[:cap]
    elif not effective_full_day:
        items = items[:3]

    refs = context.record_file_results(
        [Path(m["path"]) for m in items],
        source=f"recent_{effective_folder}",
        query=query or f"recent {effective_folder}",
        select_top=(len(items) == 1),
        pin_displayed=pin_displayed,
        ttl_s=ttl_s,
        ts=now_ts,
    )
    list_id = context.displayed_list_id if pin_displayed else ""
    expires_at = context.displayed_expires_at if pin_displayed else 0.0
    for idx, meta in enumerate(items):
        meta["index"] = idx + 1

    names = [m["filename"] for m in items]
    today = datetime.now().date()
    day_phrase = ""
    if effective_date == today:
        day_phrase = " from today"
    elif effective_date == today - timedelta(days=1):
        day_phrase = " from yesterday"
    elif effective_date is not None:
        day_phrase = f" from {effective_date.isoformat()}"

    if not items:
        summary = f"No matching files found in {effective_folder.title()}{day_phrase}."
    elif effective_date is not None:
        summary = f"Found {len(items)} file{'s' if len(items) != 1 else ''} in {effective_folder.title()}{day_phrase}."
    else:
        summary = f"Recent in {effective_folder.title()}: " + ", ".join(names) + "."

    return {
        "ok": True,
        "folder": effective_folder,
        "folder_path": str(target_dir),
        "count": len(items),
        "total_matching": total_matching,
        "all_today": effective_all_today,
        "full_day": effective_full_day,
        "date_filter": effective_date.isoformat() if effective_date is not None else None,
        "timestamp_caveat": DOWNLOAD_TIMESTAMP_CAVEAT,
        "list_id": list_id,
        "expires_at": expires_at,
        "files": items,
        "spoken_summary": summary,
        "_pinned_refs": len(refs),
    }


def find_local_files(
    query: str = "",
    *,
    folder: str = "",
    limit: Optional[int] = None,
    allowed_exts: Optional[frozenset[str]] = None,
    date_filter: Optional[date | str] = None,
    full_day: bool = False,
    use_everything: bool = True,
    downloads_dir: Optional[Path] = None,
    desktop_dir: Optional[Path] = None,
    documents_dir: Optional[Path] = None,
    pictures_dir: Optional[Path] = None,
    screenshot_dirs: Optional[list[Path]] = None,
    pin_displayed: bool = True,
    ttl_s: float = DEFAULT_DISPLAYED_LIST_TTL_S,
    now_ts: Optional[float] = None,
    ctx: Optional[SessionObjectContext] = None,
) -> dict[str, Any]:
    """Search local files across scoped folders + Everything with strict constraints."""
    context = ctx if ctx is not None else SESSION_CONTEXT
    q_raw = str(query or "").strip().strip('"').strip("'")
    if not q_raw and not folder:
        return {"ok": False, "status": "invalid", "error": "Missing search query.", "results": []}

    parsed = _parse_query_constraints(
        q_raw,
        folder=folder,
        allowed_exts=allowed_exts,
        date_filter=date_filter,
    )
    effective_full_day = bool(full_day or parsed["all_today"] or (parsed["date_filter"] is not None))

    # Pure recency / calendar-day listing shortcut when no subject tokens exist
    if not parsed["core_tokens"] and (
        parsed["all_today"]
        or effective_full_day
        or parsed["date_filter"] is not None
        or not parsed["wants_latest"]
    ):
        recent = list_recent_files(
            folder=parsed["folder"] or "downloads",
            limit=limit,
            all_today=parsed["all_today"],
            date_filter=parsed["date_filter"],
            full_day=effective_full_day,
            query=q_raw,
            allowed_exts=parsed["allowed_exts"],
            downloads_dir=downloads_dir,
            desktop_dir=desktop_dir,
            documents_dir=documents_dir,
            pictures_dir=pictures_dir,
            pin_displayed=pin_displayed,
            ttl_s=ttl_s,
            now_ts=now_ts,
            ctx=context,
        )
        return {
            **recent,
            "status": "found" if recent.get("files") else "not_found",
            "results": recent.get("files", []),
        }

    scoped_dirs, dl_dir = _default_scoped_dirs(
        folder=parsed["folder"],
        downloads_dir=downloads_dir,
        desktop_dir=desktop_dir,
        documents_dir=documents_dir,
        pictures_dir=pictures_dir,
        screenshot_dirs=screenshot_dirs,
    )

    candidates_meta: dict[str, dict[str, Any]] = {}
    for d, is_dl in scoped_dirs:
        for meta in _scan_directory(
            d,
            in_downloads=is_dl,
            allowed_exts=parsed["allowed_exts"],
            date_filter=parsed["date_filter"],
        ):
            k = _norm_path_key(meta["path"])
            if k not in candidates_meta:
                candidates_meta[k] = meta

    # Everything IPC fallback for older/unscoped files when folder wasn't strictly scoped
    # (or when scoped folder scan had no matches and folder wasn't explicitly constrained)
    ev_error = ""
    should_query_ev = use_everything and (not parsed["folder"])
    if should_query_ev and parsed["core_tokens"]:
        ev_queries = [" ".join(parsed["core_tokens"])]
        if q_raw and q_raw != ev_queries[0]:
            ev_queries.insert(0, q_raw)
        ev_limit = max(15, int(limit) * 4) if limit is not None else 50
        for ev_q in ev_queries[:2]:
            ev_res = win_tools.everything_search(ev_q, limit=ev_limit, sort="date_modified_desc")
            if not ev_res.get("ok"):
                ev_error = str(ev_res.get("error") or "")
                continue
            for row in ev_res.get("results") or []:
                raw_p = str(row.get("path") or "").strip()
                if not raw_p:
                    continue
                p = Path(raw_p)
                if _is_ignored_search_path(p):
                    continue
                ev_allowed, _ = is_allowed_user_file_path(
                    p,
                    extra_roots=[d for d, _ in scoped_dirs],
                )
                if not ev_allowed:
                    continue
                if parsed["allowed_exts"] is not None and p.suffix.lower() not in parsed["allowed_exts"]:
                    continue
                ok, _ = validate_local_file(p)
                if not ok:
                    continue
                try:
                    in_dl = _is_in_dir(p, dl_dir)
                    meta = _file_record_dict(p, in_downloads=in_dl)
                except OSError:
                    continue
                if parsed["date_filter"] is not None:
                    start_ts, end_ts = _local_day_bounds(parsed["date_filter"])
                    rec_ts = float(meta["recency_ts"])
                    if rec_ts < start_ts or rec_ts > end_ts:
                        continue
                k = _norm_path_key(p)
                if k not in candidates_meta:
                    candidates_meta[k] = meta

    scored: list[tuple[int, float, float, dict[str, Any]]] = []
    for meta in candidates_meta.values():
        rep = _FileRepresentation(Path(meta["path"]))
        tier, match_score = _score_candidate(rep, parsed)
        if tier <= 0:
            continue
        rec_ts = float(meta["recency_ts"])
        if parsed["wants_older"]:
            rec_sort = -rec_ts
        else:
            rec_sort = rec_ts
        scored.append((tier, match_score, rec_sort, meta))

    scored.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)
    if limit is not None:
        cap = max(1, int(limit))
        top_items = [row[3] for row in scored[:cap]]
    elif effective_full_day:
        top_items = [row[3] for row in scored]
    else:
        top_items = [row[3] for row in scored[:5]]

    if not top_items:
        err = f"No matching local file found for '{q_raw}'."
        if ev_error and not candidates_meta:
            err = f"No matching local file found for '{q_raw}' ({ev_error})."
        # Provide up to 5 recent scoped files as non-selected fallback candidates.
        # CRITICAL SAFETY: NEVER auto-select these into session working memory!
        recent_fallback = sorted(
            candidates_meta.values(),
            key=lambda m: float(m.get("recency_ts") or 0.0),
            reverse=True,
        )[:5]
        return {
            "ok": False,
            "status": "not_found",
            "query": q_raw,
            "count": 0,
            "results": [],
            "selected": None,
            "candidates": recent_fallback,
            "recent_fallback": recent_fallback,
            "date_filter": parsed["date_filter"].isoformat() if parsed["date_filter"] is not None else None,
            "full_day": effective_full_day,
            **({"timestamp_caveat": DOWNLOAD_TIMESTAMP_CAVEAT} if (parsed["folder"] == "downloads" or parsed["date_filter"] is not None) else {}),
            "error": err,
        }

    context.record_file_results(
        [Path(m["path"]) for m in top_items],
        source="local_search",
        query=q_raw,
        select_top=True,
        pin_displayed=pin_displayed,
        ttl_s=ttl_s,
        ts=now_ts,
    )
    for idx, meta in enumerate(top_items):
        meta["index"] = idx + 1

    return {
        "ok": True,
        "status": "found",
        "query": q_raw,
        "count": len(top_items),
        "total_matching": len(scored),
        "results": top_items,
        "best": top_items[0],
        "date_filter": parsed["date_filter"].isoformat() if parsed["date_filter"] is not None else None,
        "full_day": effective_full_day,
        "list_id": context.displayed_list_id if pin_displayed else "",
        "expires_at": context.displayed_expires_at if pin_displayed else 0.0,
        **({"timestamp_caveat": DOWNLOAD_TIMESTAMP_CAVEAT} if (parsed["folder"] == "downloads" or parsed["date_filter"] is not None) else {}),
        "spoken_summary": f"Found {top_items[0]['filename']}." if len(top_items) == 1 else f"Found {len(top_items)} matching files, newest is {top_items[0]['filename']}.",
    }


def resolve_local_file(
    query: str = "",
    *,
    folder: str = "",
    limit: int = 5,
    allowed_exts: Optional[frozenset[str]] = None,
    allow_ambiguous: bool = True,
    downloads_dir: Optional[Path] = None,
    desktop_dir: Optional[Path] = None,
    documents_dir: Optional[Path] = None,
    pictures_dir: Optional[Path] = None,
    screenshot_dirs: Optional[list[Path]] = None,
    pin_displayed: bool = False,
    ctx: Optional[SessionObjectContext] = None,
) -> dict[str, Any]:
    """Resolve a query, explicit path, or session reference to a single local file."""
    context = ctx if ctx is not None else SESSION_CONTEXT
    q_raw = str(query or "").strip().strip('"').strip("'")

    # 1. Session reference ("it", "that", "the second one", "the one before that")
    if is_session_reference_query(q_raw):
        ref_res = resolve_file_reference(q_raw or "it", ctx=context, allowed_exts=allowed_exts)
        if ref_res.get("ok"):
            return ref_res
        if q_raw and _ORDINAL_REF_RE.match(q_raw) or _PREVIOUS_REF_RE.match(q_raw):
            return ref_res
        # If no session reference exists and query has a type constraint like "that pdf", fall through only if explicit
        return ref_res

    # 2. Explicit filesystem path
    if _looks_like_explicit_path(q_raw):
        explicit = Path(q_raw).expanduser()
        extra_roots = [
            p
            for p in (downloads_dir, desktop_dir, documents_dir, pictures_dir, *(screenshot_dirs or ()))
            if p is not None
        ]
        allowed, deny_err = is_allowed_user_file_path(explicit, extra_roots=extra_roots)
        if not allowed:
            return {"ok": False, "status": "access_denied", "error": deny_err}
        if not explicit.exists():
            return {"ok": False, "status": "not_found", "error": f"File not found at '{q_raw}'."}
        ok, err = validate_local_file(explicit)
        if not ok:
            return {"ok": False, "status": "invalid", "error": err}
        resolved = explicit.resolve(strict=False)
        dl = Path(downloads_dir) if downloads_dir is not None else get_known_folder("downloads")
        meta = _file_record_dict(resolved, in_downloads=_is_in_dir(resolved, dl))
        context.record_selected_file(resolved, source="explicit_path")
        return {
            "ok": True,
            "status": "resolved",
            "resolution": "explicit_path",
            **meta,
        }

    # 3. Scoped discovery + multi-representation ranking
    parsed = _parse_query_constraints(q_raw, folder=folder, allowed_exts=allowed_exts)
    search_res = find_local_files(
        q_raw,
        folder=folder,
        limit=max(2, int(limit)),
        allowed_exts=allowed_exts,
        downloads_dir=downloads_dir,
        desktop_dir=desktop_dir,
        documents_dir=documents_dir,
        pictures_dir=pictures_dir,
        screenshot_dirs=screenshot_dirs,
        pin_displayed=pin_displayed,
        ctx=context,
    )
    if not search_res.get("ok"):
        out_miss: dict[str, Any] = {
            "ok": False,
            "status": search_res.get("status", "not_found"),
            "selected": None,
            "results": [],
            "error": search_res.get("error") or f"No matching file found for '{q_raw}'.",
        }
        if search_res.get("candidates"):
            out_miss["candidates"] = search_res["candidates"]
        if search_res.get("recent_fallback"):
            out_miss["recent_fallback"] = search_res["recent_fallback"]
        return out_miss

    results = search_res.get("results") or []
    if len(results) == 1:
        best = results[0]
        context.record_selected_file(best["path"], source="local_resolve")
        return {
            "ok": True,
            "status": "resolved",
            "resolution": "search_match",
            **best,
        }

    # Multiple matches: check tier/score gap or explicit recency/older modifier
    rep0 = _FileRepresentation(Path(results[0]["path"]))
    rep1 = _FileRepresentation(Path(results[1]["path"]))
    t0, s0 = _score_candidate(rep0, parsed)
    t1, s1 = _score_candidate(rep1, parsed)

    if (
        not allow_ambiguous
        or t0 > t1
        or (s0 - s1) >= 1.0
        or parsed["wants_latest"]
        or parsed["wants_older"]
        or not parsed["core_tokens"]
    ):
        best = results[0]
        context.record_selected_file(best["path"], source="local_resolve")
        return {
            "ok": True,
            "status": "resolved",
            "resolution": "latest_download" if not parsed["core_tokens"] else "search_match",
            **best,
        }

    # Genuine tie with no "latest" modifier -> ask user to disambiguate cleanly
    cands = results[: max(2, min(5, int(limit)))]
    return {
        "ok": False,
        "status": "ambiguous",
        "error": f"Found {len(cands)} matching files for '{q_raw}'; please clarify which one you want.",
        "candidates": cands,
    }


# ---------------------------------------------------------------------------
# First-Class Local File & Folder Opener (H08)
# ---------------------------------------------------------------------------

def open_local_file(
    query: str = "",
    *,
    action: str = "open",
    folder: str = "",
    downloads_dir: Optional[Path] = None,
    desktop_dir: Optional[Path] = None,
    documents_dir: Optional[Path] = None,
    pictures_dir: Optional[Path] = None,
    screenshot_dirs: Optional[list[Path]] = None,
    ctx: Optional[SessionObjectContext] = None,
) -> dict[str, Any]:
    """Open a validated local document/media file, reveal it in Explorer, or open a known folder."""
    context = ctx if ctx is not None else SESSION_CONTEXT
    act = str(action or "open").strip().lower()
    if act in {"show", "show_in_folder", "locate", "explorer"}:
        act = "reveal"
    elif act in {"open_folder", "dir", "directory"}:
        act = "folder"
    elif act not in {"open", "reveal", "folder"}:
        return {"ok": False, "action": act, "error": f"Unknown local file action: {action}"}

    q_clean = str(query or "").strip().strip('"').strip("'")

    # Auto-route known folder names when called with action="open" (e.g. "open Downloads")
    if act == "open" and not folder and q_clean:
        folder_hit = resolve_known_folder(
            q_clean,
            downloads_dir=downloads_dir,
            desktop_dir=desktop_dir,
            documents_dir=documents_dir,
            pictures_dir=pictures_dir,
        )
        if folder_hit is not None:
            act = "folder"
            folder = q_clean

    if act == "folder":
        target_name = folder or q_clean or "downloads"
        target_dir = resolve_known_folder(
            target_name,
            downloads_dir=downloads_dir,
            desktop_dir=desktop_dir,
            documents_dir=documents_dir,
            pictures_dir=pictures_dir,
        )
        if target_dir is None:
            return {"ok": False, "action": "open_folder", "error": f"Unknown folder '{target_name}'."}
        if not target_dir.is_dir():
            return {"ok": False, "action": "open_folder", "error": f"Folder does not exist: {target_dir}"}
        try:
            os.startfile(str(target_dir))
        except Exception as exc:
            return {"ok": False, "action": "open_folder", "error": f"Failed to open '{target_dir}': {exc}"}
        return {
            "ok": True,
            "action": "open_folder",
            "folder": target_name,
            "path": str(target_dir),
            "silent": True,
        }

    # Resolve target file for open / reveal
    target_query = q_clean or "it"
    resolved = resolve_local_file(
        target_query,
        folder=folder,
        allow_ambiguous=True,
        downloads_dir=downloads_dir,
        desktop_dir=desktop_dir,
        documents_dir=documents_dir,
        pictures_dir=pictures_dir,
        screenshot_dirs=screenshot_dirs,
        ctx=context,
    )
    if not resolved.get("ok"):
        out_fail: dict[str, Any] = {
            "ok": False,
            "action": "reveal_file" if act == "reveal" else "open_file",
            "status": resolved.get("status", "not_found"),
            "error": resolved.get("error") or f"Could not find '{target_query}'.",
            **({"candidates": resolved["candidates"]} if resolved.get("candidates") else {}),
        }
        if resolved.get("status") == "access_denied":
            out_fail["blocked"] = True
        return out_fail

    target_path = Path(str(resolved["path"]))
    extra_roots = [
        p
        for p in (downloads_dir, desktop_dir, documents_dir, pictures_dir, *(screenshot_dirs or ()))
        if p is not None
    ]
    allowed, deny_err = is_allowed_user_file_path(target_path, extra_roots=extra_roots)
    if not allowed:
        return {
            "ok": False,
            "action": "reveal_file" if act == "reveal" else "open_file",
            "blocked": True,
            "path": str(target_path),
            "filename": target_path.name,
            "error": deny_err,
        }
    ok, err = validate_local_file(target_path)
    if not ok:
        return {
            "ok": False,
            "action": "reveal_file" if act == "reveal" else "open_file",
            "path": str(target_path),
            "filename": target_path.name,
            "error": err,
        }

    if act == "reveal":
        try:
            subprocess.Popen(["explorer.exe", f"/select,{target_path}"])
        except Exception as exc:
            return {"ok": False, "action": "reveal_file", "path": str(target_path), "error": str(exc)}
        context.record_selected_file(target_path, source="reveal_file")
        return {
            "ok": True,
            "action": "reveal_file",
            "path": str(target_path),
            "filename": target_path.name,
            "silent": True,
        }

    # action == "open": strictly refuse executables, scripts, and shortcuts
    if target_path.suffix.lower() in _BLOCKED_EXECUTABLE_EXTS:
        return {
            "ok": False,
            "action": "open_file",
            "blocked": True,
            "path": str(target_path),
            "filename": target_path.name,
            "error": (
                f"Refused to open executable or script '{target_path.name}' as a document; "
                "use launch_app to run applications."
            ),
        }

    try:
        os.startfile(str(target_path))
    except Exception as exc:
        return {
            "ok": False,
            "action": "open_file",
            "path": str(target_path),
            "filename": target_path.name,
            "error": f"Windows failed to open '{target_path.name}': {exc}",
        }

    context.record_opened_file(target_path, source="open_local_file")
    return {
        "ok": True,
        "action": "open_file",
        "path": str(target_path),
        "filename": target_path.name,
        "silent": True,
    }


# ---------------------------------------------------------------------------
# Formatting, Honest Document Reading, and Unified Answer Payload Builder
# ---------------------------------------------------------------------------

def format_file_size(size_bytes: int | float) -> str:
    """Format byte counts into concise human-readable strings (e.g. ``840 KB``, ``2.4 MB``)."""
    n = max(0, int(size_bytes or 0))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        kb = max(1, int(round(n / 1024.0)))
        if kb >= 1024:
            return f"{n / (1024.0 * 1024.0):.1f} MB"
        return f"{kb} KB"
    if n < 1024 * 1024 * 1024:
        return f"{n / (1024.0 * 1024.0):.1f} MB"
    return f"{n / (1024.0 * 1024.0 * 1024.0):.2f} GB"


def _extract_pdf_text_optional(path: Path, *, max_pages: int = 5, max_chars: int = 4000) -> tuple[Optional[str], str, int, int]:
    """Try optional PDF extractors (``pypdf``, ``fitz``); return ``(text, reader, pages_read, total_pages)``."""
    try:
        pypdf_mod = importlib.import_module("pypdf")
    except ImportError:
        pypdf_mod = None

    if pypdf_mod is not None:
        try:
            reader = pypdf_mod.PdfReader(str(path))
            total_pages = len(reader.pages)
            limit_pages = min(total_pages, max(1, int(max_pages)))
            chunks: list[str] = []
            for i in range(limit_pages):
                chunks.append(str(reader.pages[i].extract_text() or ""))
                if sum(len(c) for c in chunks) >= max_chars:
                    break
            return "\n\n".join(chunks).strip(), "pypdf", limit_pages, total_pages
        except Exception:
            return "", "pypdf_error", 0, 0

    try:
        fitz_mod = importlib.import_module("fitz")
    except ImportError:
        fitz_mod = None

    if fitz_mod is not None:
        try:
            with fitz_mod.open(str(path)) as doc:
                total_pages = len(doc)
                limit_pages = min(total_pages, max(1, int(max_pages)))
                chunks = []
                for i in range(limit_pages):
                    chunks.append(str(doc[i].get_text("text") or ""))
                    if sum(len(c) for c in chunks) >= max_chars:
                        break
            return "\n\n".join(chunks).strip(), "fitz", limit_pages, total_pages
        except Exception:
            return "", "fitz_error", 0, 0

    return None, "", 0, 0


def read_local_document_text(
    query: str = "it",
    *,
    max_chars: int = 4000,
    max_pages: int = 5,
    ctx: Optional[SessionObjectContext] = None,
    strict_unchanged: bool = True,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Resolve a local file/ordinal and read bounded text honestly without guessing from filenames."""
    context = ctx if ctx is not None else SESSION_CONTEXT
    q = " ".join(str(query or "").split()).strip() or "it"

    if is_session_reference_query(q):
        resolved = resolve_file_reference(
            q,
            ctx=context,
            strict_unchanged=strict_unchanged,
            now_ts=now_ts,
        )
    else:
        resolved = resolve_local_file(q, ctx=context)

    if not resolved.get("ok"):
        return dict(resolved)

    path = Path(str(resolved["path"]))
    allowed, deny_err = is_allowed_user_file_path(path)
    if not allowed:
        return {
            "ok": False,
            "status": "access_denied",
            "path": str(path),
            "filename": path.name,
            "error": deny_err,
        }
    ext = path.suffix.lower()
    size_bytes = int(resolved.get("size_bytes") or path.stat().st_size)

    if ext in _READABLE_TEXT_EXTS:
        try:
            with path.open("rb") as fh:
                raw = fh.read(max(1, int(max_chars)) * 4 + 1)
            decoded = raw.decode("utf-8", errors="replace")
            truncated = len(raw) > int(max_chars) * 4 or len(decoded) > int(max_chars)
            excerpt = decoded[: max(1, int(max_chars))].strip()
            return {
                "ok": True,
                "status": "read",
                "path": str(path),
                "filename": path.name,
                "ext": ext,
                "size_bytes": size_bytes,
                "text": excerpt,
                "excerpt": excerpt,
                "truncated": truncated,
                "reader": "utf8_text",
                **({"index": resolved["index"]} if "index" in resolved else {}),
                **({"list_id": resolved["list_id"]} if "list_id" in resolved else {}),
            }
        except OSError as exc:
            return {
                "ok": False,
                "status": "read_error",
                "path": str(path),
                "filename": path.name,
                "error": f"Could not read '{path.name}': {exc}",
            }

    if ext == ".pdf":
        text, reader, pages_read, total_pages = _extract_pdf_text_optional(
            path,
            max_pages=max_pages,
            max_chars=max_chars,
        )
        if text is None:
            return {
                "ok": False,
                "status": "unreadable_pdf",
                "reason": "no_pdf_extractor",
                "path": str(path),
                "filename": path.name,
                "ext": ext,
                "size_bytes": size_bytes,
                **({"index": resolved["index"]} if "index" in resolved else {}),
                **({"list_id": resolved["list_id"]} if "list_id" in resolved else {}),
                "error": (
                    f"I found '{path.name}', but I can't read PDF text here because no PDF "
                    "extractor (pypdf or PyMuPDF) is installed. I won't guess what it talks about from its filename."
                ),
            }
        if not text:
            return {
                "ok": False,
                "status": "unreadable_pdf",
                "reason": "empty_or_scanned" if reader in {"pypdf", "fitz"} else reader,
                "path": str(path),
                "filename": path.name,
                "ext": ext,
                "size_bytes": size_bytes,
                **({"index": resolved["index"]} if "index" in resolved else {}),
                **({"list_id": resolved["list_id"]} if "list_id" in resolved else {}),
                "error": (
                    f"I opened '{path.name}', but no readable text could be extracted "
                    "(it may be scanned or image-only). I won't guess its contents from its filename."
                ),
            }
        truncated = len(text) > max_chars or (total_pages > pages_read)
        excerpt = text[:max_chars].strip()
        return {
            "ok": True,
            "status": "read",
            "path": str(path),
            "filename": path.name,
            "ext": ext,
            "size_bytes": size_bytes,
            "text": excerpt,
            "excerpt": excerpt,
            "pages_read": pages_read,
            "total_pages": total_pages,
            "truncated": truncated,
            "reader": reader,
            **({"index": resolved["index"]} if "index" in resolved else {}),
            **({"list_id": resolved["list_id"]} if "list_id" in resolved else {}),
        }

    return {
        "ok": False,
        "status": "unsupported_format",
        "path": str(path),
        "filename": path.name,
        "ext": ext,
        "size_bytes": size_bytes,
        "error": f"I can't extract text directly from '{path.name}' ({ext or 'unknown type'}).",
    }


def _count_word(n: int) -> str:
    words = {
        0: "zero",
        1: "one",
        2: "two",
        3: "three",
        4: "four",
        5: "five",
        6: "six",
        7: "seven",
        8: "eight",
        9: "nine",
        10: "ten",
    }
    return words.get(n, str(n))


def build_file_list_answer_payload(
    file_result: dict[str, Any],
    *,
    question: str = "",
    title: str = "",
    group_summary: str = "",
) -> dict[str, Any]:
    """Build BOTH the Answer View JSON payload and concise ``speech_summary`` from one result."""
    raw_items = list(file_result.get("files") or file_result.get("results") or [])
    items: list[dict[str, Any]] = []
    for idx, meta in enumerate(raw_items, start=1):
        fname = str(meta.get("filename") or meta.get("name") or Path(str(meta.get("path") or "")).name)
        size_b = int(meta.get("size_bytes") or meta.get("size") or 0)
        items.append(
            {
                "index": idx,
                "name": fname,
                "size": format_file_size(size_b),
                "detail": str(meta.get("parent_name") or ""),
                "path": str(meta.get("path") or ""),
            }
        )

    folder = str(file_result.get("folder") or "downloads").strip().lower()
    folder_label = folder.title() if folder else "Downloads"
    date_iso = str(file_result.get("date_filter") or "").strip()
    all_today = bool(file_result.get("all_today"))
    today = datetime.now().date()
    yesterday_iso = (today - timedelta(days=1)).isoformat()
    today_iso = today.isoformat()

    if all_today or date_iso == today_iso:
        day_phrase = " today"
        default_title = f"Today's {folder_label.lower()}"
    elif date_iso == yesterday_iso:
        day_phrase = " yesterday"
        default_title = f"Yesterday's {folder_label.lower()}"
    elif date_iso:
        day_phrase = f" on {date_iso}"
        default_title = f"{folder_label} ({date_iso})"
    else:
        day_phrase = ""
        default_title = f"Recent {folder_label.lower()}"

    all_pdfs = bool(items) and all(Path(it["name"]).suffix.lower() == ".pdf" for it in items)
    q_low = (question or str(file_result.get("query") or "")).lower()
    pdf_hint = all_pdfs or bool(re.search(r"\bpdfs?\b", q_low))
    if len(items) == 1:
        kind_label = "PDF" if pdf_hint else "file"
    else:
        kind_label = "PDFs" if pdf_hint else "files"

    count = len(items)
    note = str(file_result.get("timestamp_caveat") or "")
    if not note and (folder == "downloads" or date_iso):
        note = DOWNLOAD_TIMESTAMP_CAVEAT

    if count == 0:
        if folder == "downloads" and day_phrase:
            speech = f"You didn't download any {kind_label}{day_phrase}."
        else:
            speech = f"I didn't find any matching {kind_label} in {folder_label}{day_phrase}."
        short_answer = speech
        prose = speech
    elif count == 1:
        first = items[0]
        if folder == "downloads" and day_phrase:
            speech = f"You downloaded one {kind_label}{day_phrase}: {first['name']} ({first['size']}). I've put it on screen."
        else:
            speech = f"Found one {kind_label}: {first['name']} ({first['size']}). I've put it on screen."
        short_answer = f"1 {kind_label}: {first['name']} ({first['size']})"
        prose = f"Showing 1 matching file from {folder_label}{day_phrase}."
    else:
        cnt_word = _count_word(count)
        if folder == "downloads" and day_phrase:
            head = f"You downloaded {cnt_word} {kind_label}{day_phrase}."
        else:
            head = f"Found {cnt_word} {kind_label} in {folder_label}{day_phrase}."
        gs = " ".join(str(group_summary or "").split()).strip()
        if gs:
            if not gs.endswith((".", "!", "?")):
                gs += "."
            speech = f"{head} {gs} I've put them on screen."
        else:
            speech = f"{head} I've put them on screen."
        short_answer = f"{count} {kind_label} in {folder_label}{day_phrase}"
        prose = gs if gs else f"Showing {count} ordered matches from {folder_label}{day_phrase}."

    return {
        "answer_id": str(file_result.get("list_id") or f"ans_{uuid.uuid4().hex[:10]}"),
        "title": title.strip() or default_title,
        "question": str(question or file_result.get("query") or "").strip(),
        "short_answer": short_answer,
        "prose": prose,
        "items": items,
        "equations": [],
        "note": note,
        "speech_summary": speech,
        "attachment": None,
        "list_id": str(file_result.get("list_id") or ""),
        "provider": "local_files",
        "domain": "pc_files",
        "status": "ok" if count > 0 else "empty",
        "created_ts": time.time(),
        "expires_at": float(file_result.get("expires_at") or 0.0),
        "count": count,
        "total_matching": int(file_result.get("total_matching") or count),
    }


def _cli_main(argv: Optional[list[str]] = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="GIDEON Windows local files & document inspection CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List recent/date-filtered files in a local folder")
    p_list.add_argument("--folder", default="downloads", help="Folder key (downloads, desktop, documents, pictures)")
    p_list.add_argument("--date", default="", help="Date filter: today, yesterday, or YYYY-MM-DD")
    p_list.add_argument("--ext", default="", help="Optional extension filter (e.g. pdf)")
    p_list.add_argument("--query", default="", help="Optional keyword filter")
    p_list.add_argument("--limit", type=int, default=20, help="Max results (ignored when --date is set)")

    p_find = sub.add_parser("find", help="Search local files by query")
    p_find.add_argument("query", help="Search query")
    p_find.add_argument("--folder", default="", help="Optional folder scope")
    p_find.add_argument("--date", default="", help="Optional date filter")
    p_find.add_argument("--ext", default="", help="Optional extension filter")
    p_find.add_argument("--limit", type=int, default=15, help="Max results")

    p_read = sub.add_parser("read", help="Extract text from a local PDF or text document")
    p_read.add_argument("target", help="File path or search query")

    args = parser.parse_args(argv)
    if args.cmd == "list":
        exts = frozenset({f".{args.ext.lstrip('.').lower()}"}) if args.ext.strip() else None
        date_val = args.date.strip() or None
        res = list_recent_files(
            folder=args.folder or "downloads",
            limit=None if date_val else max(1, min(100, int(args.limit))),
            date_filter=date_val,
            full_day=bool(date_val),
            query=args.query or "",
            allowed_exts=exts,
            pin_displayed=False,
        )
        print(json.dumps(res, indent=2, default=str))
        return 0

    if args.cmd == "find":
        exts = frozenset({f".{args.ext.lstrip('.').lower()}"}) if args.ext.strip() else None
        date_val = args.date.strip() or None
        res = find_local_files(
            args.query,
            folder=args.folder or "",
            limit=None if date_val else max(1, min(100, int(args.limit))),
            allowed_exts=exts,
            date_filter=date_val,
            full_day=bool(date_val),
            pin_displayed=False,
        )
        print(json.dumps(res, indent=2, default=str))
        return 0

    if args.cmd == "read":
        res = read_local_document_text(args.target)
        print(json.dumps(res, indent=2, default=str))
        return 0

    return 1


if __name__ == "__main__":
    import sys as _sys

    _sys.exit(_cli_main())
