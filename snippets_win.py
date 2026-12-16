#!/usr/bin/env python3
"""Quick deterministic voice snippets backed by %LOCALAPPDATA%\\gideon-win\\snippets.json.

Never stores personal data inside the git repository.
Only expands when the utterance is an exact snippet trigger (ignoring case/punctuation)
or starts with an explicit insert prefix (``insert``, ``paste``, ``type``) followed
immediately by the trigger — never mid-sentence in conversational speech.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Optional

DEFAULT_SNIPPETS_DIR = (
    Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    / "gideon-win"
)
DEFAULT_SNIPPETS_PATH = DEFAULT_SNIPPETS_DIR / "snippets.json"
DEFAULT_WHATSAPP_CONTACTS_PATH = DEFAULT_SNIPPETS_DIR / "whatsapp_contacts.json"

_INSERT_PREFIX_RE = re.compile(r"^(insert|paste|type)\s+(.+)$", flags=re.I)

_DEFAULT_DOC_NOTE = (
    "Quick voice snippets. Personal placeholders such as 'my number', 'my email', "
    "and 'my address' are intentionally left unpopulated until you set them via "
    "`python snippets_win.py add \"my number\" \"<value>\"` or voice."
)
_SUGGESTED_TEMPLATES = ("my number", "my email", "my address")


def default_snippets_path(path: Optional[Path | str] = None) -> Path:
    if path is not None:
        return Path(path)
    env_override = os.environ.get("GIDEON_SNIPPETS_PATH", "").strip()
    if env_override:
        return Path(env_override).expanduser()
    return DEFAULT_SNIPPETS_PATH


def _norm_trigger_text(text: str) -> str:
    """Normalize case, smart apostrophes, surrounding punctuation, and whitespace."""
    s = str(text or "")
    s = s.replace("\u2019", "'").replace("\u2018", "'").replace("`", "'")
    s = " ".join(s.split()).strip()
    s = s.strip("\"'.,!?;:")
    return s.casefold()


def _trigger_match_keys(text: str) -> tuple[str, ...]:
    """Return exact-normalized and apostrophe-stripped comparison keys."""
    base = _norm_trigger_text(text)
    if not base:
        return ()
    no_punct = " ".join(re.sub(r"[^\w\s]", "", base).split())
    if no_punct and no_punct != base:
        return (base, no_punct)
    return (base,)


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(serialized)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _normalize_snippet_record(raw: Any, *, allow_empty_value: bool = False) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    trigger = " ".join(str(raw.get("trigger") or "").split()).strip()
    value = str(raw.get("value") or "").strip()
    if not trigger:
        return None
    if not value and not allow_empty_value:
        return None

    t_keys = set(_trigger_match_keys(trigger))
    raw_aliases = raw.get("aliases") or []
    aliases: list[str] = []
    seen_keys = set(t_keys)
    if isinstance(raw_aliases, (list, tuple)):
        for item in raw_aliases:
            alias = " ".join(str(item or "").split()).strip()
            if not alias:
                continue
            a_keys = _trigger_match_keys(alias)
            if not a_keys or any(k in seen_keys for k in a_keys):
                continue
            seen_keys.update(a_keys)
            aliases.append(alias)

    return {
        "trigger": trigger,
        "value": value,
        "aliases": aliases,
    }


def _read_raw_payload(target: Path) -> dict[str, Any]:
    if not target.exists():
        return {
            "version": 1,
            "_doc": _DEFAULT_DOC_NOTE,
            "unconfigured_examples": list(_SUGGESTED_TEMPLATES),
            "snippets": [],
        }
    try:
        raw_text = target.read_text(encoding="utf-8")
        data = json.loads(raw_text) if raw_text.strip() else {}
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Failed to read snippets file '{target}': {exc}") from exc

    if isinstance(data, list):
        return {
            "version": 1,
            "_doc": _DEFAULT_DOC_NOTE,
            "unconfigured_examples": list(_SUGGESTED_TEMPLATES),
            "snippets": data,
        }
    if isinstance(data, dict):
        return {
            "version": int(data.get("version") or 1),
            "_doc": str(data.get("_doc") or _DEFAULT_DOC_NOTE),
            "unconfigured_examples": list(data.get("unconfigured_examples") or _SUGGESTED_TEMPLATES),
            "snippets": list(data.get("snippets") or []),
        }
    return {
        "version": 1,
        "_doc": _DEFAULT_DOC_NOTE,
        "unconfigured_examples": list(_SUGGESTED_TEMPLATES),
        "snippets": [],
    }


def _save_payload(target: Path, snippets: list[dict[str, Any]], *, base_payload: Optional[dict[str, Any]] = None) -> None:
    payload = dict(base_payload or {})
    payload["version"] = 1
    payload.setdefault("_doc", _DEFAULT_DOC_NOTE)
    payload.setdefault("unconfigured_examples", list(_SUGGESTED_TEMPLATES))
    payload["snippets"] = snippets
    _atomic_write_json(target, payload)


def load_snippets(path: Optional[Path | str] = None) -> list[dict[str, Any]]:
    """Load all active (non-empty) voice snippets from disk."""
    target = default_snippets_path(path)
    if not target.exists():
        return []
    payload = _read_raw_payload(target)
    out: list[dict[str, Any]] = []
    for item in payload.get("snippets") or []:
        norm = _normalize_snippet_record(item, allow_empty_value=False)
        if norm is not None:
            out.append(norm)
    return out


def list_snippets(*, path: Optional[Path | str] = None) -> list[dict[str, Any]]:
    """Return all configured snippets."""
    return load_snippets(path)


def save_snippet(
    trigger: str,
    value: str,
    aliases: Optional[list[str] | tuple[str, ...]] = None,
    *,
    path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Create or update a voice snippet atomically."""
    clean_trigger = " ".join(str(trigger or "").split()).strip()
    clean_value = str(value or "").strip()
    if not clean_trigger:
        raise ValueError("Snippet trigger cannot be empty.")
    if not clean_value:
        raise ValueError("Snippet value cannot be empty.")

    target = default_snippets_path(path)
    base_payload = _read_raw_payload(target)
    existing_all = [
        norm for item in (base_payload.get("snippets") or [])
        if (norm := _normalize_snippet_record(item, allow_empty_value=True)) is not None
    ]

    trig_keys = set(_trigger_match_keys(clean_trigger))
    clean_aliases: list[str] = []
    seen_self = set(trig_keys)
    for item in aliases or []:
        alias = " ".join(str(item or "").split()).strip()
        if not alias:
            continue
        ak = _trigger_match_keys(alias)
        if ak and not any(k in seen_self for k in ak):
            seen_self.update(ak)
            clean_aliases.append(alias)

    new_record = {
        "trigger": clean_trigger,
        "value": clean_value,
        "aliases": clean_aliases,
    }

    # Check collisions with other snippets
    for existing in existing_all:
        ex_trig_keys = set(_trigger_match_keys(existing["trigger"]))
        if ex_trig_keys & trig_keys:
            continue
        ex_all_keys = set(ex_trig_keys)
        for al in existing.get("aliases") or []:
            ex_all_keys.update(_trigger_match_keys(al))
        if ex_all_keys & seen_self:
            raise ValueError(
                f"Trigger or alias conflicts with existing snippet '{existing['trigger']}'."
            )

    updated: list[dict[str, Any]] = []
    replaced = False
    for existing in existing_all:
        ex_trig_keys = set(_trigger_match_keys(existing["trigger"]))
        if ex_trig_keys & trig_keys:
            updated.append(new_record)
            replaced = True
        else:
            updated.append(existing)
    if not replaced:
        updated.append(new_record)

    _save_payload(target, updated, base_payload=base_payload)
    return new_record


def remove_snippet(trigger: str, *, path: Optional[Path | str] = None) -> bool:
    """Remove a snippet by trigger name. Returns True if removed."""
    trig_keys = set(_trigger_match_keys(trigger))
    if not trig_keys:
        return False
    target = default_snippets_path(path)
    if not target.exists():
        return False
    base_payload = _read_raw_payload(target)
    existing_all = [
        norm for item in (base_payload.get("snippets") or [])
        if (norm := _normalize_snippet_record(item, allow_empty_value=True)) is not None
    ]
    kept = [
        item for item in existing_all
        if not (set(_trigger_match_keys(item["trigger"])) & trig_keys)
    ]
    if len(kept) == len(existing_all):
        return False
    _save_payload(target, kept, base_payload=base_payload)
    return True


def expand_snippet(text: str, *, path: Optional[Path | str] = None) -> Optional[dict[str, Any]]:
    """Safely expand an utterance ONLY if it is an exact snippet trigger or explicit insert prefix.

    Allowed patterns (case-insensitive, punctuation-tolerant):
    - Exact utterance matching a trigger or alias: e.g. ``"my number"``, ``"Dad's number."``
    - Explicit insert prefix ``insert|paste|type <trigger>``: e.g. ``"insert my number"``,
      ``"paste my email"``, ``"type my address"``

    Mid-sentence conversational uses like ``"what is my email address?"`` or
    ``"I forgot my number"`` strictly return ``None``.
    """
    raw = " ".join(str(text or "").split()).strip()
    if not raw:
        return None

    snippets = load_snippets(path)
    if not snippets:
        return None

    candidates: list[tuple[str, str, str]] = []  # (norm_candidate, mode, prefix)
    candidates.append((raw, "exact", ""))

    stripped_raw = raw.strip("\"'.,!?;:")
    m = _INSERT_PREFIX_RE.match(stripped_raw)
    if m:
        prefix_word = m.group(1).casefold()
        remainder = m.group(2).strip()
        if remainder:
            candidates.append((remainder, "prefix", prefix_word))

    for cand_text, mode, prefix in candidates:
        cand_keys = set(_trigger_match_keys(cand_text))
        if not cand_keys:
            continue
        for snip in snippets:
            value = str(snip.get("value") or "").strip()
            if not value:
                continue
            triggers_to_check = [snip["trigger"], *(snip.get("aliases") or [])]
            for trig in triggers_to_check:
                if set(_trigger_match_keys(trig)) & cand_keys:
                    return {
                        "matched": True,
                        "trigger": snip["trigger"],
                        "matched_key": trig,
                        "value": value,
                        "mode": mode,
                        "prefix": prefix,
                    }
    return None


def _read_whatsapp_seed_contacts(contacts_path: Optional[Path | str]) -> list[dict[str, Any]]:
    c_path = Path(contacts_path) if contacts_path is not None else DEFAULT_WHATSAPP_CONTACTS_PATH
    if not c_path.is_file():
        return []
    try:
        data = json.loads(c_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    items = data.get("contacts") if isinstance(data, dict) else (data if isinstance(data, list) else [])
    return [it for it in (items or []) if isinstance(it, dict)]


def seed_snippets(
    *,
    path: Optional[Path | str] = None,
    contacts_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Seed snippets.json from whatsapp_contacts.json without overwriting existing entries."""
    target = default_snippets_path(path)
    base_payload = _read_raw_payload(target)
    existing_all = [
        norm for item in (base_payload.get("snippets") or [])
        if (norm := _normalize_snippet_record(item, allow_empty_value=True)) is not None
    ]

    occupied_keys: set[str] = set()
    for item in existing_all:
        occupied_keys.update(_trigger_match_keys(item["trigger"]))
        for al in item.get("aliases") or []:
            occupied_keys.update(_trigger_match_keys(al))

    contacts = _read_whatsapp_seed_contacts(contacts_path)
    seed_specs = [
        {
            "contact_keys": {"dad", "father", "papa", "pa"},
            "trigger": "dad's number",
            "aliases": ["dads number", "father's number", "papa's number"],
        },
        {
            "contact_keys": {"mom", "mother", "mama", "mummy", "mum"},
            "trigger": "mom's number",
            "aliases": ["moms number", "mother's number", "mama's number"],
        },
    ]

    added: list[str] = []
    skipped: list[str] = []

    for spec in seed_specs:
        trig_keys = set(_trigger_match_keys(spec["trigger"]))
        if occupied_keys & trig_keys:
            skipped.append(spec["trigger"])
            continue

        matched_phone = ""
        for c in contacts:
            c_names = {str(c.get("name") or "").strip().casefold()}
            c_names.update(str(a or "").strip().casefold() for a in (c.get("aliases") or []))
            if c_names & spec["contact_keys"]:
                phone = str(c.get("phone") or "").strip()
                if phone:
                    matched_phone = phone
                    break

        if not matched_phone:
            skipped.append(spec["trigger"])
            continue

        clean_aliases = [
            al for al in spec["aliases"]
            if not (set(_trigger_match_keys(al)) & occupied_keys)
        ]
        existing_all.append(
            {
                "trigger": spec["trigger"],
                "value": matched_phone,
                "aliases": clean_aliases,
            }
        )
        occupied_keys.update(trig_keys)
        for al in clean_aliases:
            occupied_keys.update(_trigger_match_keys(al))
        added.append(spec["trigger"])

    _save_payload(target, existing_all, base_payload=base_payload)
    return {
        "ok": True,
        "path": str(target),
        "added": added,
        "skipped": skipped,
        "total": len([s for s in existing_all if s.get("value")]),
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="snippets_win")
    parser.add_argument("--path", default=None, help="Override snippets.json path")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="List configured snippets")

    p_add = sub.add_parser("add", help="Add or update a snippet")
    p_add.add_argument("trigger")
    p_add.add_argument("value")
    p_add.add_argument("--aliases", default="", help="Comma-separated trigger aliases")

    p_rm = sub.add_parser("remove", help="Remove a snippet by trigger")
    p_rm.add_argument("trigger")

    p_seed = sub.add_parser("seed", help="Seed snippets from whatsapp_contacts.json")
    p_seed.add_argument("--contacts-path", default=None)

    args = parser.parse_args(argv)
    target = default_snippets_path(args.path)

    if args.cmd == "list":
        res = {"ok": True, "path": str(target), "snippets": list_snippets(path=target)}
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "add":
        aliases = [a.strip() for a in args.aliases.split(",") if a.strip()]
        saved = save_snippet(args.trigger, args.value, aliases=aliases, path=target)
        print(json.dumps({"ok": True, "path": str(target), "snippet": saved}, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "remove":
        removed = remove_snippet(args.trigger, path=target)
        res = {"ok": removed, "path": str(target), "trigger": args.trigger}
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if removed else 1

    if args.cmd == "seed":
        res = seed_snippets(path=target, contacts_path=args.contacts_path)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
