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

LOCAL_HANDOFF_FILES = {"workspace.source.jsonl", "toa-run.json", "eval-config.json"}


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
            if ":" in part:
                k, v = part.split(":", 1)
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
                elif ":" in rest and not rest.startswith(("{", "[", "'", '"')):
                    k, v = rest.split(":", 1)
                    item: dict[str, Any] = {k.strip(): _parse_scalar(v)}
                    while idx < len(tokens) and tokens[idx][0] > cur_indent:
                        sub_indent, sub_text = tokens[idx]
                        if ":" not in sub_text:
                            break
                        sk, sv = sub_text.split(":", 1)
                        idx += 1
                        if sv.strip() == "":
                            if idx < len(tokens) and tokens[idx][0] > sub_indent:
                                sval, idx = parse_block(idx, tokens[idx][0])
                                item[sk.strip()] = sval
                            else:
                                item[sk.strip()] = None
                        else:
                            item[sk.strip()] = _parse_scalar(sv)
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
            if ":" not in cur_text:
                raise ValueError(f"Expected mapping entry, got: {cur_text!r}")
            k, v = cur_text.split(":", 1)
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
    if override:
        p = Path(override).expanduser().resolve()
        return p if p.is_dir() else None
    pdk_cfg = (project or {}).get("pdk") or {}
    pdk_id = str(pdk_cfg.get("id") or "").strip()
    configured_path = str(pdk_cfg.get("path") or "").strip()
    if configured_path:
        p = Path(configured_path).expanduser()
        if not p.is_absolute():
            p = (root / p).resolve()
        return p if p.is_dir() else None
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


def check_repo(
    root: Path,
    toa_bin: str | None,
    rnl_bin: str | None,
    laylark_bin: str | None,
    prefix: str | None = None,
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
    leak_hits: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        rel_dir = Path(dirpath).relative_to(root)
        for fname in filenames:
            fpath = Path(dirpath) / fname
            rel_str = (rel_dir / fname).as_posix()
            if fname in LOCAL_HANDOFF_FILES:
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
                for label, pat in ABS_PATH_PATTERNS:
                    if pat.search(text):
                        leak_hits.append(f"Hardcoded user path ({label}) in {rel_str}")
    if leak_hits:
        errors.extend(leak_hits)
    checks["leak_scan"] = {"ok": not leak_hits, "findings": len(leak_hits)}

    # 9. TOA directory hygiene & LF checks
    toa_roots: list[Path] = []
    toa_objects: list[Path] = []
    scan_bases = [root / "toa-lib"]
    examples_dir = root / "examples"
    if examples_dir.is_dir():
        for child in sorted(examples_dir.iterdir()):
            if child.is_dir():
                scan_bases.append(child)

    for base in scan_bases:
        if not base.is_dir():
            continue
        found_in_base = [
            child for child in sorted(base.iterdir()) if child.is_dir() and TOA_OBJ_RE.match(child.name)
        ]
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

    effective_prefix = resolve_prefix(proj, prefix)
    pdk_dir = resolve_pdk_dir(root, proj, None, effective_prefix)
    rnl_symbols_dir: Path | None = None
    if pdk_dir and (pdk_dir / "frontend" / "symbols").is_dir():
        rnl_symbols_dir = (pdk_dir / "frontend" / "symbols").resolve()

    # 10. Optional live `toa verify --types --json`
    resolved_toa = find_tool("toa", toa_bin, effective_prefix)
    if resolved_toa:
        toa_results: list[dict[str, Any]] = []
        for lib_dir in toa_roots:
            cmd = [
                resolved_toa,
                "--offline",
                "--no-workspace",
                "verify",
                "--types",
                "--json",
                str(lib_dir),
            ]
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
        checks["toa_verify"] = {"tool": resolved_toa, "libraries": toa_results}
    else:
        unchecked.append({"what": "toa verify --types", "why": "toa binary not found on PATH or PLAIN_ANALOG_HOME"})

    # 11. Optional live `rnl check`
    resolved_rnl = find_tool("rnl", rnl_bin, effective_prefix)
    rnl_files: list[Path] = []
    for base in scan_bases:
        if not base.is_dir():
            continue
        for ext in ("*.sp", "*.scs", "*.cir"):
            for sp in sorted(base.rglob(ext)):
                try:
                    content = sp.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                if "@RNL" in content:
                    rnl_files.append(sp)

    if resolved_rnl and rnl_files:
        rnl_results: list[dict[str, Any]] = []
        for sp in rnl_files:
            rnl_cmd = [resolved_rnl, "check", str(sp)]
            if rnl_symbols_dir:
                rnl_cmd.extend(["--path", str(rnl_symbols_dir)])
            proc = subprocess.run(rnl_cmd, capture_output=True, text=True, check=False)
            combined = (proc.stdout + "\n" + proc.stderr).strip()
            has_bad = proc.returncode != 0 or bool(
                re.search(r"(?i)\b(error|violation|warning)\b", combined)
                and not re.search(r"(?i)0\s+errors?.*0\s+violations?.*0\s+warnings?", combined)
            )
            # Parse explicit counts if printed by rnl 0.7.0
            m_err = re.search(r"(?i)\berror[s]?:\s*(\d+)|\b(\d+)\s+error", combined)
            m_vio = re.search(r"(?i)\bviolation[s]?:\s*(\d+)|\b(\d+)\s+violation", combined)
            m_warn = re.search(r"(?i)\bwarning[s]?:\s*(\d+)|\b(\d+)\s+warning", combined)
            if proc.returncode == 0 and (m_err or m_vio or m_warn):
                n_err = int((m_err.group(1) or m_err.group(2)) if m_err else 0)
                n_vio = int((m_vio.group(1) or m_vio.group(2)) if m_vio else 0)
                n_warn = int((m_warn.group(1) or m_warn.group(2)) if m_warn else 0)
                has_bad = (n_err + n_vio + n_warn) > 0
            rel_sp = sp.relative_to(root).as_posix()
            rnl_results.append({"file": rel_sp, "ok": not has_bad, "returncode": proc.returncode})
            if has_bad:
                errors.append(f"rnl check reported issues on {rel_sp}:\n{combined}")
        checks["rnl_check"] = {
            "tool": resolved_rnl,
            "pdk_symbols_path": str(rnl_symbols_dir) if rnl_symbols_dir else None,
            "files": rnl_results,
        }
    elif rnl_files:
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
                        "why": "uses external @slot mount; check after toa lay assemble with --mount",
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
    parser.add_argument("--toa", default=None, help="Explicit path to toa binary.")
    parser.add_argument("--rnl", default=None, help="Explicit path to rnl binary.")
    parser.add_argument("--laylark", default=None, help="Explicit path to laylark binary.")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    args = parser.parse_args(argv)

    result = check_repo(Path(args.root).resolve(), args.toa, args.rnl, args.laylark, args.prefix)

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
