#!/usr/bin/env python3
"""Self-check script for PlainAnalog project repositories (Python 3.9+ stdlib)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

TOA_PREFIXES = ("ifc", "ckt", "tbn", "tpl", "evd", "adp", "doc", "lib", "lay")
TOA_OBJ_RE = re.compile(
    r"^(ifc|ckt|tbn|tpl|evd|adp|doc|lib|lay)_([0-9a-f]{40}|draft-[a-z0-9][a-z0-9-]*)$"
)
VALID_BACKENDS = {"ngspice", "pa-verify", "klayout", "magic", "netgen", "seancer", "custom"}
VALID_LAYOUT_BACKENDS = {"local", "seancer"}
EXPECTED_GATES = ("G0", "G1", "G2", "G3", "G4", "G5")

SKIP_DIRS = {
    ".git",
    "runs",
    "out",
    "build",
    "tmp",
    "__pycache__",
    ".pytest_cache",
    ".venv",
    "venv",
    ".cache",
}

SECRET_PATTERNS = [
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("generic_api_key", re.compile(r"(?i)\b(api[_-]?key|secret[_-]?token)\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{16,}")),
]

ABS_PATH_PATTERNS = [
    ("windows_user_path", re.compile(r"[A-Za-z]:[/\\]Users[/\\][A-Za-z0-9._-]+[/\\]")),
    ("macos_user_path", re.compile(r"/Users/[A-Za-z0-9._-]+/")),
    ("linux_home_path", re.compile(r"/home/[A-Za-z0-9._-]+/")),
]

# Standard generic POSIX system roots never treated as personal user paths.
# Additional project-specific shared roots may be declared in project.yaml under
# `check.allowed_system_roots` (never hardcoded in this template).
DEFAULT_ALLOWED_SYSTEM_ROOTS = ("/opt/", "/usr/")

# Bundled agent skill folders installed by `bootstrap.py install-skills` legitimately ship
# example `workspace.source.jsonl` / `eval-config.json` files; exempt only handoff-filename
# checks there while keeping SECRET_PATTERNS strictly active everywhere.
SKILL_HANDOFF_EXEMPT_PREFIXES = (
    ".agents/skills/",
    ".claude/skills/",
    ".codex/skills/",
)

LOCAL_HANDOFF_FILES = {"workspace.source.jsonl", "toa-run.json", "eval-config.json"}
SEALED_OBJ_RE = re.compile(r"^(?:ifc|ckt|tbn|tpl|evd|adp|doc|lib|lay)_[0-9a-f]{40}$")
SEALED_LAY_RE = re.compile(r"^lay_[0-9a-f]{40}$")


def _strip_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line.rstrip()


def _split_yaml_kv(text: str) -> tuple[str, str] | None:
    """Split a YAML `key: value` pair on the first unquoted ':' followed by whitespace or EOL."""
    in_single = False
    in_double = False
    escaped = False
    n = len(text)
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == n or text[idx + 1].isspace():
                return text[:idx], text[idx + 1 :]
    return None


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if val in ("", "~", "null"):
        return None
    if val == "true":
        return True
    if val == "false":
        return False
    if val == "[]":
        return []
    if val == "{}":
        return {}
    if (val.startswith('"') and val.endswith('"')) or (
        val.startswith("'") and val.endswith("'")
    ):
        return val[1:-1]
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in _split_flow(inner)]
    if val.startswith("{") and val.endswith("}"):
        inner = val[1:-1].strip()
        if not inner:
            return {}
        out: dict[str, Any] = {}
        for part in _split_flow(inner):
            kv = _split_yaml_kv(part)
            if kv is not None:
                k, v = kv
                out[_parse_scalar(k)] = _parse_scalar(v)
        return out
    if re.fullmatch(r"[-+]?(?:0|[1-9][0-9]*)", val):
        return int(val)
    if re.fullmatch(r"[-+]?(?:0|[1-9][0-9]*)\.[0-9]+(?:[eE][-+][0-9]+)?", val):
        return float(val)
    return val


def _split_flow(text: str) -> list[str]:
    items: list[str] = []
    cur: list[str] = []
    depth = 0
    in_single = False
    in_double = False
    for ch in text:
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
            elif ch == "," and depth == 0:
                items.append("".join(cur).strip())
                cur = []
                continue
        cur.append(ch)
    if cur:
        items.append("".join(cur).strip())
    return items


def parse_simple_yaml(text: str) -> dict[str, Any]:
    """Parse the clean block/flow YAML subset used by project.yaml and STATE.yaml."""
    raw_lines = text.splitlines()
    tokens: list[tuple[int, str]] = []
    for raw in raw_lines:
        cleaned = _strip_comment(raw)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        tokens.append((indent, cleaned.lstrip(" ")))

    def parse_block(idx: int, min_indent: int) -> tuple[Any, int]:
        if idx >= len(tokens):
            return {}, idx
        indent, content = tokens[idx]
        if content.startswith("- ") or content == "-":
            arr: list[Any] = []
            while idx < len(tokens):
                cur_indent, cur_text = tokens[idx]
                if cur_indent < min_indent or not (
                    cur_text.startswith("- ") or cur_text == "-"
                ):
                    break
                if cur_indent != indent:
                    break
                rest = cur_text[2:].strip() if cur_text.startswith("- ") else ""
                idx += 1
                if not rest:
                    if idx < len(tokens) and tokens[idx][0] > cur_indent:
                        val, idx = parse_block(idx, tokens[idx][0])
                        arr.append(val)
                    else:
                        arr.append(None)
                elif _split_yaml_kv(rest) is not None and not rest.startswith(("{", "[", "'", '"')):
                    k, v = _split_yaml_kv(rest)  # type: ignore[misc]
                    item: dict[str, Any] = {str(_parse_scalar(k)): _parse_scalar(v)}
                    while idx < len(tokens) and tokens[idx][0] > cur_indent:
                        sub_indent, sub_text = tokens[idx]
                        sub_kv = _split_yaml_kv(sub_text)
                        if sub_kv is None:
                            break
                        sk, sv = sub_kv
                        idx += 1
                        if sv.strip() == "":
                            if idx < len(tokens) and tokens[idx][0] > sub_indent:
                                sval, idx = parse_block(idx, tokens[idx][0])
                                item[str(_parse_scalar(sk))] = sval
                            else:
                                item[str(_parse_scalar(sk))] = None
                        else:
                            item[str(_parse_scalar(sk))] = _parse_scalar(sv)
                    arr.append(item)
                else:
                    arr.append(_parse_scalar(rest))
            return arr, idx

        mapping: dict[str, Any] = {}
        while idx < len(tokens):
            cur_indent, cur_text = tokens[idx]
            if cur_indent < min_indent or cur_indent != indent:
                break
            if cur_text.startswith("- "):
                break
            kv = _split_yaml_kv(cur_text)
            if kv is None:
                raise ValueError(f"Expected mapping entry, got: {cur_text!r}")
            k, v = kv
            key = str(_parse_scalar(k))
            v_strip = v.strip()
            idx += 1
            if v_strip == "":
                if idx < len(tokens) and tokens[idx][0] > cur_indent:
                    val, idx = parse_block(idx, tokens[idx][0])
                    mapping[key] = val
                elif (
                    idx < len(tokens)
                    and tokens[idx][0] == cur_indent
                    and (tokens[idx][1].startswith("- ") or tokens[idx][1] == "-")
                ):
                    val, idx = parse_block(idx, cur_indent)
                    mapping[key] = val
                else:
                    mapping[key] = None
            else:
                mapping[key] = _parse_scalar(v_strip)
        return mapping, idx

    parsed, _ = parse_block(0, 0)
    if not isinstance(parsed, dict):
        raise ValueError("Top-level YAML document must be a mapping")
    return parsed


def resolve_prefix(project: dict[str, Any] | None, cli_prefix: str | None) -> str | None:
    if cli_prefix:
        return str(Path(cli_prefix).expanduser().resolve())
    cfg = str(((project or {}).get("toolchain") or {}).get("prefix") or "").strip()
    if cfg:
        return str(Path(cfg).expanduser().resolve())
    env_home = os.environ.get("PLAIN_ANALOG_HOME")
    if env_home:
        return str(Path(env_home).expanduser().resolve())
    return None


def resolve_pdk_dir(
    root: Path,
    project: dict[str, Any] | None,
    override: str | None = None,
    prefix: str | None = None,
) -> Path | None:
    """Resolve active PDK directory with cross-host out-of-tree private PDK support.

    Precedence:
      1. Explicit CLI override (--pdk / --pdk-path)
      2. $PLAIN_ANALOG_PRIVATE_PDK_HOME/<pdk.id>
      3. ~/.plain-analog-private/pdks/<pdk.id>
      4. project.yaml -> pdk.path
      5. <prefix>/pdks/<pdk.id> (followed by $PLAIN_ANALOG_HOME, ~/.plain-analog, ../pdks)
    """
    if override:
        p = Path(override).expanduser().resolve()
        return p if p.is_dir() else None
    pdk_cfg = (project or {}).get("pdk") or {}
    pdk_id = str(pdk_cfg.get("id") or "").strip()
    configured_path = str(pdk_cfg.get("path") or "").strip()

    if pdk_id:
        priv_home = os.environ.get("PLAIN_ANALOG_PRIVATE_PDK_HOME")
        if priv_home:
            cand = Path(priv_home).expanduser() / pdk_id
            if cand.is_dir():
                return cand.resolve()
        default_priv = Path.home() / ".plain-analog-private" / "pdks" / pdk_id
        if default_priv.is_dir():
            return default_priv.resolve()

    if configured_path:
        p = Path(configured_path).expanduser()
        if not p.is_absolute():
            p = (root / p).resolve()
        if p.is_dir():
            return p.resolve()

    if not pdk_id:
        return None

    candidates: list[Path] = []
    if prefix:
        candidates.append(Path(prefix) / "pdks" / pdk_id)
    if os.environ.get("PLAIN_ANALOG_HOME"):
        candidates.append(Path(os.environ["PLAIN_ANALOG_HOME"]) / "pdks" / pdk_id)
    candidates.append(Path.home() / ".plain-analog" / "pdks" / pdk_id)
    candidates.append(root.parent / "pdks" / pdk_id)
    for cand in candidates:
        if cand.is_dir():
            return cand.resolve()
    return None


def find_tool(
    name: str, explicit: str | None = None, prefix: str | None = None
) -> str | None:
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return str(p)
        return None
    suffixes = (".exe", ".cmd", ".bat", "") if os.name == "nt" else ("",)
    search_bins: list[Path] = []
    if prefix:
        search_bins.append(Path(prefix).expanduser() / "bin")
    home_env = os.environ.get("PLAIN_ANALOG_HOME")
    if home_env:
        search_bins.append(Path(home_env).expanduser() / "bin")
    search_bins.append(Path.home() / ".plain-analog" / "bin")
    for bin_dir in search_bins:
        for suf in suffixes:
            cand = bin_dir / f"{name}{suf}"
            if cand.is_file():
                return str(cand)
    found = shutil.which(name)
    return found


def _probe_toa_flags(resolved_toa: str) -> tuple[bool, bool]:
    """Probe `toa --help` once to detect `--rnl-path` (>= 0.3.3) and `--mount` (>= 0.3.2) support."""
    try:
        proc = subprocess.run([resolved_toa, "--help"], capture_output=True, text=True, check=False)
    except OSError:
        return False, False
    help_text = (proc.stdout or "") + "\n" + (proc.stderr or "")
    return ("--rnl-path" in help_text), ("--mount" in help_text)


def resolve_pdk_pack_kind(pdk_dir: Path | None) -> str | None:
    """Return normalized `pack_kind` from `pdk.json` (e.g. 'stub', 'full'), or None if unset."""
    if not pdk_dir or not pdk_dir.is_dir():
        return None
    pdk_json = pdk_dir / "pdk.json"
    if not pdk_json.is_file():
        return None
    try:
        meta = json.loads(pdk_json.read_text(encoding="utf-8"))
        val = str(meta.get("pack_kind") or "").strip().lower()
        return val or None
    except (json.JSONDecodeError, OSError):
        return None


def _resolve_pdk_laylark_root(pdk_dir: Path | None) -> Path | None:
    """Resolve canonical @pdk Laylark root: pdk.json laylark_root -> backend/laylark (or stub/tech)."""
    if not pdk_dir or not pdk_dir.is_dir():
        return None
    pdk_json = pdk_dir / "pdk.json"
    if pdk_json.is_file():
        try:
            meta = json.loads(pdk_json.read_text(encoding="utf-8"))
            rel = (
                ((meta.get("capabilities") or {}).get("layout") or {}).get("laylark_root")
                or meta.get("laylark_root")
                or (meta.get("backend") or {}).get("laylark_root")
            )
            if isinstance(rel, str) and rel.strip():
                cand = Path(rel.strip()).expanduser()
                if not cand.is_absolute():
                    cand = (pdk_dir / cand).resolve()
                if cand.is_dir():
                    return cand.resolve()
        except (json.JSONDecodeError, OSError):
            pass
    pdk_lyk = pdk_dir / "backend" / "laylark"
    pdk_stub = pdk_lyk / "stub"
    pdk_tech = pdk_lyk / "tech"
    if resolve_pdk_pack_kind(pdk_dir) == "stub" and pdk_stub.is_dir():
        return pdk_stub.resolve()
    if pdk_lyk.is_dir() and any(pdk_lyk.glob("*.lyk")):
        return pdk_lyk.resolve()
    if pdk_tech.is_dir():
        return pdk_tech.resolve()
    if pdk_stub.is_dir():
        return pdk_stub.resolve()
    if pdk_lyk.is_dir():
        return pdk_lyk.resolve()
    return None


def _resolve_pdk_native_root(pdk_dir: Path | None) -> Path | None:
    """Resolve legacy @native Laylark root: pdk.json native_root -> backend/laylark/native."""
    if not pdk_dir or not pdk_dir.is_dir():
        return None
    pdk_json = pdk_dir / "pdk.json"
    if pdk_json.is_file():
        try:
            meta = json.loads(pdk_json.read_text(encoding="utf-8"))
            rel = (
                ((meta.get("capabilities") or {}).get("layout") or {}).get("native_root")
                or meta.get("native_root")
                or (meta.get("backend") or {}).get("native_root")
            )
            if isinstance(rel, str) and rel.strip():
                cand = Path(rel.strip()).expanduser()
                if not cand.is_absolute():
                    cand = (pdk_dir / cand).resolve()
                if cand.is_dir():
                    return cand.resolve()
        except (json.JSONDecodeError, OSError):
            pass
    default_native = pdk_dir / "backend" / "laylark" / "native"
    return default_native.resolve() if default_native.is_dir() else None


def resolve_pdk_toa_source_list(pdk_dir: Path | None) -> Path | None:
    """Resolve active PDK's TOA library list (v0.3.0 root <pdks_root>/library.source.jsonl -> legacy <pdk>/toa/library.source.jsonl)."""
    if not pdk_dir or not pdk_dir.is_dir():
        return None
    # Priority 1: pdks v0.3.0 single-root library.source.jsonl (shared across pdks repo root and <prefix>/pdks/)
    parent_list = pdk_dir.parent / "library.source.jsonl"
    if parent_list.is_file():
        return parent_list.resolve()
    # Priority 2: backwards-compatible fallback to per-PDK pdk.json -> toa.source_list or <pdk>/toa/library.source.jsonl
    pdk_json = pdk_dir / "pdk.json"
    if pdk_json.is_file():
        try:
            meta = json.loads(pdk_json.read_text(encoding="utf-8"))
            toa_meta = meta.get("toa")
            if isinstance(toa_meta, dict):
                src_rel = str(toa_meta.get("source_list") or "").strip()
                if src_rel:
                    cand = Path(src_rel).expanduser()
                    if not cand.is_absolute():
                        cand = (pdk_dir / cand).resolve()
                    if cand.is_file():
                        return cand.resolve()
                lib_rel = str(toa_meta.get("library_root") or "").strip()
                if lib_rel:
                    cand = Path(lib_rel).expanduser()
                    if not cand.is_absolute():
                        cand = (pdk_dir / cand).resolve()
                    cand_list = cand / "library.source.jsonl"
                    if cand_list.is_file():
                        return cand_list.resolve()
        except (json.JSONDecodeError, OSError):
            pass
    default_toa_list = pdk_dir / "toa" / "library.source.jsonl"
    if default_toa_list.is_file():
        return default_toa_list.resolve()
    return None


def resolve_pdk_toa_object(pdk_dir: Path | None) -> dict[str, Any] | None:
    """Resolve a standalone PDK's concrete TOA lay_<40-hex> object directory when no library.source.jsonl exists."""
    if not pdk_dir or not pdk_dir.is_dir():
        return None
    obj_id = ""
    obj_rel = ""
    lib_root_rel = "toa"
    label: str | None = None
    pdk_json = pdk_dir / "pdk.json"
    if pdk_json.is_file():
        try:
            meta = json.loads(pdk_json.read_text(encoding="utf-8"))
            toa_meta = meta.get("toa")
            if isinstance(toa_meta, dict):
                obj_id = str(toa_meta.get("laylark_tech") or "").strip()
                obj_rel = str(toa_meta.get("object_path") or "").strip()
                raw_root = str(toa_meta.get("library_root") or "").strip()
                if raw_root:
                    lib_root_rel = raw_root
                raw_label = str(toa_meta.get("label") or "").strip()
                if raw_label:
                    label = raw_label
        except (json.JSONDecodeError, OSError):
            pass

    if obj_rel:
        cand = Path(obj_rel).expanduser()
        if not cand.is_absolute():
            cand = (pdk_dir / cand).resolve()
        if cand.is_dir() and (cand / "toa.yaml").is_file():
            resolved_id = obj_id if SEALED_LAY_RE.fullmatch(obj_id) else (cand.name if SEALED_LAY_RE.fullmatch(cand.name) else "")
            if resolved_id:
                return {"object": resolved_id, "path": cand.resolve(), "label": label}

    if SEALED_LAY_RE.fullmatch(obj_id):
        for rel_base in (lib_root_rel, "toa"):
            cand = (pdk_dir / rel_base / obj_id).resolve()
            if cand.is_dir() and (cand / "toa.yaml").is_file():
                return {"object": obj_id, "path": cand.resolve(), "label": label}

    toa_dir = (pdk_dir / lib_root_rel).resolve()
    if toa_dir.is_dir():
        lay_dirs = sorted(
            d for d in toa_dir.iterdir()
            if d.is_dir() and SEALED_LAY_RE.fullmatch(d.name) and (d / "toa.yaml").is_file()
        )
        if len(lay_dirs) == 1:
            return {"object": lay_dirs[0].name, "path": lay_dirs[0].resolve(), "label": label}
    return None


def _lib_declares_external_slot(lib_dir: Path, slot: str) -> bool:
    """Return True if any lay.yaml under lib_dir declares `uses.<slot>: external`."""
    if not lib_dir.is_dir():
        return False
    slot_re = re.compile(rf"\b{re.escape(slot)}\s*:\s*['\"]?external['\"]?\b")
    for dpath, dnames, fnames in os.walk(lib_dir):
        dnames[:] = [d for d in dnames if d not in SKIP_DIRS]
        if "lay.yaml" not in fnames:
            continue
        ly_path = Path(dpath) / "lay.yaml"
        try:
            txt = ly_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        try:
            data = parse_simple_yaml(txt)
            uses = data.get("uses")
            if isinstance(uses, dict):
                if str(uses.get(slot) or "").strip().lower() == "external":
                    return True
                continue
        except Exception:
            pass
        uncommented = "\n".join(line.split("#", 1)[0] for line in txt.splitlines())
        if slot_re.search(uncommented):
            return True
    return False


def _lib_missing_concrete_lay_refs(lib_dir: Path) -> list[str]:
    """Return concrete sealed lay_<40-hex> refs declared under lib_dir that are not present inside lib_dir."""
    if not lib_dir.is_dir():
        return []
    present: set[str] = set()
    referenced: set[str] = set()
    for dpath, dnames, fnames in os.walk(lib_dir):
        kept: list[str] = []
        for d in dnames:
            if d in SKIP_DIRS or d.startswith("."):
                continue
            if TOA_OBJ_RE.match(d):
                present.add(d)
                kept.append(d)
            else:
                kept.append(d)
        dnames[:] = kept
        if "lay.yaml" not in fnames:
            continue
        cur_dir = Path(dpath)
        ly_path = cur_dir / "lay.yaml"
        try:
            ly_data = parse_simple_yaml(ly_path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            ly_data = {}
        uses = ly_data.get("uses")
        if isinstance(uses, dict):
            for val in uses.values():
                sval = str(val or "").strip()
                if SEALED_LAY_RE.fullmatch(sval):
                    referenced.add(sval)
        techmap = ly_data.get("techmap")
        if isinstance(techmap, dict):
            for tm_entry in techmap.values():
                if isinstance(tm_entry, dict):
                    src = tm_entry.get("source")
                    if isinstance(src, dict):
                        sobj = str(src.get("object") or "").strip()
                        if SEALED_LAY_RE.fullmatch(sobj):
                            referenced.add(sobj)
        toa_path = cur_dir / "toa.yaml"
        if toa_path.is_file():
            try:
                toa_data = parse_simple_yaml(toa_path.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                toa_data = {}
            deps = toa_data.get("dependencies")
            if isinstance(deps, dict):
                toa_deps = deps.get("toa")
                if isinstance(toa_deps, list):
                    for dep in toa_deps:
                        sdep = str(dep or "").strip()
                        if SEALED_LAY_RE.fullmatch(sdep):
                            referenced.add(sdep)
    return sorted(ref for ref in referenced if ref not in present)


def check_repo(
    root: Path,
    toa_bin: str | None,
    rnl_bin: str | None,
    laylark_bin: str | None,
    prefix: str | None = None,
    *,
    pdk_override: str | None = None,
    all_sealed_rnl: bool = False,
    strict_rnl: bool = False,
) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    unchecked: list[dict[str, str]] = []
    checks: dict[str, Any] = {}

    # 1. .gitattributes
    ga = root / ".gitattributes"
    if not ga.is_file():
        errors.append("Missing root .gitattributes (must contain '* -text').")
    else:
        raw_ga = ga.read_bytes()
        if b"\r" in raw_ga:
            errors.append(".gitattributes contains CR bytes; must use LF only.")
        lines_ga = [ln.strip() for ln in raw_ga.decode("utf-8").splitlines()]
        if "* -text" not in lines_ga:
            errors.append(".gitattributes does not contain '* -text'.")
        checks["gitattributes"] = {"ok": "* -text" in lines_ga and b"\r" not in raw_ga}

    # 2. .gitignore
    gi = root / ".gitignore"
    required_ignores = [
        "runs/",
        "workspace.source.jsonl",
        "toa-run.json",
        "eval-config.json",
        "*.raw",
        "*.tar.gz",
    ]
    if not gi.is_file():
        errors.append("Missing root .gitignore.")
    else:
        gi_lines = {ln.strip() for ln in gi.read_text(encoding="utf-8").splitlines()}
        missing_gi = [item for item in required_ignores if item not in gi_lines]
        if missing_gi:
            errors.append(f".gitignore missing required entries: {', '.join(missing_gi)}")
        checks["gitignore"] = {"ok": not missing_gi, "missing": missing_gi}

    # 3. AGENTS.md (< 150 lines)
    agents = root / "AGENTS.md"
    if not agents.is_file():
        errors.append("Missing AGENTS.md.")
    else:
        line_count = len(agents.read_text(encoding="utf-8").splitlines())
        if line_count >= 150:
            errors.append(f"AGENTS.md has {line_count} lines; must be strictly < 150 lines.")
        checks["agents_md"] = {"ok": line_count < 150, "lines": line_count}

    # 4. Core docs
    required_docs = [
        "README.md",
        "LICENSE",
        "PROJECT_BRIEF.md",
        "docs/00-toolchain-and-setup.md",
        "docs/01-pdk-and-devices.md",
        "docs/02-multi-session-workflow.md",
        "docs/03-stage-gates-and-guardrails.md",
        "docs/04-review-and-reporting.md",
    ]
    missing_docs = [d for d in required_docs if not (root / d).is_file()]
    if missing_docs:
        errors.append(f"Missing required docs: {', '.join(missing_docs)}")
    checks["docs"] = {"ok": not missing_docs, "missing": missing_docs}

    # 5. project.yaml
    proj_path = root / "project.yaml"
    proj: dict[str, Any] | None = None
    if not proj_path.is_file():
        errors.append("Missing project.yaml.")
    else:
        try:
            proj = parse_simple_yaml(proj_path.read_text(encoding="utf-8"))
            if proj.get("schema") != "plain-analog-project/1":
                errors.append(
                    f"project.yaml schema must be 'plain-analog-project/1', got {proj.get('schema')!r}."
                )
            for req in ("name", "title", "toolchain", "pdk", "execution"):
                if req not in proj:
                    errors.append(f"project.yaml missing required key '{req}'.")
            pdk = proj.get("pdk")
            if not isinstance(pdk, dict) or not pdk.get("id"):
                errors.append("project.yaml pdk.id must be a non-empty string.")
            elif pdk.get("maturity") is not None and pdk.get("maturity") not in ("placeholder", "release"):
                errors.append(
                    f"project.yaml pdk.maturity={pdk.get('maturity')!r} must be 'placeholder' or 'release'."
                )
            exe = proj.get("execution")
            if isinstance(exe, dict):
                for stage in ("simulator", "drc", "lvs", "pex"):
                    cfg = exe.get(stage)
                    if not isinstance(cfg, dict):
                        errors.append(f"project.yaml execution.{stage} must be a mapping.")
                        continue
                    backend = cfg.get("backend")
                    if backend not in VALID_BACKENDS:
                        errors.append(
                            f"project.yaml execution.{stage}.backend={backend!r} not in {sorted(VALID_BACKENDS)}."
                        )
                if "layout" in exe and exe.get("layout") is not None:
                    lay_cfg = exe.get("layout")
                    if not isinstance(lay_cfg, dict):
                        errors.append("project.yaml execution.layout must be a mapping.")
                    else:
                        lay_backend = lay_cfg.get("backend")
                        if lay_backend is not None and lay_backend not in VALID_LAYOUT_BACKENDS:
                            errors.append(
                                f"project.yaml execution.layout.backend={lay_backend!r} not in {sorted(VALID_LAYOUT_BACKENDS)}."
                            )
            checks["project_yaml"] = {"ok": True, "pdk": (pdk or {}).get("id")}
        except Exception as exc:
            errors.append(f"Failed to parse project.yaml: {exc}")
            checks["project_yaml"] = {"ok": False}

    # 6. STATE.yaml
    state_path = root / "STATE.yaml"
    if not state_path.is_file():
        errors.append("Missing STATE.yaml.")
    else:
        try:
            state = parse_simple_yaml(state_path.read_text(encoding="utf-8"))
            if state.get("schema") != "plain-analog-state/1":
                errors.append(
                    f"STATE.yaml schema must be 'plain-analog-state/1', got {state.get('schema')!r}."
                )
            cur_gate = state.get("current_gate")
            if cur_gate not in EXPECTED_GATES:
                errors.append(f"STATE.yaml current_gate={cur_gate!r} not in G0..G5.")
            gates = state.get("gates")
            if not isinstance(gates, dict):
                errors.append("STATE.yaml gates must be a mapping.")
            else:
                missing_gates = [g for g in EXPECTED_GATES if g not in gates]
                if missing_gates:
                    errors.append(f"STATE.yaml missing gates: {', '.join(missing_gates)}")
            for req in ("tracks", "sealed_objects", "triage_log", "open_risks"):
                if req not in state:
                    errors.append(f"STATE.yaml missing required key '{req}'.")
            checks["state_yaml"] = {"ok": True, "current_gate": cur_gate}
        except Exception as exc:
            errors.append(f"Failed to parse STATE.yaml: {exc}")
            checks["state_yaml"] = {"ok": False}

    # 7. specs/targets.yaml
    targets_path = root / "specs" / "targets.yaml"
    if not targets_path.is_file():
        errors.append("Missing specs/targets.yaml.")
    else:
        try:
            targets = parse_simple_yaml(targets_path.read_text(encoding="utf-8"))
            if targets.get("schema") != "plain-analog-targets/1":
                errors.append(
                    f"specs/targets.yaml schema must be 'plain-analog-targets/1', got {targets.get('schema')!r}."
                )
            if not isinstance(targets.get("metrics"), dict) or not targets["metrics"]:
                errors.append("specs/targets.yaml must define a non-empty 'metrics' mapping.")
            checks["targets_yaml"] = {"ok": True}
        except Exception as exc:
            errors.append(f"Failed to parse specs/targets.yaml: {exc}")
            checks["targets_yaml"] = {"ok": False}

    # 8. Secret, absolute path, and handoff leakage scan
    check_cfg = (proj or {}).get("check") if isinstance((proj or {}).get("check"), dict) else {}
    raw_allowed_roots = check_cfg.get("allowed_system_roots") or []
    allowed_system_roots: list[str] = list(DEFAULT_ALLOWED_SYSTEM_ROOTS)
    if isinstance(raw_allowed_roots, list):
        for entry in raw_allowed_roots:
            norm = str(entry or "").strip().replace("\\", "/")
            if norm:
                if not norm.endswith("/"):
                    norm += "/"
                allowed_system_roots.append(norm)
    elif raw_allowed_roots:
        errors.append("project.yaml check.allowed_system_roots must be a list of path prefixes.")

    raw_archived = check_cfg.get("archived_paths") or []
    archived_prefixes: list[str] = []
    if isinstance(raw_archived, list):
        for entry in raw_archived:
            norm = str(entry or "").strip().replace("\\", "/").lstrip("./")
            if norm:
                archived_prefixes.append(norm)
    elif raw_archived:
        errors.append("project.yaml check.archived_paths must be a list of repo-relative path prefixes.")

    def _is_archived_rel(rel_posix: str) -> bool:
        for pfx in archived_prefixes:
            if pfx.endswith("/"):
                if rel_posix.startswith(pfx):
                    return True
            elif rel_posix == pfx or rel_posix.startswith(pfx + "/"):
                return True
        return False

    def _is_allowed_system_path(matched_text: str) -> bool:
        norm = matched_text.replace("\\", "/")
        return any(norm.startswith(root_pfx) for root_pfx in allowed_system_roots)

    leak_hits: list[str] = []
    archived_path_notes: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        rel_dir = Path(dirpath).relative_to(root)
        for fname in filenames:
            # Skip linked Git worktree '.git' pointer files (e.g. 'gitdir: ...')
            if fname == ".git":
                continue
            fpath = Path(dirpath) / fname
            rel_str = (rel_dir / fname).as_posix()
            if fname in LOCAL_HANDOFF_FILES and not rel_str.startswith(SKILL_HANDOFF_EXEMPT_PREFIXES):
                leak_hits.append(f"Local handoff file present in workspace: {rel_str}")
            if fpath.suffix.lower() in {".png", ".jpg", ".svg", ".gds", ".oas", ".zip", ".gz", ".exe"}:
                continue
            try:
                text = fpath.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for label, pat in SECRET_PATTERNS:
                if pat.search(text):
                    leak_hits.append(f"Potential secret ({label}) in {rel_str}")
            # Avoid false positives on this script's own regex definitions
            if rel_str != "scripts/check_project.py":
                is_archived = _is_archived_rel(rel_str)
                for label, pat in ABS_PATH_PATTERNS:
                    disallowed = any(not _is_allowed_system_path(m.group(0)) for m in pat.finditer(text))
                    if disallowed:
                        if is_archived:
                            archived_path_notes.append(f"{rel_str} ({label})")
                        else:
                            leak_hits.append(f"Hardcoded user path ({label}) in {rel_str}")
    if leak_hits:
        errors.extend(leak_hits)
    for note in archived_path_notes:
        warnings.append(f"Archived historical path string noted (non-blocking): {note}")
    checks["leak_scan"] = {
        "ok": not leak_hits,
        "findings": len(leak_hits),
        "archived_path_notes": len(archived_path_notes),
    }

    # 9. TOA directory hygiene & LF checks (supports both flat toa-lib/ and nested paths.toa_lib)
    toa_roots: list[Path] = []
    toa_objects: list[Path] = []
    configured_toa_lib = str(((proj or {}).get("paths") or {}).get("toa_lib") or "toa-lib").strip()
    scan_bases: list[Path] = []
    for cand_base in (root / configured_toa_lib, root / "toa-lib"):
        if cand_base.is_dir() and cand_base.resolve() not in {b.resolve() for b in scan_bases}:
            scan_bases.append(cand_base)
    examples_dir = root / "examples"
    if examples_dir.is_dir():
        for child in sorted(examples_dir.iterdir()):
            if child.is_dir() and child.resolve() not in {b.resolve() for b in scan_bases}:
                scan_bases.append(child)

    def _discover_toa_objects(base_dir: Path) -> list[Path]:
        discovered: list[Path] = []
        for dpath, dnames, _ in os.walk(base_dir):
            dnames.sort()
            kept: list[str] = []
            for dname in dnames:
                if dname in SKIP_DIRS or dname.startswith("."):
                    continue
                cand = Path(dpath) / dname
                if TOA_OBJ_RE.match(dname):
                    discovered.append(cand)
                    # Do not recurse inside a TOA object directory
                else:
                    kept.append(dname)
            dnames[:] = kept
        return discovered

    for base in scan_bases:
        if not base.is_dir():
            continue
        found_in_base = _discover_toa_objects(base)
        if found_in_base:
            toa_roots.append(base)
            toa_objects.extend(found_in_base)

    hygiene_errors: list[str] = []
    for obj in toa_objects:
        rel_obj = obj.relative_to(root).as_posix()
        obj_prefix = obj.name.split("_", 1)[0]
        if not (obj / "toa.yaml").is_file():
            hygiene_errors.append(f"TOA object missing toa.yaml: {rel_obj}")
        for sub_dir, sub_dirs, sub_files in os.walk(obj):
            for entry in sub_dirs + sub_files:
                if entry.startswith("."):
                    hygiene_errors.append(
                        f"Dotfile/dotdir '{entry}' forbidden inside TOA object {rel_obj}"
                    )
        yaml_files = [obj / "toa.yaml"]
        type_yaml = obj / f"{obj_prefix}.yaml"
        if type_yaml.is_file():
            yaml_files.append(type_yaml)
        for yf in yaml_files:
            if not yf.is_file():
                continue
            raw = yf.read_bytes()
            if raw.startswith(b"\xef\xbb\xbf"):
                hygiene_errors.append(f"UTF-8 BOM forbidden in {yf.relative_to(root).as_posix()}")
            if b"\r" in raw:
                hygiene_errors.append(f"CR byte forbidden in {yf.relative_to(root).as_posix()} (LF only)")
            if not raw.endswith(b"\n"):
                hygiene_errors.append(f"Missing trailing LF in {yf.relative_to(root).as_posix()}")

    if hygiene_errors:
        errors.extend(hygiene_errors)
    checks["toa_hygiene"] = {
        "ok": not hygiene_errors,
        "objects_checked": len(toa_objects),
    }

    # 9b. RNL & symbol.rnl coverage check across ifc, ckt (form: transistor), and tbn objects
    rnl_coverage_issues: list[str] = []
    ifc_checked = 0
    ckt_transistor_checked = 0
    ckt_non_transistor_skipped = 0
    tbn_checked = 0
    netlist_exts = {".sp", ".scs", ".cir", ".spi"}

    for obj in toa_objects:
        rel_obj = obj.relative_to(root).as_posix()
        obj_prefix = obj.name.split("_", 1)[0]
        if obj_prefix == "ifc":
            ifc_checked += 1
            sym_name = "symbol.rnl"
            ifc_yaml = obj / "ifc.yaml"
            if ifc_yaml.is_file():
                try:
                    ifc_data = parse_simple_yaml(ifc_yaml.read_text(encoding="utf-8"))
                    if isinstance(ifc_data.get("symbol"), str) and ifc_data["symbol"].strip():
                        sym_name = ifc_data["symbol"].strip()
                except Exception:
                    pass
            if not (obj / sym_name).is_file():
                rnl_coverage_issues.append(f"Missing {sym_name} in ifc object: {rel_obj}")
        elif obj_prefix == "ckt":
            ckt_yaml = obj / "ckt.yaml"
            ckt_form = ""
            declared_netlists: list[str] = []
            if ckt_yaml.is_file():
                try:
                    ckt_data = parse_simple_yaml(ckt_yaml.read_text(encoding="utf-8"))
                    ckt_form = str(ckt_data.get("form") or "").strip().lower()
                    raw_nl = (ckt_data.get("files") or {}).get("netlist")
                    if isinstance(raw_nl, list):
                        declared_netlists = [str(x).strip() for x in raw_nl if str(x).strip()]
                except Exception:
                    pass
            if ckt_form != "transistor":
                ckt_non_transistor_skipped += 1
                continue
            ckt_transistor_checked += 1
            nl_paths = [
                obj / rel_nl
                for rel_nl in declared_netlists
                if Path(rel_nl).suffix.lower() in netlist_exts
            ]
            if not nl_paths and not declared_netlists:
                nl_paths = sorted(p for ext in ("*.sp", "*.scs", "*.cir") for p in obj.rglob(ext))
            for nlp in nl_paths:
                if not nlp.is_file():
                    continue
                try:
                    txt = nlp.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                if "@RNL" not in txt:
                    rnl_coverage_issues.append(
                        f"Missing @RNL schematic records in ckt (form: transistor) netlist: "
                        f"{nlp.relative_to(root).as_posix()}"
                    )
        elif obj_prefix == "tbn":
            tbn_checked += 1
            tbn_yaml = obj / "tbn.yaml"
            declared_netlists = []
            if tbn_yaml.is_file():
                try:
                    tbn_data = parse_simple_yaml(tbn_yaml.read_text(encoding="utf-8"))
                    raw_nl = (tbn_data.get("files") or {}).get("netlist")
                    if isinstance(raw_nl, list):
                        declared_netlists = [str(x).strip() for x in raw_nl if str(x).strip()]
                except Exception:
                    pass
            nl_paths = [
                obj / rel_nl
                for rel_nl in declared_netlists
                if Path(rel_nl).suffix.lower() in netlist_exts
            ]
            if not nl_paths and not declared_netlists:
                nl_paths = sorted(p for ext in ("*.sp", "*.scs", "*.cir") for p in obj.rglob(ext))
            for nlp in nl_paths:
                if not nlp.is_file():
                    continue
                try:
                    txt = nlp.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                if "@RNL" not in txt:
                    rnl_coverage_issues.append(
                        f"Missing @RNL schematic records in tbn netlist: {nlp.relative_to(root).as_posix()}"
                    )

    if rnl_coverage_issues:
        if strict_rnl:
            errors.extend(rnl_coverage_issues)
        else:
            warnings.extend(rnl_coverage_issues)
    checks["rnl_coverage"] = {
        "ok": not rnl_coverage_issues,
        "strict": strict_rnl,
        "ifc_checked": ifc_checked,
        "ckt_transistor_checked": ckt_transistor_checked,
        "ckt_non_transistor_skipped": ckt_non_transistor_skipped,
        "tbn_checked": tbn_checked,
        "missing": rnl_coverage_issues,
    }

    effective_prefix = resolve_prefix(proj, prefix)
    pdk_dir = resolve_pdk_dir(root, proj, pdk_override, effective_prefix)
    pdk_pack_kind = resolve_pdk_pack_kind(pdk_dir)
    if isinstance(checks.get("project_yaml"), dict):
        checks["project_yaml"]["pdk_pack_kind"] = pdk_pack_kind
    pdk_id = str(((proj or {}).get("pdk") or {}).get("id") or "").strip()
    rnl_symbols_dir: Path | None = None
    pdk_symbol_packages: set[str] = set()
    if pdk_dir and (pdk_dir / "frontend" / "symbols").is_dir():
        rnl_symbols_dir = (pdk_dir / "frontend" / "symbols").resolve()
        for rnl_pkg_file in sorted(rnl_symbols_dir.glob("*.rnl")):
            try:
                pkg_txt = rnl_pkg_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for m_pkg in re.findall(r'@PACKAGE\s*\(\s*name\s*=\s*"([^"]+)"', pkg_txt):
                pdk_symbol_packages.add(m_pkg)

    # 10. Optional live `toa verify --types --json`
    resolved_toa = find_tool("toa", toa_bin, effective_prefix)
    if resolved_toa:
        has_rnl_path, has_mount = _probe_toa_flags(resolved_toa)
        toa_rnl_paths: list[str] = []
        if has_rnl_path:
            if rnl_symbols_dir:
                toa_rnl_paths.append(str(rnl_symbols_dir))
            if pdk_dir and (pdk_dir / "stdcells" / "symbols.rnl").is_file():
                toa_rnl_paths.append(str((pdk_dir / "stdcells").resolve()))
        pdk_laylark_root = _resolve_pdk_laylark_root(pdk_dir) if has_mount else None
        pdk_native_root = _resolve_pdk_native_root(pdk_dir) if has_mount else None
        pdk_toa_source_list = resolve_pdk_toa_source_list(pdk_dir)
        pdk_toa_object = resolve_pdk_toa_object(pdk_dir) if pdk_toa_source_list is None else None

        toa_results: list[dict[str, Any]] = []
        reported_mounts: list[str] = []
        reported_workspaces: list[str] = []
        for lib_dir in toa_roots:
            lib_mounts: list[str] = []
            if has_mount and pdk_laylark_root is not None and _lib_declares_external_slot(lib_dir, "pdk"):
                lib_mounts.append(f"pdk={pdk_laylark_root}")
            if has_mount and pdk_native_root is not None and _lib_declares_external_slot(lib_dir, "native"):
                lib_mounts.append(f"native={pdk_native_root}")
            for m_spec in lib_mounts:
                if m_spec not in reported_mounts:
                    reported_mounts.append(m_spec)

            lib_workspaces: list[str] = []
            missing_lay_refs = _lib_missing_concrete_lay_refs(lib_dir)
            if missing_lay_refs and pdk_dir is not None:
                if pdk_toa_source_list is not None:
                    ws_str = str(pdk_toa_source_list)
                    lib_workspaces.append(ws_str)
                    legacy_list = (pdk_dir / "toa" / "library.source.jsonl").resolve()
                    if legacy_list.is_file() and legacy_list != pdk_toa_source_list.resolve():
                        try:
                            pdk_list_txt = pdk_toa_source_list.read_text(encoding="utf-8", errors="replace")
                        except OSError:
                            pdk_list_txt = ""
                        if any(ref not in pdk_list_txt for ref in missing_lay_refs):
                            lib_workspaces.append(str(legacy_list))
                elif pdk_toa_object is not None:
                    lib_workspaces.append(str(Path(pdk_toa_object["path"]).parent.resolve()))
            for ws_item in lib_workspaces:
                if ws_item not in reported_workspaces:
                    reported_workspaces.append(ws_item)

            cmd = [
                resolved_toa,
                "--offline",
                "--no-workspace",
            ]
            for ws_item in lib_workspaces:
                cmd.extend(["-w", ws_item])
            cmd.extend(["verify", "--types"])
            for m_spec in lib_mounts:
                cmd.extend(["--mount", m_spec])
            for r_path in toa_rnl_paths:
                cmd.extend(["--rnl-path", r_path])
            cmd.extend(["--json", str(lib_dir)])
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            final_rec: dict[str, Any] | None = None
            diags: list[dict[str, Any]] = []
            for line in proc.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("kind") == "result":
                    final_rec = rec
                elif rec.get("kind") == "diag" and rec.get("level") in ("error", "warning"):
                    diags.append(rec)
            rel_lib = lib_dir.relative_to(root).as_posix()
            ok_flag = proc.returncode == 0 and bool(final_rec and final_rec.get("ok"))
            toa_results.append(
                {
                    "library": rel_lib,
                    "ok": ok_flag,
                    "errors": (final_rec or {}).get("errors", 1 if not ok_flag else 0),
                    "warnings": (final_rec or {}).get("warnings", 0),
                    "unchecked": (final_rec or {}).get("unchecked", []),
                }
            )
            if not ok_flag:
                errors.append(f"toa verify --types failed on {rel_lib}: {diags or proc.stderr.strip()}")
        checks["toa_verify"] = {
            "tool": resolved_toa,
            "pdk_pack_kind": pdk_pack_kind,
            "rnl_paths": toa_rnl_paths,
            "mounts": reported_mounts,
            "workspaces": reported_workspaces,
            "libraries": toa_results,
        }
    else:
        unchecked.append({"what": "toa verify --types", "why": "toa binary not found on PATH or PLAIN_ANALOG_HOME"})

    # 11. Optional live `rnl check` (Format 3 hierarchical library.rnl.json + standalone files)
    resolved_rnl = find_tool("rnl", rnl_bin, effective_prefix)
    rnl_manifests: list[Path] = []
    seen_manifests: set[Path] = set()
    for cand_m in [root / "library.rnl.json", *(b / "library.rnl.json" for b in scan_bases)]:
        if cand_m.is_file():
            rm = cand_m.resolve()
            if rm not in seen_manifests:
                seen_manifests.add(rm)
                rnl_manifests.append(rm)
    manifest_files: set[Path] = set()
    manifest_cover_counts: dict[Path, int] = {}
    rnl_results: list[dict[str, Any]] = []

    def _rnl_has_issues(proc: subprocess.CompletedProcess[str]) -> tuple[bool, str]:
        combined = (proc.stdout + "\n" + proc.stderr).strip()
        has_bad = proc.returncode != 0 or bool(
            re.search(r"(?i)\b(error|violation|warning)\b", combined)
            and not re.search(r"(?i)0\s+errors?.*0\s+violations?.*0\s+warnings?", combined)
        )
        m_err = re.search(r"(?i)\berror[s]?:\s*(\d+)|\b(\d+)\s+error", combined)
        m_vio = re.search(r"(?i)\bviolation[s]?:\s*(\d+)|\b(\d+)\s+violation", combined)
        m_warn = re.search(r"(?i)\bwarning[s]?:\s*(\d+)|\b(\d+)\s+warning", combined)
        if proc.returncode == 0 and (m_err or m_vio or m_warn):
            n_err = int((m_err.group(1) or m_err.group(2)) if m_err else 0)
            n_vio = int((m_vio.group(1) or m_vio.group(2)) if m_vio else 0)
            n_warn = int((m_warn.group(1) or m_warn.group(2)) if m_warn else 0)
            has_bad = (n_err + n_vio + n_warn) > 0
        return has_bad, combined

    def _is_standalone_rnl_package(pkg_name: str) -> bool:
        low = pkg_name.lower()
        if low.startswith("rnl-std-") or low.startswith("pdk-"):
            return True
        if pkg_name in pdk_symbol_packages:
            return True
        if pdk_id and low.startswith(pdk_id.lower()):
            return True
        if low.startswith(("mock", "sky130", "gf180")):
            return True
        return False

    for mf_path in rnl_manifests:
        m_count = 0
        try:
            mdata = json.loads(mf_path.read_text(encoding="utf-8"))
            files_obj = mdata.get("files")
            if isinstance(files_obj, dict):
                for key, item in files_obj.items():
                    rel_p = (
                        (item.get("src") or item.get("path"))
                        if isinstance(item, dict)
                        else (item if isinstance(item, str) else None)
                    ) or (key if isinstance(key, str) else None)
                    if rel_p:
                        manifest_files.add((mf_path.parent / rel_p).resolve())
                        m_count += 1
            elif isinstance(files_obj, list):
                for item in files_obj:
                    rel_p = (
                        (item.get("src") or item.get("path"))
                        if isinstance(item, dict)
                        else (item if isinstance(item, str) else None)
                    )
                    if rel_p:
                        manifest_files.add((mf_path.parent / rel_p).resolve())
                        m_count += 1
        except Exception:
            pass
        manifest_cover_counts[mf_path] = m_count

    rnl_files: list[Path] = []
    historical_sealed_skipped = 0
    cross_object_skipped = 0
    has_root_manifest = (root / "library.rnl.json").is_file()
    for base in scan_bases:
        if not base.is_dir():
            continue
        base_has_manifest = has_root_manifest or (base / "library.rnl.json").is_file()
        for ext in ("*.sp", "*.scs", "*.cir"):
            for sp in sorted(base.rglob(ext)):
                if sp.resolve() in manifest_files:
                    continue
                rel_parts = sp.relative_to(base).parts
                if (
                    base_has_manifest
                    and not all_sealed_rnl
                    and any(SEALED_OBJ_RE.match(part) for part in rel_parts)
                ):
                    historical_sealed_skipped += 1
                    continue
                try:
                    content = sp.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                if "@RNL" not in content:
                    continue
                # Testbench netlists instantiate DUT ifc/ckt symbols across TOA objects;
                # validate them via Format 3 library.rnl.json (toa export rnl), not standalone rnl check.
                if any(part.startswith("tbn_") and TOA_OBJ_RE.match(part) for part in rel_parts):
                    cross_object_skipped += 1
                    continue
                # Files importing cross-object hierarchical packages (beyond rnl-std-* / active PDK)
                # must be checked via Format 3 library.rnl.json or `toa ckt check`, not standalone.
                pkgs = re.findall(r'@USE-PACKAGE\s*\(\s*name\s*=\s*"([^"]+)"', content)
                if any(not _is_standalone_rnl_package(p) for p in pkgs):
                    cross_object_skipped += 1
                    continue
                rnl_files.append(sp)

    if resolved_rnl and (rnl_manifests or rnl_files):
        for mf_path in rnl_manifests:
            rel_mf = mf_path.relative_to(root).as_posix()
            mf_entries: list[str] = []
            try:
                mdata_chk = json.loads(mf_path.read_text(encoding="utf-8"))
                raw_ent = mdata_chk.get("entries")
                if isinstance(raw_ent, list):
                    mf_entries = [str(e).strip() for e in raw_ent if isinstance(e, str) and str(e).strip()]
            except Exception:
                pass
            if len(mf_entries) > 1:
                all_entries_ok = True
                last_rc = 0
                for ent in mf_entries:
                    m_cmd = [resolved_rnl, "check", "--manifest", str(mf_path), "--entry", ent, "--offline"]
                    proc = subprocess.run(m_cmd, capture_output=True, text=True, check=False)
                    has_bad, combined = _rnl_has_issues(proc)
                    if has_bad:
                        all_entries_ok = False
                        last_rc = proc.returncode or 1
                        errors.append(f"rnl check --manifest {rel_mf} --entry {ent} reported issues:\n{combined}")
                rnl_results.append(
                    {
                        "file": rel_mf,
                        "mode": "manifest",
                        "manifest_files": manifest_cover_counts.get(mf_path, 0),
                        "entries_checked": mf_entries,
                        "ok": all_entries_ok,
                        "returncode": 0 if all_entries_ok else last_rc,
                    }
                )
            else:
                m_cmd = [resolved_rnl, "check", "--manifest", str(mf_path), "--offline"]
                proc = subprocess.run(m_cmd, capture_output=True, text=True, check=False)
                has_bad, combined = _rnl_has_issues(proc)
                rnl_results.append(
                    {
                        "file": rel_mf,
                        "mode": "manifest",
                        "manifest_files": manifest_cover_counts.get(mf_path, 0),
                        "ok": not has_bad,
                        "returncode": proc.returncode,
                    }
                )
                if has_bad:
                    errors.append(f"rnl check --manifest {rel_mf} reported issues:\n{combined}")
        for sp in rnl_files:
            rnl_cmd = [resolved_rnl, "check", str(sp)]
            if rnl_symbols_dir:
                rnl_cmd.extend(["--path", str(rnl_symbols_dir)])
            proc = subprocess.run(rnl_cmd, capture_output=True, text=True, check=False)
            has_bad, combined = _rnl_has_issues(proc)
            rel_sp = sp.relative_to(root).as_posix()
            rnl_results.append({"file": rel_sp, "mode": "standalone", "ok": not has_bad, "returncode": proc.returncode})
            if has_bad:
                errors.append(f"rnl check reported issues on {rel_sp}:\n{combined}")
        checks["rnl_check"] = {
            "tool": resolved_rnl,
            "pdk_symbols_path": str(rnl_symbols_dir) if rnl_symbols_dir else None,
            "historical_sealed_skipped": historical_sealed_skipped,
            "cross_object_skipped": cross_object_skipped,
            "files": rnl_results,
        }
    elif rnl_manifests or rnl_files:
        unchecked.append({"what": "rnl check", "why": "rnl binary not found on PATH or PLAIN_ANALOG_HOME"})

    # 12. Optional live `laylark check` on standalone .lyk files (external-slot files noted in unchecked)
    resolved_laylark = find_tool("laylark", laylark_bin, effective_prefix)
    lyk_files: list[Path] = []
    for base in scan_bases:
        if base.is_dir():
            lyk_files.extend(sorted(base.rglob("*.lyk")))
    if resolved_laylark and lyk_files:
        lyk_results: list[dict[str, Any]] = []
        for lf in lyk_files:
            text = lf.read_text(encoding="utf-8")
            rel_lf = lf.relative_to(root).as_posix()
            if 'load("@' in text or "load('@" in text:
                unchecked.append(
                    {
                        "what": f"laylark check {rel_lf}",
                        "why": "uses @slot mount; check after toa lay assemble",
                    }
                )
                continue
            proc = subprocess.run(
                [resolved_laylark, "check", str(lf), "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            ok_lyk = proc.returncode == 0
            lyk_results.append({"file": rel_lf, "ok": ok_lyk, "returncode": proc.returncode})
            if not ok_lyk:
                errors.append(f"laylark check failed on {rel_lf}: {(proc.stdout + proc.stderr).strip()}")
        checks["laylark_check"] = {"tool": resolved_laylark, "files": lyk_results}
    elif lyk_files:
        unchecked.append({"what": "laylark check", "why": "laylark binary not found on PATH or PLAIN_ANALOG_HOME"})

    return {
        "schema": "plain-analog-project-check/1",
        "ok": len(errors) == 0,
        "root": str(root),
        "errors": errors,
        "warnings": warnings,
        "unchecked": unchecked,
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate PlainAnalog project structure, configs, TOA hygiene, and RNL/Laylark checks."
    )
    parser.add_argument(
        "--root",
        default=str(Path(__file__).resolve().parent.parent),
        help="Repository root directory (default: parent of scripts/).",
    )
    parser.add_argument(
        "--prefix",
        default=None,
        help="PlainAnalog toolchain prefix (contains bin/ and pdks/).",
    )
    parser.add_argument(
        "--pdk",
        "--pdk-path",
        dest="pdk_path",
        default=None,
        help="Override PDK pack directory (takes precedence over private/project PDK resolution).",
    )
    parser.add_argument("--toa", default=None, help="Explicit path to toa binary.")
    parser.add_argument("--rnl", default=None, help="Explicit path to rnl binary.")
    parser.add_argument("--laylark", default=None, help="Explicit path to laylark binary.")
    parser.add_argument(
        "--all-sealed-rnl",
        action="store_true",
        help="Also run standalone rnl check on historical sealed TOA objects outside library.rnl.json.",
    )
    parser.add_argument(
        "--strict-rnl",
        action="store_true",
        help="Promote missing ifc/symbol.rnl and missing @RNL in ckt (form: transistor) / tbn netlists from warnings to errors.",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    args = parser.parse_args(argv)

    result = check_repo(
        Path(args.root).resolve(),
        args.toa,
        args.rnl,
        args.laylark,
        args.prefix,
        pdk_override=args.pdk_path,
        all_sealed_rnl=args.all_sealed_rnl,
        strict_rnl=args.strict_rnl,
    )

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        status = "PASS" if result["ok"] else "FAIL"
        print(f"PlainAnalog project check: {status}")
        print(f"  Root: {result['root']}")
        agents_info = result["checks"].get("agents_md")
        if agents_info:
            print(f"  AGENTS.md: {agents_info['lines']} lines (<150)")
        hygiene = result["checks"].get("toa_hygiene")
        if hygiene:
            print(f"  TOA objects scanned: {hygiene['objects_checked']}")
        if "toa_verify" in result["checks"]:
            for lib in result["checks"]["toa_verify"]["libraries"]:
                print(
                    f"  toa verify {lib['library']}: ok={lib['ok']} errors={lib['errors']} warnings={lib['warnings']}"
                )
        if "rnl_check" in result["checks"]:
            for item in result["checks"]["rnl_check"]["files"]:
                print(f"  rnl check {item['file']}: ok={item['ok']}")
        if "laylark_check" in result["checks"]:
            for item in result["checks"]["laylark_check"]["files"]:
                print(f"  laylark check {item['file']}: ok={item['ok']}")
        for item in result["unchecked"]:
            print(f"  [unchecked] {item['what']}: {item['why']}")
        for warn in result["warnings"]:
            print(f"  [warning] {warn}")
        for err in result["errors"]:
            print(f"  [ERROR] {err}")

    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
