#!/usr/bin/env python3
"""Thin PlainAnalog flow runner driven by project.yaml (Python 3.9+ stdlib).

Supports:
  - sim:    Assemble a TOA tpl test run, dispatch ngspice / seancer / custom,
            and optionally execute analysis.entry (--allow-analyze) into an
            evidence summary JSON.
  - layout: Assemble a TOA lay layout run (mounting external @pdk when declared),
            execute Laylark deep check, full build with
            --check-level full --fail-on violation,unchecked, and offline
            laylark assert replay in a disjoint output directory.
  - verify: Run headless read-only DRC, LVS, and/or 2.5D RC PEX via
            `pa-verify drc|lvs|pex --pdk <pdk> ... --json` (with backwards-compatible
            `klayout` / `seancer` / `custom` support) against an assembled portable
            TOA ckt netlist.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

# Reuse the stdlib YAML parser, prefix/PDK lookup, and tool discovery from check_project.py
sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_project import (  # noqa: E402
    find_tool,
    parse_simple_yaml,
    resolve_pdk_dir,
    resolve_pdk_pack_kind,
    resolve_pdk_toa_object,
    resolve_pdk_toa_source_list,
    resolve_prefix,
)

CONVERTER_VERSION = "plain-analog-run-flow/1"
TOA_FILE_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}$")
SEALED_LAY_RE = re.compile(r"^lay_[0-9a-f]{40}$")
SEALED_CKT_RE = re.compile(r"^ckt_[0-9a-f]{40}$")
SEALED_IFC_RE = re.compile(r"^ifc_[0-9a-f]{40}$")
SEALED_ANY_RE = re.compile(r"^(?:ifc|ckt|tbn|tpl|evd|adp|doc|lib|lay)_[0-9a-f]{40}$")


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _file_md5(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()
RESERVED_WIN_STEMS = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(10)),
    *(f"lpt{i}" for i in range(10)),
}


def load_project(root: Path) -> dict[str, Any]:
    proj_file = root / "project.yaml"
    if not proj_file.is_file():
        raise FileNotFoundError(f"project.yaml not found in {root}")
    return parse_simple_yaml(proj_file.read_text(encoding="utf-8"))


def make_run_dir(root: Path, project: dict[str, Any], subcmd: str, run_id: str | None) -> Path:
    runs_rel = str((project.get("paths") or {}).get("runs") or "runs")
    runs_base = root / runs_rel
    if not run_id:
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
        run_id = f"{subcmd}-{ts}"
    run_dir = (runs_base / run_id).resolve()
    if run_dir.exists() and any(run_dir.iterdir()):
        raise FileExistsError(
            f"Run directory already exists and is non-empty: {run_dir}. "
            "Pass a fresh --run-id to keep runs idempotent."
        )
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


def _is_valid_toa_filename(name: str) -> bool:
    if not TOA_FILE_NAME_RE.match(name) or name.endswith("."):
        return False
    stem = name.split(".", 1)[0].lower()
    return stem not in RESERVED_WIN_STEMS


def _resolve_toa_object_dir(root: Path, lib_dir: Path, obj_ref: str) -> Path | None:
    """Resolve a TOA object directory across flat toa-lib/ or nested multi-subsystem trees."""
    direct = lib_dir / obj_ref
    if direct.is_dir():
        return direct.resolve()
    cand_root = root / obj_ref
    if cand_root.is_dir():
        return cand_root.resolve()

    index_candidates: list[Path] = []
    for cand_idx in (root / "library.source.jsonl", lib_dir / "library.source.jsonl"):
        if cand_idx.is_file() and cand_idx.resolve() not in {p.resolve() for p in index_candidates}:
            index_candidates.append(cand_idx)

    for src_idx in index_candidates:
        base_dir = src_idx.parent
        for raw in src_idx.read_text(encoding="utf-8", errors="replace").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if rec.get("object") != obj_ref:
                continue
            if rec.get("path"):
                p = (base_dir / str(rec["path"])).resolve()
                if p.is_dir():
                    return p
            for src in rec.get("sources") or []:
                if isinstance(src, dict) and src.get("local"):
                    p = (base_dir / str(src["local"])).resolve()
                    if p.is_dir():
                        return p

    if lib_dir.is_dir():
        for match in sorted(lib_dir.rglob(obj_ref)):
            if match.is_dir() and (match / "toa.yaml").is_file():
                return match.resolve()
    return None


def _normalize_seancer_corner(section: str, corner_map: dict[str, Any] | None = None) -> str:
    """Normalize multi-section model corner names (e.g. tt_5, stat_mis_5) to canonical corner tags."""
    raw = section.strip()
    if not raw:
        return raw
    if isinstance(corner_map, dict):
        if raw in corner_map:
            return str(corner_map[raw]).strip()
        raw_low = raw.lower()
        for k, v in corner_map.items():
            if str(k).strip().lower() == raw_low:
                return str(v).strip()
    low = raw.lower()
    if low.startswith("stat_mis"):
        return "tt"
    m = re.match(r"^(tt|ff|ss|sf|fs)(?:_.*)?$", low)
    if m:
        return m.group(1)
    return raw


def _collect_tpl_model_files(tpl_dir: Path | None) -> list[str]:
    """Collect unique model filenames declared in tpl.yaml configs/tests or toa.yaml dependencies."""
    if not tpl_dir or not tpl_dir.is_dir():
        return []
    found: list[str] = []
    seen: set[str] = set()

    def _add(raw_name: Any) -> None:
        name = str(raw_name or "").strip()
        if not name or name in seen or not _is_valid_toa_filename(name):
            return
        seen.add(name)
        found.append(name)

    def _scan_models(models_obj: Any) -> None:
        if not isinstance(models_obj, list):
            return
        for entry in models_obj:
            if isinstance(entry, dict) and entry.get("file"):
                _add(entry["file"])
            elif isinstance(entry, str):
                _add(entry)

    tpl_yaml = tpl_dir / "tpl.yaml"
    if tpl_yaml.is_file():
        try:
            tpl_data = parse_simple_yaml(tpl_yaml.read_text(encoding="utf-8"))
            _scan_models(tpl_data.get("models"))
            configs = tpl_data.get("configs")
            if isinstance(configs, dict):
                for cfg_val in configs.values():
                    if isinstance(cfg_val, dict):
                        _scan_models(cfg_val.get("models"))
            tests = tpl_data.get("tests")
            if isinstance(tests, dict):
                for t_val in tests.values():
                    if isinstance(t_val, dict):
                        _scan_models(t_val.get("models"))
        except Exception:
            pass

    toa_yaml = tpl_dir / "toa.yaml"
    if toa_yaml.is_file():
        try:
            toa_data = parse_simple_yaml(toa_yaml.read_text(encoding="utf-8"))
            deps = toa_data.get("dependencies")
            if isinstance(deps, dict):
                _scan_models(deps.get("file"))
        except Exception:
            pass

    return found


def _resolve_run_ref(
    run_path_arg: str,
    *,
    key: str,
    summary_files: tuple[str, ...],
    nested_stage: str | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Read a remote ref (e.g. layout_ref or pex_ref) from a prior run directory or summary JSON."""
    cand = Path(run_path_arg).expanduser().resolve()
    files_to_try: list[Path] = []
    if cand.is_file():
        files_to_try.append(cand)
    elif cand.is_dir():
        for fname in summary_files:
            p = cand / fname
            if p.is_file():
                files_to_try.append(p)
    for fpath in files_to_try:
        try:
            data = json.loads(fpath.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if not isinstance(data, dict):
            continue
        val = data.get(key)
        if not val and nested_stage and isinstance(data.get(nested_stage), dict):
            val = data[nested_stage].get(key)
        if not val and isinstance(data.get("remote"), dict):
            val = data["remote"].get(key)
        if isinstance(val, str) and val.strip():
            return val.strip(), data
    return None, None


def write_workspace_list(
    run_dir: Path,
    pdk_dir: Path | None,
    root: Path | None = None,
    *,
    external: bool = True,
    extra_model_files: list[str] | None = None,
    lib_dir: Path | None = None,
) -> Path:
    """Create a TOA 0.3 Spec 5.1 compliant workspace.source.jsonl outside library directories.

    Places the file under `<tempdir>/plain-analog-ws/` when `external=True` so `toa` honors
    machine-local `file` and `include` lines even when the repository root holds
    `library.source.jsonl`. When `external=False` (for example, writing a project-root
    `workspace.source.jsonl` outside `toa-lib/`), includes relative POSIX `local` paths for
    project libraries under the workspace directory and POSIX paths for external PDK TOA lists.
    """
    tag = hashlib.sha1(str(run_dir.resolve()).encode("utf-8")).hexdigest()[:8]
    if external:
        ws_dir = Path(tempfile.gettempdir()) / "plain-analog-ws"
        ws_dir.mkdir(parents=True, exist_ok=True)
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", run_dir.name)
        ws_path = ws_dir / f"{safe_name}-{tag}.workspace.source.jsonl"
    else:
        ws_path = run_dir / "workspace.source.jsonl"

    ws_base = ws_path.parent.resolve()
    lines = [json.dumps({"toa": "source/2"})]
    seen_includes: set[Path] = set()

    def _add_include(src_list_path: Path | None) -> None:
        if src_list_path is None or not src_list_path.is_file():
            return
        resolved = src_list_path.resolve()
        if resolved in seen_includes:
            return
        seen_includes.add(resolved)
        inc_dir = resolved.parent
        if inc_dir != ws_base and ws_base in inc_dir.parents:
            local_ref = inc_dir.relative_to(ws_base).as_posix()
        else:
            local_ref = inc_dir.as_posix()
        lines.append(
            json.dumps(
                {
                    "include": resolved.name,
                    "sources": [{"local": local_ref}],
                }
            )
        )

    # 1. Active PDK TOA library list (v0.3.0 root <pdks_root>/library.source.jsonl -> legacy <pdk>/toa/library.source.jsonl)
    #    or standalone single-object source/2 record (<pdk_posix>/toa/lay_<40-hex>) when unpacked in isolation
    pdk_toa_src = resolve_pdk_toa_source_list(pdk_dir)
    if pdk_toa_src is not None:
        _add_include(pdk_toa_src)
    else:
        pdk_toa_obj = resolve_pdk_toa_object(pdk_dir)
        if pdk_toa_obj is not None:
            obj_path = Path(pdk_toa_obj["path"]).resolve()
            if obj_path != ws_base and ws_base in obj_path.parents:
                obj_local = obj_path.relative_to(ws_base).as_posix()
            else:
                obj_local = obj_path.as_posix()
            lines.append(
                json.dumps(
                    {
                        "object": pdk_toa_obj["object"],
                        "sources": [{"local": obj_local}],
                    }
                )
            )

    # 2. Project root and library source lists (root/library.source.jsonl, lib_dir/library.source.jsonl, toa-lib/library.source.jsonl)
    if root is not None:
        _add_include(root / "library.source.jsonl")
    if lib_dir is not None:
        _add_include(lib_dir / "library.source.jsonl")
    elif root is not None:
        _add_include(root / "toa-lib" / "library.source.jsonl")

    seen_names: set[str] = set()
    if pdk_dir and pdk_dir.is_dir():
        models_dir = pdk_dir / "frontend" / "models"
        if models_dir.is_dir():
            candidates: list[tuple[int, str, Path]] = []
            for mf in models_dir.rglob("*"):
                if not mf.is_file():
                    continue
                rel = mf.relative_to(models_dir)
                if any(part.startswith(".") for part in rel.parts):
                    continue
                if not _is_valid_toa_filename(mf.name):
                    continue
                candidates.append((len(rel.parts), rel.as_posix(), mf))
            candidates.sort(key=lambda item: (item[0], item[1]))
            for _, _, mf in candidates:
                if mf.name in seen_names:
                    continue
                seen_names.add(mf.name)
                lines.append(
                    json.dumps({"file": mf.name, "path": mf.resolve().as_posix()})
                )
    if extra_model_files:
        stub_models_dir = Path(tempfile.gettempdir()) / "plain-analog-stub-models" / tag
        for fname in extra_model_files:
            if not _is_valid_toa_filename(fname) or fname in seen_names:
                continue
            stub_models_dir.mkdir(parents=True, exist_ok=True)
            placeholder_f = stub_models_dir / fname
            placeholder_f.write_bytes(b"")
            seen_names.add(fname)
            lines.append(
                json.dumps({"file": fname, "path": placeholder_f.resolve().as_posix()})
            )
    ws_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return ws_path


def run_cmd(
    cmd: list[str],
    cwd: Path,
    dry_run: bool,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    if dry_run:
        return {"cmd": cmd, "cwd": str(cwd), "dry_run": True, "returncode": 0, "stdout": "", "stderr": ""}
    proc_env = dict(os.environ)
    proc_env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    if env:
        proc_env.update(env)
    proc = subprocess.run(cmd, cwd=str(cwd), env=proc_env, capture_output=True, text=True, check=False)
    return {
        "cmd": cmd,
        "cwd": str(cwd),
        "dry_run": False,
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def resolve_pdk_maturity(project: dict[str, Any], pdk_dir: Path | None) -> str:
    cfg_val = str((project.get("pdk") or {}).get("maturity") or "").strip().lower()
    if cfg_val in ("placeholder", "release"):
        return cfg_val
    if pdk_dir and (pdk_dir / "pdk.json").is_file():
        try:
            meta = json.loads((pdk_dir / "pdk.json").read_text(encoding="utf-8"))
            val = str(meta.get("maturity") or "").strip().lower()
            if val in ("placeholder", "release"):
                return val
        except (json.JSONDecodeError, OSError):
            pass
    return "release"


def _apply_pdk_maturity_to_eval_config(eval_cfg: Path, pdk_maturity: str) -> Path:
    """Declare maturity='placeholder' on mounted @pdk / @native roots without mutating eval-config.json."""
    if pdk_maturity != "placeholder" or not eval_cfg.is_file():
        return eval_cfg
    cfg = json.loads(eval_cfg.read_text(encoding="utf-8"))
    roots = cfg.get("roots")
    if not isinstance(roots, dict):
        return eval_cfg
    entry_root = cfg.get("entry_root")
    pdk_root_ids: set[str] = set()
    for root_spec in roots.values():
        if isinstance(root_spec, dict):
            mounts = root_spec.get("mounts")
            if isinstance(mounts, dict):
                for slot in ("pdk", "native"):
                    if isinstance(mounts.get(slot), str):
                        pdk_root_ids.add(mounts[slot])
    for slot in ("pdk", "native"):
        if slot in roots and slot != entry_root:
            pdk_root_ids.add(slot)
    changed = False
    for rid in pdk_root_ids:
        target = roots.get(rid)
        if isinstance(target, dict) and target.get("maturity") != "placeholder":
            target["maturity"] = "placeholder"
            changed = True
    if not changed:
        return eval_cfg
    # Write a sibling config so TOA's written SHA-256 digest of eval-config.json remains intact
    placeholder_cfg = eval_cfg.parent / "eval-config.placeholder.json"
    placeholder_cfg.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8", newline="\n")
    return placeholder_cfg


def _snippet(text: str, limit: int = 2000) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    head = limit // 2
    tail = limit - head - 25
    return f"{cleaned[:head]}\n... [truncated] ...\n{cleaned[-tail:]}"


def resolve_laylark_pdk_root(pdk_dir: Path | None) -> Path | None:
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


def resolve_laylark_native_root(pdk_dir: Path | None) -> Path | None:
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


def _lay_uses_external_slot(lay_yaml_text: str, slot: str) -> bool:
    """Return True if lay.yaml declares `uses.<slot>: external`."""
    if not lay_yaml_text.strip():
        return False
    try:
        data = parse_simple_yaml(lay_yaml_text)
        uses = data.get("uses")
        if isinstance(uses, dict):
            return str(uses.get(slot) or "").strip().lower() == "external"
    except Exception:
        pass
    uncommented = "\n".join(line.split("#", 1)[0] for line in lay_yaml_text.splitlines())
    return bool(re.search(rf"\b{re.escape(slot)}\s*:\s*['\"]?external['\"]?\b", uncommented))


def _needs_lang_switch(
    args: argparse.Namespace, root: Path, lib_dir: Path, sim_cfg: dict[str, Any]
) -> bool:
    """Detect whether toa tpl assemble should pass --lang-switch for Spectre or mixed-dialect runs."""
    if getattr(args, "lang_switch", False):
        return True
    dialect = str(sim_cfg.get("dialect") or "").strip().lower()
    job_type = str(sim_cfg.get("job_type") or "").strip().lower()
    cmd_name = str(sim_cfg.get("command") or "").strip().lower()
    if dialect == "spectre" or "spectre" in job_type or "spectre" in cmd_name:
        return True

    tpl_dir = _resolve_toa_object_dir(root, lib_dir, str(args.tpl))
    tpl_yaml = (tpl_dir / "tpl.yaml") if tpl_dir else (lib_dir / str(args.tpl) / "tpl.yaml")
    if not tpl_yaml.is_file():
        return False
    try:
        tpl_data = parse_simple_yaml(tpl_yaml.read_text(encoding="utf-8"))
    except Exception:
        return False

    configs = tpl_data.get("configs")
    if not isinstance(configs, dict):
        return False
    selected_prefix = str(args.test).split("/", 1)[0] if getattr(args, "test", None) else None
    for cfg_name, cfg_val in configs.items():
        if selected_prefix and cfg_name != selected_prefix:
            continue
        if not isinstance(cfg_val, dict):
            continue
        tbn_name = cfg_val.get("tbn")
        dut_name = cfg_val.get("dut")
        tbn_exts: set[str] = set()
        dut_exts: set[str] = set()
        tbn_dir = _resolve_toa_object_dir(root, lib_dir, tbn_name) if isinstance(tbn_name, str) else None
        if tbn_dir and (tbn_dir / "tbn.yaml").is_file():
            try:
                tbn_data = parse_simple_yaml((tbn_dir / "tbn.yaml").read_text(encoding="utf-8"))
                for sim in tbn_data.get("simulators") or []:
                    if isinstance(sim, dict) and "spectre" in str(sim.get("name") or "").lower():
                        return True
                netlists = (tbn_data.get("files") or {}).get("netlist") or []
                for nf in netlists:
                    ext = Path(str(nf)).suffix.lower()
                    if ext == ".scs":
                        return True
                    if ext:
                        tbn_exts.add(ext)
            except Exception:
                pass
        dut_dir = _resolve_toa_object_dir(root, lib_dir, dut_name) if isinstance(dut_name, str) else None
        if dut_dir and (dut_dir / "ckt.yaml").is_file():
            try:
                ckt_data = parse_simple_yaml((dut_dir / "ckt.yaml").read_text(encoding="utf-8"))
                netlists = (ckt_data.get("files") or {}).get("netlist") or []
                for nf in netlists:
                    ext = Path(str(nf)).suffix.lower()
                    if ext:
                        dut_exts.add(ext)
            except Exception:
                pass
        if tbn_exts and dut_exts and ((".scs" in dut_exts) != (".scs" in tbn_exts)):
            return True
    return False


def _flatten_spice_includes(top_path: Path, out_path: Path) -> Path:
    """Expand local .include/.inc directives into a single SPICE/CDL file for flat LVS readers."""
    inc_re = re.compile(r'^\s*\.inc(?:lude)?\s+["\']?([^"\'\s]+)["\']?', re.IGNORECASE)
    seen: set[Path] = set()

    def _collect(path: Path) -> list[str]:
        resolved = path.resolve()
        if resolved in seen:
            return []
        seen.add(resolved)
        lines: list[str] = []
        for line in resolved.read_text(encoding="utf-8", errors="replace").splitlines():
            m = inc_re.match(line)
            if m:
                inc_target = (resolved.parent / m.group(1)).resolve()
                if inc_target.is_file():
                    lines.append(f"* expanded include: {m.group(1)}")
                    lines.extend(_collect(inc_target))
                    continue
            lines.append(line)
        return lines

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(_collect(top_path)) + "\n", encoding="utf-8", newline="\n")
    return out_path


def resolve_device_map(
    root: Path,
    pdk_dir: Path | None,
    lvs_cfg: dict[str, Any],
    cli_map: str | None,
) -> Path | None:
    """Resolve optional declarative LVS device_map.json (CLI -> project.yaml -> project -> PDK)."""
    if cli_map:
        p = Path(cli_map).expanduser()
        if not p.is_absolute():
            p = (root / p).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"LVS device map not found: {p}")
        return p.resolve()
    cfg_map = str(lvs_cfg.get("device_map") or "").strip()
    if cfg_map:
        p = Path(cfg_map).expanduser()
        if not p.is_absolute():
            p = (root / p).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Configured execution.lvs.device_map not found: {p}")
        return p.resolve()
    proj_default = root / "verification" / "lvs" / "device_map.json"
    if proj_default.is_file():
        return proj_default.resolve()
    if pdk_dir:
        pdk_default = pdk_dir / "verification" / "lvs" / "device_map.json"
        if pdk_default.is_file():
            return pdk_default.resolve()
    return None


_SI_NUM_RE = re.compile(
    r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([a-zA-Z]*)$"
)
_SI_BASE_UNITS = {"", "m", "f", "h", "v", "a", "s", "hz", "ohm", "ohms"}
_SI_PREFIX_FACTORS: dict[str, float] = {
    "a": 1e-18,
    "A": 1e-18,
    "f": 1e-15,
    "F": 1e-15,
    "p": 1e-12,
    "P": 1e-12,
    "n": 1e-9,
    "N": 1e-9,
    "u": 1e-6,
    "U": 1e-6,
    "m": 1e-3,
    "k": 1e3,
    "K": 1e3,
    "M": 1e6,
    "g": 1e9,
    "G": 1e9,
    "t": 1e12,
    "T": 1e12,
}
_SI_UNIT_FACTORS: dict[str, float] = {
    **_SI_PREFIX_FACTORS,
    "meg": 1e6,
    "MEG": 1e6,
    "Meg": 1e6,
}
_SI_AUTO_LADDER: list[tuple[float, str]] = [
    (1e12, "T"),
    (1e9, "G"),
    (1e6, "meg"),
    (1e3, "k"),
    (1.0, ""),
    (1e-3, "m"),
    (1e-6, "u"),
    (1e-9, "n"),
    (1e-12, "p"),
    (1e-15, "f"),
    (1e-18, "a"),
]
_SPECTRE_INST_RE = re.compile(r"^([A-Za-z_][^\s()]*)\s*\(([^)]*)\)\s+(\S+)(?:\s+(.*))?$")
_SPECTRE_DIRECTIVES = {
    "simulator",
    "parameters",
    "include",
    "ahdl_include",
    "model",
    "section",
    "endsection",
    "global",
    "options",
    "save",
    "subckt",
    "ends",
    "alter",
    "altergroup",
    "ic",
    "nodeset",
    "statistics",
    "process",
    "mismatch",
    "correlate",
    "truncate",
    "vary",
}
_DEVICE_INSTANCE_PREFIXES = ("x", "m", "r", "d", "c", "q")


def _parse_spice_si_number(raw: Any) -> float | None:
    """Parse a SPICE/Spectre numeric scalar with optional SI unit suffix (e.g. 10u, 2.5e-6, 10k, 1.5meg)."""
    if raw is None:
        return None
    s = str(raw).strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1].strip()
    m = _SI_NUM_RE.match(s)
    if not m:
        return None
    try:
        base = float(m.group(1))
    except ValueError:
        return None
    if not math.isfinite(base):
        return None
    suffix = m.group(2)
    if not suffix:
        return base
    low = suffix.lower()
    if low.startswith("meg") and low[3:] in _SI_BASE_UNITS:
        val = base * 1e6
        return val if math.isfinite(val) else None
    if len(low) > 1 and low in _SI_BASE_UNITS:
        return base
    head, tail = suffix[0], suffix[1:].lower()
    if head in _SI_PREFIX_FACTORS and tail in _SI_BASE_UNITS:
        val = base * _SI_PREFIX_FACTORS[head]
        return val if math.isfinite(val) else None
    return None


def _format_derived_param(val: float, fmt: str = ".6g", unit: str = "") -> str:
    clean_fmt = (fmt or ".6g").lstrip(":")
    if not unit:
        return format(val, clean_fmt)
    if unit.lower() == "si":
        if val == 0.0:
            return "0"
        mag = abs(val)
        for factor, suffix in _SI_AUTO_LADDER:
            if mag >= factor * (1.0 - 1e-12):
                return f"{format(val / factor, clean_fmt)}{suffix}"
        factor, suffix = _SI_AUTO_LADDER[-1]
        return f"{format(val / factor, clean_fmt)}{suffix}"
    if unit in _SI_UNIT_FACTORS:
        return f"{format(val / _SI_UNIT_FACTORS[unit], clean_fmt)}{unit}"
    return f"{format(val, clean_fmt)}{unit}"


def _parse_param_transforms(raw_transforms: Any, model_key: str) -> list[dict[str, Any]]:
    if not raw_transforms:
        return []
    if not isinstance(raw_transforms, list):
        raise ValueError(f"device_map entry '{model_key}' field 'param_transforms' must be a list")
    parsed: list[dict[str, Any]] = []
    supported_ops = ("scaled_ratio", "product", "perimeter")
    for idx, item in enumerate(raw_transforms):
        if not isinstance(item, dict):
            raise ValueError(f"device_map entry '{model_key}' param_transforms[{idx}] must be an object")
        op = str(item.get("op") or "").strip().lower()
        if op not in supported_ops:
            raise ValueError(
                f"Unsupported param_transform op {op!r} in device_map entry '{model_key}' "
                f"(supported: {', '.join(repr(o) for o in supported_ops)})"
            )
        out_key = str(item.get("out") or "").strip()
        if not out_key:
            raise ValueError(f"device_map entry '{model_key}' param_transforms[{idx}] missing 'out'")
        if op == "scaled_ratio":
            if "scale" not in item:
                raise ValueError(f"device_map entry '{model_key}' param_transforms[{idx}] missing 'scale'")
            raw_scale = item["scale"]
        else:
            raw_scale = item.get("scale", 1.0)
        try:
            scale = float(raw_scale)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"device_map entry '{model_key}' param_transforms[{idx}] invalid numeric 'scale': {raw_scale!r}"
            ) from exc
        if not math.isfinite(scale):
            raise ValueError(
                f"device_map entry '{model_key}' param_transforms[{idx}] non-finite 'scale': {raw_scale!r}"
            )
        fmt = str(item.get("format") or ".6g").strip().lstrip(":") or ".6g"
        try:
            format(1.0, fmt)
        except ValueError as exc:
            raise ValueError(
                f"device_map entry '{model_key}' param_transforms[{idx}] invalid 'format': {fmt!r}"
            ) from exc
        unit = str(item.get("unit") or "").strip()
        overwrite = bool(item.get("overwrite", False))

        if op == "scaled_ratio":
            num_key = str(item["num"]).strip().lstrip("$").lower() if item.get("num") is not None else None
            den_key = str(item["den"]).strip().lstrip("$").lower() if item.get("den") is not None else None
            if num_key == "":
                num_key = None
            if den_key == "":
                den_key = None
            parsed.append(
                {
                    "op": op,
                    "out": out_key,
                    "scale": scale,
                    "num": num_key,
                    "den": den_key,
                    "overwrite": overwrite,
                    "unit": unit,
                    "format": fmt,
                }
            )
        else:
            raw_inputs = item.get("inputs")
            if raw_inputs is not None:
                if not isinstance(raw_inputs, list) or not raw_inputs:
                    raise ValueError(
                        f"device_map entry '{model_key}' param_transforms[{idx}] 'inputs' must be a non-empty list"
                    )
                in_keys = [str(k).strip().lstrip("$").lower() for k in raw_inputs if str(k).strip()]
                if len(in_keys) != len(raw_inputs):
                    raise ValueError(
                        f"device_map entry '{model_key}' param_transforms[{idx}] 'inputs' contains empty parameter name"
                    )
            else:
                a_key = str(item.get("a") or "").strip().lstrip("$").lower()
                b_key = str(item.get("b") or "").strip().lstrip("$").lower()
                if not a_key or not b_key:
                    raise ValueError(
                        f"device_map entry '{model_key}' param_transforms[{idx}] op '{op}' requires 'a' and 'b' (or 'inputs')"
                    )
                in_keys = [a_key, b_key]
            if op == "perimeter" and len(in_keys) != 2:
                raise ValueError(
                    f"device_map entry '{model_key}' param_transforms[{idx}] op 'perimeter' requires exactly 2 operands"
                )
            parsed.append(
                {
                    "op": op,
                    "out": out_key,
                    "scale": scale,
                    "inputs": in_keys,
                    "overwrite": overwrite,
                    "unit": unit,
                    "format": fmt,
                }
            )
    return parsed


def _load_device_map_bundle(
    map_path: Path,
) -> tuple[dict[str, dict[str, Any]], dict[str, tuple[str, list[str]]]]:
    raw = json.loads(map_path.read_text(encoding="utf-8"))
    source_stubs: dict[str, tuple[str, list[str]]] = {}
    if isinstance(raw, dict) and raw.get("source_stubs") is not None:
        raw_stubs = raw.get("source_stubs")
        if not isinstance(raw_stubs, dict):
            raise ValueError(f"device_map 'source_stubs' in {map_path} must be an object mapping macro -> pin list")
        for macro_k, pin_list in raw_stubs.items():
            mk_name = str(macro_k).strip()
            if not mk_name:
                continue
            if not isinstance(pin_list, list):
                raise ValueError(f"device_map source_stubs['{mk_name}'] must be a list of pin names")
            pins_clean = [str(p).strip() for p in pin_list if str(p).strip()]
            if pins_clean:
                source_stubs[mk_name.lower()] = (mk_name, pins_clean)

    entries = raw.get("mappings") if isinstance(raw, dict) else None
    if entries is None and isinstance(raw, dict):
        entries = raw.get("devices")
    if entries is None and isinstance(raw, dict):
        entries = {k: v for k, v in raw.items() if k not in ("schema", "source_stubs")}
    normalized: dict[str, dict[str, Any]] = {}
    if isinstance(entries, dict):
        items = list(entries.items())
    elif isinstance(entries, list):
        items = [
            (str(item.get("model") or item.get("from") or ""), item)
            for item in entries
            if isinstance(item, dict)
        ]
    else:
        raise ValueError(f"Unsupported device_map.json format in {map_path}")

    for model_key, spec in items:
        mk = str(model_key).strip()
        if not mk:
            continue
        if isinstance(spec, str):
            norm = {
                "prefix": "M",
                "lvs_device": spec.strip(),
                "terminals": None,
                "drop_params": set(),
                "rename_params": {},
                "append_params": {},
                "param_transforms": [],
                "stub_pins": [],
            }
        elif isinstance(spec, dict):
            lvs_dev = str(
                spec.get("lvs_device")
                or spec.get("lvs_subckt")
                or spec.get("target")
                or spec.get("to")
                or spec.get("device")
                or ""
            ).strip()
            if not lvs_dev:
                raise ValueError(f"device_map entry '{mk}' missing 'lvs_device'")
            is_subckt_target = (
                bool(spec.get("subckt"))
                or str(spec.get("kind") or spec.get("call_type") or "").strip().lower() in ("subckt", "macro", "x")
            )
            raw_prefix = str(spec.get("prefix") or spec.get("lvs_prefix") or "").strip()
            eff_prefix = raw_prefix or ("X" if is_subckt_target else "M")
            raw_stub_pins = spec.get("stub_pins")
            if raw_stub_pins is not None and not isinstance(raw_stub_pins, list):
                raise ValueError(f"device_map entry '{mk}' field 'stub_pins' must be a list of pin names")
            stub_pins = [str(p).strip() for p in (raw_stub_pins or []) if str(p).strip()]
            raw_transforms = (
                spec.get("param_transforms")
                if spec.get("param_transforms") is not None
                else spec.get("transforms")
            )
            norm = {
                "prefix": eff_prefix,
                "lvs_device": lvs_dev,
                "terminals": spec.get("terminals"),
                "drop_params": {str(k).strip().lstrip("$").lower() for k in (spec.get("drop_params") or [])},
                "rename_params": {
                    str(k).strip().lstrip("$").lower(): str(v).strip()
                    for k, v in (spec.get("rename_params") or {}).items()
                },
                "append_params": {
                    str(k).strip(): str(v).strip()
                    for k, v in (spec.get("append_params") or {}).items()
                },
                "param_transforms": _parse_param_transforms(raw_transforms, mk),
                "stub_pins": stub_pins,
            }
        else:
            continue
        normalized[mk.lower()] = norm
    return normalized, source_stubs


def _load_device_map(map_path: Path) -> dict[str, dict[str, Any]]:
    mappings, _ = _load_device_map_bundle(map_path)
    return mappings


def _is_subckt_boundary(stripped: str) -> tuple[bool, str | None]:
    """Detect SPICE (.subckt/.ends) or Spectre (subckt/ends) block boundaries."""
    toks = stripped.split()
    if not toks:
        return False, None
    head = toks[0].lower()
    if head in (".subckt", "subckt"):
        return True, (toks[1].lower() if len(toks) >= 2 else None)
    if head in (".ends", "ends"):
        return True, None
    return False, None


def _apply_lvs_device_map(
    netlist_path: Path,
    map_path: Path,
    out_path: Path,
    *,
    lvs_format: str = "spice",
) -> dict[str, Any]:
    """Translate device instances into LVS targets (M/R/D/C/Q or X) for CDL/SPICE LVS without mutating source.

    Supports SPICE/CDL X/M/R/D/C/Q calls, Spectre parenthesized pin lists (`M0 (d g s b) model ...`),
    declarative `scaled_ratio` parameter transforms, and black-box `.SUBCKT` stub emission for mapped X macros.
    """
    mappings, source_stubs = _load_device_map_bundle(map_path)
    effective_stubs: dict[str, tuple[str, list[str]]] = dict(source_stubs)
    for spec in mappings.values():
        if spec.get("stub_pins"):
            effective_stubs[spec["lvs_device"].lower()] = (spec["lvs_device"], list(spec["stub_pins"]))

    raw_lines = netlist_path.read_text(encoding="utf-8", errors="replace").splitlines()

    # Join SPICE/CDL '+' and Spectre trailing '\' continuation lines into logical lines
    logical_lines: list[str] = []
    pending_backslash = False
    for line in raw_lines:
        stripped = line.lstrip()
        if pending_backslash and logical_lines:
            cont = stripped
            if cont.rstrip().endswith("\\"):
                logical_lines[-1] = logical_lines[-1].rstrip() + " " + cont.rstrip()[:-1].rstrip()
                pending_backslash = True
            else:
                logical_lines[-1] = logical_lines[-1].rstrip() + " " + cont
                pending_backslash = False
        elif stripped.startswith("+") and logical_lines and not logical_lines[-1].lstrip().startswith(("*", "//")):
            logical_lines[-1] = logical_lines[-1].rstrip() + " " + stripped[1:].strip()
        else:
            if not stripped.startswith(("*", "//")) and line.rstrip().endswith("\\"):
                logical_lines.append(line.rstrip()[:-1].rstrip())
                pending_backslash = True
            else:
                logical_lines.append(line)
                pending_backslash = False

    # Protect user-defined .subckt / Spectre subckt blocks from macro rewrites & duplicate stubs
    defined_subckts: set[str] = set()
    for line in logical_lines:
        is_bound, sub_name = _is_subckt_boundary(line.strip())
        if is_bound and sub_name:
            defined_subckts.add(sub_name)

    # Pre-collect existing instance names per subckt scope to avoid collisions on rename
    scope_existing_names: list[set[str]] = [set()]
    cur_scope = 0
    for line in logical_lines:
        stripped = line.strip()
        is_bound, _ = _is_subckt_boundary(stripped)
        if is_bound:
            cur_scope += 1
            scope_existing_names.append(set())
            continue
        if not stripped or stripped.startswith("*") or stripped.startswith("//") or stripped.startswith("."):
            continue
        m_spec_scan = _SPECTRE_INST_RE.match(stripped)
        if m_spec_scan:
            first_tok = m_spec_scan.group(1)
        else:
            toks = stripped.split()
            first_tok = toks[0] if toks else ""
        if first_tok and first_tok.lower() not in _SPECTRE_DIRECTIVES:
            scope_existing_names[cur_scope].add(first_tok.lower())

    out_lines: list[str] = []
    rewritten_total = 0
    normalized_spectre_total = 0
    by_model: dict[str, int] = {}
    mapped_x_targets: list[str] = []
    seen_mapped_x_low: set[str] = set()
    scope_idx = 0
    used_names: set[str] = set(scope_existing_names[0])

    for line in logical_lines:
        stripped = line.strip()
        is_bound, _ = _is_subckt_boundary(stripped)
        if is_bound:
            scope_idx += 1
            used_names = set(scope_existing_names[scope_idx])
            out_lines.append(line)
            continue
        if not stripped or stripped.startswith("*") or stripped.startswith("//") or stripped.startswith("."):
            out_lines.append(line)
            continue

        # Strip inline Spectre '//' comments for parsing without altering unmatched lines
        work_line = stripped.split("//", 1)[0].strip() if "//" in stripped else stripped
        if not work_line:
            out_lines.append(line)
            continue

        inst = ""
        pins: list[str] = []
        model_name: str | None = None
        param_tokens: list[str] = []
        had_slash = False
        had_spectre_parens = False

        m_spec = _SPECTRE_INST_RE.match(work_line)
        if m_spec:
            cand_inst = m_spec.group(1)
            if cand_inst.lower() in _SPECTRE_DIRECTIVES or cand_inst[0].lower() not in _DEVICE_INSTANCE_PREFIXES:
                used_names.add(cand_inst.lower())
                out_lines.append(line)
                continue
            inst = cand_inst
            pins = m_spec.group(2).split()
            model_name = m_spec.group(3)
            raw_param_str = (m_spec.group(4) or "").strip()
            if raw_param_str:
                raw_param_str = re.sub(r"(\S+)\s*=\s*(\S+)", r"\1=\2", raw_param_str)
                param_tokens = raw_param_str.split()
            had_spectre_parens = True
        else:
            tokens = work_line.split()
            inst = tokens[0]
            if (
                len(tokens) < 3
                or inst.lower() in _SPECTRE_DIRECTIVES
                or inst[0].lower() not in _DEVICE_INSTANCE_PREFIXES
            ):
                used_names.add(inst.lower())
                out_lines.append(line)
                continue

            # Parse terminals, model name, and key=val parameters (supports CDL '/' delimiter)
            rest = tokens[1:]
            had_slash = "/" in rest
            if had_slash:
                slash_idx = rest.index("/")
                pins = rest[:slash_idx]
                after_slash = rest[slash_idx + 1 :]
                if after_slash:
                    model_name = after_slash[0]
                    param_tokens = after_slash[1:]
            else:
                non_param: list[str] = []
                for idx_tok, tok in enumerate(rest):
                    if "=" in tok or tok.startswith("$"):
                        param_tokens = rest[idx_tok:]
                        break
                    non_param.append(tok)
                if len(non_param) >= 2:
                    pins = non_param[:-1]
                    model_name = non_param[-1]

        spec = (
            mappings.get(model_name.lower())
            if model_name and model_name.lower() not in defined_subckts
            else None
        )
        if not spec:
            used_names.add(inst.lower())
            if had_spectre_parens and model_name and pins:
                if inst.lower().startswith("x") and lvs_format.lower() == "cdl":
                    out_lines.append(" ".join([inst, *pins, "/", model_name, *param_tokens]))
                else:
                    out_lines.append(" ".join([inst, *pins, model_name, *param_tokens]))
                normalized_spectre_total += 1
            else:
                out_lines.append(line)
            continue

        expected_terms = spec.get("terminals")
        if expected_terms is not None and len(pins) != int(expected_terms):
            raise ValueError(
                f"Device map mismatch for {inst} ({model_name}): expected {expected_terms} terminals, found {len(pins)}"
            )

        prefix = spec["prefix"]
        if inst.upper().startswith(prefix.upper()):
            # Preserve existing instance name verbatim when already prefixed with target letter
            new_inst = inst
        else:
            if prefix.upper() == "X":
                preferred = f"{prefix}{inst}"
            else:
                tail = inst[1:]
                if tail.lower().startswith(prefix.lower()) and len(tail) > len(prefix):
                    preferred = prefix + tail[len(prefix) :]
                else:
                    preferred = prefix + tail
            if preferred.lower() not in used_names:
                new_inst = preferred
            elif f"{prefix}{inst}".lower() not in used_names:
                new_inst = f"{prefix}{inst}"
            else:
                suffix = 1
                while f"{preferred}_{suffix}".lower() in used_names:
                    suffix += 1
                new_inst = f"{preferred}_{suffix}"
        used_names.add(new_inst.lower())

        # Capture pre-drop raw parameter values so transforms can reference dropped inputs
        raw_param_values: dict[str, str] = {}
        for ptok in param_tokens:
            if "=" in ptok:
                rk, rv = ptok.split("=", 1)
                raw_param_values[rk.lstrip("$").lower()] = rv

        new_params: list[str] = []
        effective_param_values: dict[str, str] = {}
        param_index_by_key: dict[str, int] = {}
        drop_params: set[str] = spec["drop_params"]
        rename_params: dict[str, str] = spec["rename_params"]
        for ptok in param_tokens:
            if "=" not in ptok:
                new_params.append(ptok)
                continue
            raw_k, raw_v = ptok.split("=", 1)
            norm_k = raw_k.lstrip("$").lower()
            if norm_k in drop_params:
                continue
            if norm_k in rename_params:
                dst_k = rename_params[norm_k]
            else:
                dst_k = raw_k.lstrip("$")
            dst_low = dst_k.lstrip("$").lower()
            param_index_by_key[dst_low] = len(new_params)
            new_params.append(f"{dst_k}={raw_v}")
            effective_param_values[dst_low] = raw_v

        # Evaluate declarative numeric transforms (scaled_ratio, product, perimeter)
        def _lookup_param_num(key: str) -> float | None:
            raw_val = raw_param_values.get(key)
            if raw_val is None:
                raw_val = effective_param_values.get(key)
            return _parse_spice_si_number(raw_val)

        for tf in spec.get("param_transforms") or []:
            op = tf["op"]
            out_key = tf["out"]
            out_low = out_key.lstrip("$").lower()
            if out_low in param_index_by_key and not tf["overwrite"]:
                continue

            derived_val: float | None = None
            if op == "scaled_ratio":
                if tf["num"] is not None:
                    num_val = _lookup_param_num(tf["num"])
                    if num_val is None:
                        continue
                else:
                    num_val = 1.0

                if tf["den"] is not None:
                    den_val = _lookup_param_num(tf["den"])
                    if den_val is None or den_val == 0.0:
                        continue
                else:
                    den_val = 1.0
                derived_val = tf["scale"] * num_val / den_val
            elif op == "product":
                vals = [_lookup_param_num(k) for k in tf["inputs"]]
                if any(v is None for v in vals):
                    continue
                acc = tf["scale"]
                for v in vals:
                    assert v is not None
                    acc *= v
                derived_val = acc
            elif op == "perimeter":
                a_val = _lookup_param_num(tf["inputs"][0])
                b_val = _lookup_param_num(tf["inputs"][1])
                if a_val is None or b_val is None:
                    continue
                derived_val = tf["scale"] * 2.0 * (a_val + b_val)
            else:
                continue

            if derived_val is None or not math.isfinite(derived_val):
                continue
            formatted = _format_derived_param(derived_val, tf["format"], tf["unit"])
            if out_low in param_index_by_key:
                new_params[param_index_by_key[out_low]] = f"{out_key}={formatted}"
            else:
                param_index_by_key[out_low] = len(new_params)
                new_params.append(f"{out_key}={formatted}")
            effective_param_values[out_low] = formatted

        for ak, av in spec["append_params"].items():
            new_params.append(f"{ak}={av}")

        if prefix.upper() == "X" and (had_slash or lvs_format.lower() == "cdl"):
            rebuilt = " ".join([new_inst, *pins, "/", spec["lvs_device"], *new_params])
        else:
            rebuilt = " ".join([new_inst, *pins, spec["lvs_device"], *new_params])
        out_lines.append(rebuilt)
        rewritten_total += 1
        if had_spectre_parens:
            normalized_spectre_total += 1
        assert model_name is not None
        by_model[model_name] = by_model.get(model_name, 0) + 1
        if prefix.upper() == "X":
            lvs_dev = spec["lvs_device"]
            if lvs_dev.lower() not in seen_mapped_x_low:
                seen_mapped_x_low.add(lvs_dev.lower())
                mapped_x_targets.append(lvs_dev)

    # Emit black-box .SUBCKT stubs for mapped X macros declared in stub_pins / source_stubs
    # and not already defined in the netlist (insert before a trailing .END if present).
    appended_stubs: list[str] = []
    stub_lines: list[str] = []
    for lvs_dev in mapped_x_targets:
        low_dev = lvs_dev.lower()
        if low_dev in defined_subckts:
            continue
        stub_entry = effective_stubs.get(low_dev)
        if not stub_entry:
            continue
        canon_name, stub_pins = stub_entry
        if not stub_pins:
            continue
        stub_lines.append(f".SUBCKT {canon_name} {' '.join(stub_pins)}")
        stub_lines.append(".ENDS")
        appended_stubs.append(canon_name)

    if stub_lines:
        end_idx: int | None = None
        for idx in range(len(out_lines) - 1, -1, -1):
            s = out_lines[idx].strip()
            if not s or s.startswith("*") or s.startswith("//"):
                continue
            tok0 = s.split()[0].lower()
            if tok0 == ".end":
                end_idx = idx
            break
        if end_idx is not None:
            insert_block = ([""] if end_idx > 0 and out_lines[end_idx - 1].strip() else []) + stub_lines + [""]
            out_lines[end_idx:end_idx] = insert_block
        else:
            if out_lines and out_lines[-1].strip():
                out_lines.append("")
            out_lines.extend(stub_lines)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_bytes = ("\n".join(out_lines) + "\n").encode("utf-8")
    out_path.write_bytes(out_bytes)
    map_schema: str | None = None
    try:
        raw_map_obj = json.loads(map_path.read_text(encoding="utf-8"))
        if isinstance(raw_map_obj, dict) and isinstance(raw_map_obj.get("schema"), str):
            map_schema = raw_map_obj["schema"]
    except (json.JSONDecodeError, OSError):
        pass
    return {
        "device_map": str(map_path),
        "device_map_sha256": _file_sha256(map_path),
        "device_map_schema": map_schema,
        "converter_version": CONVERTER_VERSION,
        "output": str(out_path),
        "output_sha256": hashlib.sha256(out_bytes).hexdigest(),
        "rewritten_instances": rewritten_total,
        "normalized_spectre_instances": normalized_spectre_total,
        "by_model": by_model,
        "appended_stubs": appended_stubs,
    }


def _safe_extract_tar_gz(archive: Path, dest_dir: Path) -> list[str]:
    extracted: list[str] = []
    dest_resolved = dest_dir.resolve()
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf.getmembers():
            if not (member.isfile() or member.isdir()):
                continue
            target = (dest_resolved / member.name).resolve()
            if not str(target).startswith(str(dest_resolved) + os.sep) and target != dest_resolved:
                raise ValueError(f"Refusing unsafe tar member path: {member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is not None:
                    target.write_bytes(src.read())
                    extracted.append(member.name)
    return extracted


def _stage_seancer_sim_bundle(
    sim_dir: Path, run_spec: dict[str, Any], bundle_dir: Path
) -> dict[str, Any]:
    """Stage a path-free relative bundle for remote `seancer run sim.spectre@1`.

    Copies all non-model files from `toa-run.json` into `bundle_dir/src/<object>/<file>`,
    comments out local PDK model include/.lib lines (injected server-side via `--set pdk`
    and `--set corner`), and rewrites design/testbench include paths to relative POSIX paths.
    """
    bundle_dir.mkdir(parents=True, exist_ok=True)
    top_rel = str(run_spec.get("top") or "input.scs").replace("\\", "/")
    top_src = (sim_dir / top_rel).resolve()

    def _norm_key(p_str: str) -> str:
        norm = p_str.replace("\\", "/")
        return norm.lower() if os.name == "nt" else norm

    # Collect local PDK model paths and filenames that must be stripped for server-side injection
    model_paths: set[str] = set()
    model_names: set[str] = set()
    for m_entry in (run_spec.get("conditions") or {}).get("models") or []:
        if not isinstance(m_entry, dict):
            continue
        if m_entry.get("file"):
            model_names.add(str(m_entry["file"]).strip().lower())
        if m_entry.get("path"):
            mp = str(m_entry["path"]).strip()
            model_paths.add(_norm_key(mp))
            try:
                model_paths.add(_norm_key(str(Path(mp).resolve())))
            except OSError:
                pass

    # Stage all non-model assembled files into relative paths inside bundle_dir
    staged_map: dict[str, str] = {}
    staged_rel_files: list[str] = []
    for f_entry in run_spec.get("files") or []:
        if not isinstance(f_entry, dict) or not f_entry.get("path"):
            continue
        rel_posix = str(f_entry["path"]).replace("\\", "/").lstrip("/")
        src_file = (sim_dir / rel_posix).resolve()
        if not src_file.is_file():
            continue
        dst_file = bundle_dir / rel_posix
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)
        staged_rel_files.append(rel_posix)
        staged_map[_norm_key(str(src_file))] = rel_posix
        staged_map[_norm_key(src_file.as_posix())] = rel_posix
        staged_map[_norm_key(rel_posix)] = rel_posix

    inc_re = re.compile(
        r'^(\s*(?:ahdl_include|include|\.(?:include|inc|lib))\s+)(["\']?)([^"\'\s]+)\2(.*)$',
        re.IGNORECASE,
    )
    commented_models: list[str] = []
    rewritten_includes: list[dict[str, str]] = []
    extra_counter = 0

    def _is_model_target(target_raw: str) -> bool:
        norm = _norm_key(target_raw)
        if norm in model_paths:
            return True
        try:
            if _norm_key(str(Path(target_raw).resolve())) in model_paths:
                return True
        except OSError:
            pass
        bname = Path(target_raw.replace("\\", "/")).name.lower()
        if bname in model_names:
            return True
        if "/frontend/models/" in norm or "/plain-analog-stub-models/" in norm:
            return True
        return False

    def _rewrite_file(src_path: Path, dst_path: Path) -> None:
        nonlocal extra_counter
        is_spice = dst_path.suffix.lower() in {".sp", ".spi", ".cir", ".cdl"}
        comment_pfx = "*" if is_spice else "//"
        out_lines: list[str] = []
        for line in src_path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = inc_re.match(line)
            if not m:
                out_lines.append(line)
                continue
            head, quote, target_raw, tail = m.groups()
            q = quote or '"'
            if _is_model_target(target_raw):
                commented_models.append(target_raw)
                model_basename = Path(target_raw.replace("\\", "/")).name
                out_lines.append(
                    f"{comment_pfx} [seancer-bundle] server-side PDK model omitted: {model_basename}{tail}"
                )
                continue

            mapped_rel: str | None = None
            t_norm = _norm_key(target_raw)
            if t_norm in staged_map:
                mapped_rel = staged_map[t_norm]
            else:
                try:
                    cand_p = Path(target_raw)
                    if not cand_p.is_absolute():
                        cand_p = (src_path.parent / cand_p).resolve()
                    else:
                        cand_p = cand_p.resolve()
                    cand_key = _norm_key(str(cand_p))
                    if cand_key in staged_map:
                        mapped_rel = staged_map[cand_key]
                    elif cand_p.is_file():
                        extra_counter += 1
                        extra_rel = f"extra/{extra_counter}_{cand_p.name}"
                        extra_dst = bundle_dir / extra_rel
                        extra_dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(cand_p, extra_dst)
                        staged_map[cand_key] = extra_rel
                        staged_rel_files.append(extra_rel)
                        mapped_rel = extra_rel
                except OSError:
                    mapped_rel = None

            if mapped_rel is not None:
                rel_from_dst = os.path.relpath(bundle_dir / mapped_rel, dst_path.parent).replace("\\", "/")
                rewritten_includes.append({"from": target_raw, "to": rel_from_dst})
                out_lines.append(f"{head}{q}{rel_from_dst}{q}{tail}")
            else:
                out_lines.append(line)

        dst_path.parent.mkdir(parents=True, exist_ok=True)
        dst_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8", newline="\n")

    # Rewrite staged files (for nested absolute includes) and top entry netlist
    for rel_posix in list(staged_rel_files):
        _rewrite_file(sim_dir / rel_posix if (sim_dir / rel_posix).is_file() else bundle_dir / rel_posix, bundle_dir / rel_posix)
    if top_src.is_file():
        _rewrite_file(top_src, bundle_dir / top_rel)

    return {
        "bundle_dir": str(bundle_dir),
        "entry": top_rel,
        "staged_files": staged_rel_files,
        "commented_model_includes": commented_models,
        "rewritten_includes": rewritten_includes,
    }


def _stage_seancer_layout_bundle(
    lay_dir: Path | None,
    asm_dir: Path,
    entry: str,
    bundle_dir: Path,
    *,
    run_dir: Path,
) -> dict[str, Any]:
    """Stage a path-free relative Laylark source bundle for remote `layout.laylark-build@1`.

    Copies `.lyk` sources from `lay_dir/src` (or the assembled entry root), `lay.yaml`, any
    non-PDK dependency roots, and rewrites `eval-config.json` with relative POSIX paths only
    so zero host absolute paths are uploaded to the Seancer server.
    """
    entry_str = str(entry or "main.lyk:main").strip()
    if ":" in entry_str:
        entry_file, entry_name = entry_str.split(":", 1)
    else:
        entry_file, entry_name = entry_str, "main"
    entry_file = entry_file.replace("\\", "/").lstrip("./")
    entry_name = entry_name.strip() or "main"

    bundle_dir.mkdir(parents=True, exist_ok=True)
    staged_files: list[str] = []

    def _copy_tree(src_root: Path, dst_root: Path, rel_prefix: str = "") -> None:
        if not src_root.is_dir():
            return
        for item in sorted(src_root.rglob("*")):
            if not item.is_file():
                continue
            rel = item.relative_to(src_root)
            if any(part.startswith(".") for part in rel.parts):
                continue
            dst = dst_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, dst)
            rel_posix = (Path(rel_prefix) / rel).as_posix() if rel_prefix else rel.as_posix()
            staged_files.append(rel_posix)

    eval_cfg_path = asm_dir / "eval-config.json"
    eval_cfg_data: dict[str, Any] | None = None
    if eval_cfg_path.is_file():
        try:
            parsed = json.loads(eval_cfg_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                eval_cfg_data = parsed
        except (json.JSONDecodeError, OSError):
            eval_cfg_data = None

    src_root: Path | None = None
    if lay_dir and (lay_dir / "src").is_dir():
        src_root = (lay_dir / "src").resolve()
    elif eval_cfg_data:
        entry_root_id = eval_cfg_data.get("entry_root")
        roots_obj = eval_cfg_data.get("roots")
        if isinstance(roots_obj, dict) and isinstance(entry_root_id, str):
            ent_spec = roots_obj.get(entry_root_id)
            if isinstance(ent_spec, dict) and ent_spec.get("path"):
                cand = Path(str(ent_spec["path"]))
                if not cand.is_absolute():
                    cand = (asm_dir / cand).resolve()
                if cand.is_dir():
                    src_root = cand.resolve()

    if src_root is not None:
        _copy_tree(src_root, bundle_dir)

    if lay_dir and (lay_dir / "lay.yaml").is_file():
        shutil.copy2(lay_dir / "lay.yaml", bundle_dir / "lay.yaml")
        staged_files.append("lay.yaml")

    staged_schematic: Path | None = None
    if eval_cfg_data is not None:
        staged_cfg = json.loads(json.dumps(eval_cfg_data))
        entry_root_id = staged_cfg.get("entry_root")
        roots_obj = staged_cfg.get("roots")
        pdk_root_ids: set[str] = set()
        if isinstance(roots_obj, dict):
            for r_spec in roots_obj.values():
                if isinstance(r_spec, dict) and isinstance(r_spec.get("mounts"), dict):
                    for slot in ("pdk", "native"):
                        mounted_id = r_spec["mounts"].get(slot)
                        if isinstance(mounted_id, str):
                            pdk_root_ids.add(mounted_id)
            for slot in ("pdk", "native"):
                if slot in roots_obj and slot != entry_root_id:
                    pdk_root_ids.add(slot)
            for rid, r_spec in roots_obj.items():
                if not isinstance(r_spec, dict):
                    continue
                if rid == entry_root_id:
                    r_spec["path"] = "."
                elif rid in pdk_root_ids:
                    r_spec["path"] = f"external/{re.sub(r'[^A-Za-z0-9._-]', '_', str(rid))}"
                else:
                    raw_p = str(r_spec.get("path") or "").strip()
                    safe_rid = re.sub(r"[^A-Za-z0-9._-]", "_", str(rid))
                    rel_dst = f"roots/{safe_rid}"
                    if raw_p:
                        cand_p = Path(raw_p)
                        if not cand_p.is_absolute():
                            cand_p = (asm_dir / cand_p).resolve()
                        if cand_p.is_dir():
                            _copy_tree(cand_p, bundle_dir / rel_dst, rel_prefix=rel_dst)
                    r_spec["path"] = rel_dst

        netlist_map = staged_cfg.get("netlist_map")
        if isinstance(netlist_map, dict):
            cleaned_map: dict[str, str] = {}
            for net_key, net_val in netlist_map.items():
                raw_np = str(net_val or "").strip()
                if not raw_np:
                    continue
                cand_np = Path(raw_np)
                if not cand_np.is_absolute():
                    cand_np = (asm_dir / cand_np).resolve()
                if str(net_key) == "sch" and cand_np.is_file() and staged_schematic is None:
                    staged_schematic = _flatten_spice_includes(
                        cand_np, run_dir / "seancer_layout_schematic.sp"
                    )
                cleaned_map[str(net_key)] = f"netlists/{Path(raw_np.replace(chr(92), '/')).name}"
            staged_cfg["netlist_map"] = cleaned_map

        (bundle_dir / "eval-config.json").write_text(
            json.dumps(staged_cfg, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        staged_files.append("eval-config.json")

    if staged_schematic is None and (asm_dir / "netlists").is_dir():
        for ext in ("*.sp", "*.cdl", "*.cir", "*.scs"):
            cand_nets = sorted((asm_dir / "netlists").glob(ext))
            if cand_nets:
                staged_schematic = _flatten_spice_includes(
                    cand_nets[0], run_dir / "seancer_layout_schematic.sp"
                )
                break

    return {
        "bundle_dir": str(bundle_dir),
        "entry_file": entry_file,
        "entry_name": entry_name,
        "staged_files": staged_files,
        "schematic_path": str(staged_schematic) if staged_schematic is not None else None,
        "netlist_name": "sch" if staged_schematic is not None else None,
    }


def _resolve_calibre_pex_extract(
    pdk_dir: Path | None,
    pex_cfg: dict[str, Any],
    cli_extract: str | None,
    cli_pex_mode: str | None = None,
    *,
    default: str | None = "rcc",
) -> str | None:
    """Resolve remote Calibre PEX extract mode.

    Precedence:
      1. CLI --extract
      2. CLI --pex-mode (rcc|rc|c|r)
      3. execution.pex.extract
      4. calibre.json jobs.pex.default_extract
      5. default ('rcc')
    """
    for raw in (cli_extract, cli_pex_mode, pex_cfg.get("extract")):
        val = str(raw or "").strip().lower()
        if val in ("rcc", "rc", "c", "r"):
            return val
    if pdk_dir and pdk_dir.is_dir():
        candidates: list[Path] = [
            pdk_dir / "verification" / "calibre.json",
            pdk_dir / "verification" / "pex" / "calibre.json",
            pdk_dir / "calibre.json",
        ]
        pdk_json = pdk_dir / "pdk.json"
        if pdk_json.is_file():
            try:
                meta = json.loads(pdk_json.read_text(encoding="utf-8"))
                pex_entries = ((meta.get("capabilities") or {}).get("pex") or {}).get("entries") or []
                for ent in pex_entries:
                    if isinstance(ent, str) and ent.lower().endswith("calibre.json"):
                        candidates.insert(0, pdk_dir / ent)
            except (json.JSONDecodeError, OSError):
                pass

        for cal_path in candidates:
            if not cal_path.is_file():
                continue
            try:
                cal_data = json.loads(cal_path.read_text(encoding="utf-8"))
                val = str(((cal_data.get("jobs") or {}).get("pex") or {}).get("default_extract") or "").strip().lower()
                if val:
                    return val
            except (json.JSONDecodeError, OSError):
                continue
    return default


_SPECTRE_ONLY_SIM_PARAMS = frozenset(
    {"engine", "errpreset", "preset", "format", "pex_top", "pex_include"}
)
_CALIBRE_ONLY_DRC_PARAMS = frozenset({"rule", "window"})
_CALIBRE_ONLY_LVS_PARAMS = frozenset({"rule", "device_map"})
_CALIBRE_ONLY_PEX_PARAMS = frozenset(
    {"extract", "rule", "netlist_format", "device_map", "schematic_top", "ground", "ground_export"}
)


def _is_seancer_ngspice_kind(job_kind: str) -> bool:
    return "ngspice" in str(job_kind or "").strip().lower()


def _is_seancer_spectre_kind(job_kind: str) -> bool:
    return "spectre" in str(job_kind or "").strip().lower()


def _is_seancer_pa_verify_kind(job_kind: str) -> bool:
    return "pa-verify" in str(job_kind or "").strip().lower()


def _format_seancer_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val).strip()


def _parse_seancer_bool(raw: Any, field: str) -> bool:
    if isinstance(raw, bool):
        return raw
    low = str(raw).strip().lower()
    if low in ("true", "1", "yes", "on"):
        return True
    if low in ("false", "0", "no", "off"):
        return False
    raise ValueError(f"Unsupported boolean value for {field}: {raw!r} (expected true or false).")


def _format_seancer_vars(raw: Any) -> str:
    if isinstance(raw, dict):
        parts = [
            f"{str(k).strip()}={_format_seancer_value(v)}"
            for k, v in raw.items()
            if str(k).strip() and v is not None
        ]
        return ",".join(parts)
    if isinstance(raw, (list, tuple)):
        parts = [_format_seancer_value(item) for item in raw if item is not None and _format_seancer_value(item)]
        return ",".join(parts)
    return _format_seancer_value(raw)


def _build_seancer_sim_spec(
    *,
    job_kind: str,
    sim_cfg: dict[str, Any],
    project: dict[str, Any],
    run_spec: dict[str, Any] | None,
    sim_info: dict[str, Any] | None,
    entry_default: str | None,
    netlist_input: str | None,
    pex_ref: str | None = None,
    pex_top: str | None = None,
    pex_include: str | None = None,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Assemble Seancer `--in` and `--set` pairs for sim.ngspice@1 or sim.spectre@1."""
    raw_extra = sim_cfg.get("params") if isinstance(sim_cfg.get("params"), dict) else {}
    remote_pdk = str(sim_cfg.get("pdk") or (project.get("pdk") or {}).get("id") or "").strip()
    corner_map = (project.get("pdk") or {}).get("corner_map")
    cond = (run_spec or {}).get("conditions") or {}
    models = cond.get("models") or []
    opts = cond.get("options") or {}
    info_dict = sim_info if isinstance(sim_info, dict) else {}

    inputs: list[tuple[str, str]] = []
    if netlist_input:
        inputs.append(("netlist", str(netlist_input)))

    if _is_seancer_ngspice_kind(job_kind):
        extra = {
            str(k).strip(): v
            for k, v in raw_extra.items()
            if str(k).strip() and str(k).strip().lower() not in _SPECTRE_ONLY_SIM_PARAMS
        }
        extra_low = {k.lower(): v for k, v in extra.items()}
        sets: list[tuple[str, str]] = []
        seen: set[str] = set()

        def _add(key: str, val: Any) -> None:
            if val is None:
                return
            sval = _format_seancer_value(val)
            if not sval:
                return
            klow = key.lower()
            if klow in seen:
                return
            seen.add(klow)
            sets.append((key, sval))

        entry_val = extra_low.get("entry") if "entry" in extra_low else (sim_cfg.get("entry") or entry_default)
        _add("entry", entry_val)

        pdk_val = extra_low.get("pdk") if "pdk" in extra_low else remote_pdk
        _add("pdk", pdk_val)

        variant_val = extra_low.get("variant") if "variant" in extra_low else sim_cfg.get("variant")
        _add("variant", variant_val)

        if "corner" in extra_low and extra_low["corner"] is not None and str(extra_low["corner"]).strip():
            _add("corner", str(extra_low["corner"]).strip())
        elif sim_cfg.get("corner") is not None and str(sim_cfg.get("corner")).strip():
            _add("corner", _normalize_seancer_corner(str(sim_cfg["corner"]), corner_map))
        elif models and isinstance(models[0], dict) and models[0].get("section"):
            _add("corner", _normalize_seancer_corner(str(models[0]["section"]), corner_map))

        if "temp" in extra_low and extra_low["temp"] is not None:
            _add("temp", extra_low["temp"])
        elif sim_cfg.get("temp") is not None:
            _add("temp", sim_cfg["temp"])
        elif "temp" in opts and opts["temp"] is not None:
            _add("temp", opts["temp"])

        threads_val = extra_low.get("threads") if "threads" in extra_low else sim_cfg.get("threads")
        _add("threads", threads_val)

        vars_raw = extra_low.get("vars") if "vars" in extra_low else sim_cfg.get("vars")
        if vars_raw is not None:
            vars_str = _format_seancer_vars(vars_raw)
            if vars_str:
                _add("vars", vars_str)

        raw_mode_raw = extra_low.get("raw_mode") if "raw_mode" in extra_low else sim_cfg.get("raw_mode")
        if raw_mode_raw is not None and str(raw_mode_raw).strip():
            raw_mode = str(raw_mode_raw).strip().lower()
            if raw_mode not in ("archive", "dir", "none"):
                raise ValueError(
                    f"Unsupported sim.ngspice@1 raw_mode: {raw_mode!r} (expected 'archive', 'dir', or 'none')."
                )
            _add("raw_mode", raw_mode)

        filetype_raw = extra_low.get("filetype") if "filetype" in extra_low else sim_cfg.get("filetype")
        if filetype_raw is not None and str(filetype_raw).strip():
            filetype = str(filetype_raw).strip().lower()
            if filetype not in ("binary", "ascii"):
                raise ValueError(
                    f"Unsupported sim.ngspice@1 filetype: {filetype!r} (expected 'binary' or 'ascii')."
                )
            _add("filetype", filetype)

        for k, v in extra.items():
            if k.lower() not in seen and v is not None:
                _add(k, v)
        return inputs, sets

    # Spectre and other legacy Seancer simulation kinds (100% backwards-compatible)
    if pex_ref:
        inputs.append(("pex_archive", str(pex_ref)))
    extra_params = {str(k): v for k, v in raw_extra.items()}
    sets = []
    if entry_default and "entry" not in extra_params:
        sets.append(("entry", str(entry_default)))
    if remote_pdk and "pdk" not in extra_params:
        sets.append(("pdk", remote_pdk))
    if "corner" not in extra_params:
        if sim_cfg.get("corner") is not None and str(sim_cfg.get("corner")).strip():
            sets.append(("corner", _normalize_seancer_corner(str(sim_cfg["corner"]), corner_map)))
        elif models and isinstance(models[0], dict) and models[0].get("section"):
            sets.append(("corner", _normalize_seancer_corner(str(models[0]["section"]), corner_map)))
    if "temp" not in extra_params:
        if sim_cfg.get("temp") is not None:
            sets.append(("temp", _format_seancer_value(sim_cfg["temp"])))
        elif "temp" in opts and opts["temp"] is not None:
            sets.append(("temp", _format_seancer_value(opts["temp"])))
    if _is_seancer_spectre_kind(job_kind):
        if "format" not in extra_params:
            sim_fmt = str(sim_cfg.get("format") or info_dict.get("format") or "psfascii").strip()
            sets.append(("format", sim_fmt))
        if "engine" not in extra_params:
            sim_eng = str(sim_cfg.get("engine") or "aps").strip()
            sets.append(("engine", sim_eng))
    if pex_top and "pex_top" not in extra_params:
        sets.append(("pex_top", str(pex_top).strip()))
    if pex_include and "pex_include" not in extra_params:
        sets.append(("pex_include", str(pex_include).strip()))
    for k, v in extra_params.items():
        if v is not None:
            sets.append((str(k), _format_seancer_value(v)))
    return inputs, sets


def _build_seancer_drc_spec(
    *,
    job_kind: str,
    drc_cfg: dict[str, Any],
    project: dict[str, Any],
    layout_input: str,
    top: str | None,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Assemble Seancer `--in` and `--set` pairs for layout.pa-verify-drc@1 or layout.calibre-drc@1."""
    inputs: list[tuple[str, str]] = [("layout", layout_input)]
    remote_pdk = str(drc_cfg.get("pdk") or (project.get("pdk") or {}).get("id") or "").strip()
    raw_extra = drc_cfg.get("params") if isinstance(drc_cfg.get("params"), dict) else {}

    if _is_seancer_pa_verify_kind(job_kind):
        extra = {
            str(k).strip(): v
            for k, v in raw_extra.items()
            if str(k).strip() and str(k).strip().lower() not in _CALIBRE_ONLY_DRC_PARAMS
        }
        extra_low = {k.lower(): v for k, v in extra.items()}
        sets: list[tuple[str, str]] = []
        seen: set[str] = set()

        def _add(key: str, val: Any) -> None:
            if val is None:
                return
            sval = _format_seancer_value(val)
            if not sval:
                return
            klow = key.lower()
            if klow in seen:
                return
            seen.add(klow)
            sets.append((key, sval))

        _add("pdk", extra_low.get("pdk") if "pdk" in extra_low else remote_pdk)
        _add("top", top or (extra_low.get("top") if "top" in extra_low else drc_cfg.get("top")))
        _add("threads", extra_low.get("threads") if "threads" in extra_low else drc_cfg.get("threads"))

        save_rdb_raw = extra_low.get("save_rdb") if "save_rdb" in extra_low else drc_cfg.get("save_rdb")
        if save_rdb_raw is not None:
            _add("save_rdb", _parse_seancer_bool(save_rdb_raw, "save_rdb"))

        for k, v in extra.items():
            if k.lower() not in seen and v is not None:
                _add(k, v)
        return inputs, sets

    extra_params = {str(k): v for k, v in raw_extra.items()}
    sets = []
    if remote_pdk and "pdk" not in extra_params:
        sets.append(("pdk", remote_pdk))
    if drc_cfg.get("rule") and "rule" not in extra_params:
        sets.append(("rule", str(drc_cfg["rule"])))
    if top and "top" not in extra_params:
        sets.append(("top", str(top)))
    for k, v in extra_params.items():
        if v is not None:
            sets.append((str(k), _format_seancer_value(v)))
    return inputs, sets


def _build_seancer_lvs_spec(
    *,
    job_kind: str,
    lvs_cfg: dict[str, Any],
    project: dict[str, Any],
    layout_input: str,
    schematic_input: str,
    top: str | None,
    subckt_name: str | None,
    no_server_device_map: bool,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Assemble Seancer `--in` and `--set` pairs for layout.pa-verify-lvs@1 or layout.calibre-lvs@1."""
    inputs: list[tuple[str, str]] = [("layout", layout_input), ("schematic", schematic_input)]
    remote_pdk = str(lvs_cfg.get("pdk") or (project.get("pdk") or {}).get("id") or "").strip()
    raw_extra = lvs_cfg.get("params") if isinstance(lvs_cfg.get("params"), dict) else {}

    if _is_seancer_pa_verify_kind(job_kind):
        extra = {
            str(k).strip(): v
            for k, v in raw_extra.items()
            if str(k).strip() and str(k).strip().lower() not in _CALIBRE_ONLY_LVS_PARAMS
        }
        extra_low = {k.lower(): v for k, v in extra.items()}
        sets: list[tuple[str, str]] = []
        seen: set[str] = set()

        def _add(key: str, val: Any) -> None:
            if val is None:
                return
            sval = _format_seancer_value(val)
            if not sval:
                return
            klow = key.lower()
            if klow in seen:
                return
            seen.add(klow)
            sets.append((key, sval))

        _add("pdk", extra_low.get("pdk") if "pdk" in extra_low else remote_pdk)
        eff_top = top or (extra_low.get("top") if "top" in extra_low else lvs_cfg.get("top"))
        _add("top", eff_top)

        if "schematic_top" in extra_low and extra_low["schematic_top"] is not None:
            _add("schematic_top", extra_low["schematic_top"])
        elif lvs_cfg.get("schematic_top") is not None:
            _add("schematic_top", lvs_cfg["schematic_top"])
        elif subckt_name and subckt_name != eff_top:
            _add("schematic_top", subckt_name)

        _add("threads", extra_low.get("threads") if "threads" in extra_low else lvs_cfg.get("threads"))

        save_rep_raw = extra_low.get("save_report") if "save_report" in extra_low else lvs_cfg.get("save_report")
        if save_rep_raw is not None:
            _add("save_report", _parse_seancer_bool(save_rep_raw, "save_report"))

        save_ext_raw = extra_low.get("save_extracted") if "save_extracted" in extra_low else lvs_cfg.get("save_extracted")
        if save_ext_raw is not None:
            _add("save_extracted", _parse_seancer_bool(save_ext_raw, "save_extracted"))

        for k, v in extra.items():
            if k.lower() not in seen and v is not None:
                _add(k, v)
        return inputs, sets

    extra_params = {str(k): v for k, v in raw_extra.items()}
    sets = []
    if remote_pdk and "pdk" not in extra_params:
        sets.append(("pdk", remote_pdk))
    if lvs_cfg.get("rule") and "rule" not in extra_params:
        sets.append(("rule", str(lvs_cfg["rule"])))
    if top and "top" not in extra_params:
        sets.append(("top", str(top)))
    if subckt_name and subckt_name != top and "schematic_top" not in extra_params:
        sets.append(("schematic_top", subckt_name))
    if no_server_device_map and "device_map" not in extra_params:
        sets.append(("device_map", "false"))
    for k, v in extra_params.items():
        if v is not None:
            sets.append((str(k), _format_seancer_value(v)))
    return inputs, sets


def _resolve_optional_pex_ground(cli_ground: Any, pex_cfg: dict[str, Any]) -> str | None:
    raw = cli_ground if cli_ground is not None else pex_cfg.get("ground")
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"Unsupported PEX ground value: {raw!r} (expected net name or '0').")
    val = str(raw).strip()
    return val if val else None


def _resolve_optional_pex_ground_export(cli_ground_export: Any, pex_cfg: dict[str, Any]) -> str | None:
    raw = cli_ground_export if cli_ground_export is not None else pex_cfg.get("ground_export")
    if raw is None:
        return None
    val = str(raw).strip().lower()
    if not val:
        return None
    if val not in ("none", "global"):
        raise ValueError(
            f"Unsupported PEX ground_export value: {raw!r} (expected 'none' or 'global')."
        )
    return val


def _build_seancer_pex_spec(
    *,
    job_kind: str,
    pex_cfg: dict[str, Any],
    project: dict[str, Any],
    pdk_dir: Path | None,
    layout_input: str,
    schematic_input: str | None,
    top: str | None,
    subckt_name: str | None,
    cli_extract: str | None,
    cli_pex_mode: str | None,
    cli_no_coupling: bool,
    no_server_device_map: bool,
    cli_pex_ground: str | None = None,
    cli_pex_ground_export: str | None = None,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], dict[str, Any]]:
    """Assemble Seancer `--in`, `--set`, and metadata for layout.pa-verify-pex@1 or layout.calibre-pex@1."""
    remote_pdk = str(pex_cfg.get("pdk") or (project.get("pdk") or {}).get("id") or "").strip()
    raw_extra = pex_cfg.get("params") if isinstance(pex_cfg.get("params"), dict) else {}

    if _is_seancer_pa_verify_kind(job_kind):
        if cli_pex_ground is not None and str(cli_pex_ground).strip():
            raise ValueError(
                "--pex-ground is only supported for layout.calibre-pex@1, not layout.pa-verify-pex@1 "
                "(for open pa-verify PEX, override substrate_net via --pex-stack / --stack)."
            )
        if cli_pex_ground_export is not None and str(cli_pex_ground_export).strip():
            raise ValueError(
                "--pex-ground-export is only supported for layout.calibre-pex@1, not layout.pa-verify-pex@1."
            )
        extra = {
            str(k).strip(): v
            for k, v in raw_extra.items()
            if str(k).strip() and str(k).strip().lower() not in _CALIBRE_ONLY_PEX_PARAMS
        }
        extra_low = {k.lower(): v for k, v in extra.items()}

        # Separate Seancer scheduling mode (--mode batch|call) from extraction mode (--set mode=c|rc)
        raw_sched = pex_cfg.get("schedule_mode")
        cfg_mode_raw = str(pex_cfg.get("mode") or "").strip().lower()
        if raw_sched is not None and str(raw_sched).strip():
            sched_mode = str(raw_sched).strip().lower()
        elif cfg_mode_raw in ("batch", "call"):
            sched_mode = cfg_mode_raw
        elif cfg_mode_raw in ("", "c", "rc"):
            sched_mode = "batch"
        else:
            raise ValueError(
                f"Unsupported Seancer PEX scheduling mode: {cfg_mode_raw!r} (expected 'batch' or 'call')."
            )
        if sched_mode not in ("batch", "call"):
            raise ValueError(
                f"Unsupported Seancer PEX scheduling mode: {sched_mode!r} (expected 'batch' or 'call')."
            )

        # Resolve extraction mode (c|rc, default rc): CLI --pex-mode > params.mode > pex_mode > mode(c|rc) > rc
        if cli_pex_mode is not None and str(cli_pex_mode).strip():
            pex_mode_val = str(cli_pex_mode).strip().lower()
        elif "mode" in extra_low and extra_low["mode"] is not None and str(extra_low["mode"]).strip():
            pex_mode_val = str(extra_low["mode"]).strip().lower()
        elif pex_cfg.get("pex_mode") is not None and str(pex_cfg.get("pex_mode")).strip():
            pex_mode_val = str(pex_cfg["pex_mode"]).strip().lower()
        elif cfg_mode_raw in ("c", "rc"):
            pex_mode_val = cfg_mode_raw
        else:
            pex_mode_val = "rc"
        if pex_mode_val not in ("c", "rc"):
            raise ValueError(
                f"Unsupported layout.pa-verify-pex@1 mode: {pex_mode_val!r} (expected 'c' or 'rc')."
            )

        # Resolve coupling (true|false, default true): CLI --pex-no-coupling > params.coupling > config
        if cli_no_coupling:
            coupling_bool = False
        elif "coupling" in extra_low and extra_low["coupling"] is not None:
            coupling_bool = _parse_seancer_bool(extra_low["coupling"], "coupling")
        elif pex_cfg.get("coupling") is not None:
            coupling_bool = _parse_seancer_bool(pex_cfg["coupling"], "coupling")
        elif pex_cfg.get("no_coupling") is not None:
            coupling_bool = not _parse_seancer_bool(pex_cfg["no_coupling"], "no_coupling")
        else:
            coupling_bool = True

        inputs: list[tuple[str, str]] = [("layout", layout_input)]
        if schematic_input:
            inputs.append(("schematic", schematic_input))

        sets: list[tuple[str, str]] = []
        seen: set[str] = set()

        def _add(key: str, val: Any) -> None:
            if val is None:
                return
            sval = _format_seancer_value(val)
            if not sval:
                return
            klow = key.lower()
            if klow in seen:
                return
            seen.add(klow)
            sets.append((key, sval))

        _add("pdk", extra_low.get("pdk") if "pdk" in extra_low else remote_pdk)
        eff_top = top or subckt_name or (extra_low.get("top") if "top" in extra_low else pex_cfg.get("top"))
        _add("top", eff_top)
        _add("mode", pex_mode_val)
        _add("coupling", coupling_bool)

        for k, v in extra.items():
            if k.lower() not in seen and v is not None:
                _add(k, v)

        return (
            inputs,
            sets,
            {
                "sched_mode": sched_mode,
                "pex_mode": pex_mode_val,
                "coupling": coupling_bool,
                "extract": None,
                "ground": None,
                "ground_export": None,
            },
        )

    # Calibre PEX and other legacy Seancer PEX kinds (100% backwards-compatible)
    sched_mode = str(pex_cfg.get("mode") or "batch").strip().lower()
    if sched_mode not in ("batch", "call"):
        raise ValueError(
            f"Unsupported Seancer PEX scheduling mode: {sched_mode!r} (expected 'batch' or 'call')."
        )
    pex_extract = _resolve_calibre_pex_extract(pdk_dir, pex_cfg, cli_extract, cli_pex_mode)
    extra_params = {str(k): v for k, v in raw_extra.items()}
    is_calibre_pex = "calibre" in str(job_kind or "").strip().lower()
    pex_ground = _resolve_optional_pex_ground(cli_pex_ground, pex_cfg) if is_calibre_pex else None
    pex_ground_export = (
        _resolve_optional_pex_ground_export(cli_pex_ground_export, pex_cfg) if is_calibre_pex else None
    )
    cli_ground_explicit = is_calibre_pex and cli_pex_ground is not None and bool(str(cli_pex_ground).strip())
    cli_ge_explicit = (
        is_calibre_pex and cli_pex_ground_export is not None and bool(str(cli_pex_ground_export).strip())
    )
    inputs = [("layout", layout_input)]
    if schematic_input:
        inputs.append(("schematic", schematic_input))
    sets = []
    if remote_pdk and "pdk" not in extra_params:
        sets.append(("pdk", remote_pdk))
    if pex_cfg.get("rule") and "rule" not in extra_params:
        sets.append(("rule", str(pex_cfg["rule"])))
    if pex_extract and "extract" not in extra_params:
        sets.append(("extract", pex_extract))
    if top and "top" not in extra_params:
        sets.append(("top", str(top)))
    if subckt_name and subckt_name != top and "schematic_top" not in extra_params:
        sets.append(("schematic_top", subckt_name))
    if no_server_device_map and "device_map" not in extra_params:
        sets.append(("device_map", "false"))
    if pex_ground is not None and (cli_ground_explicit or "ground" not in extra_params):
        sets.append(("ground", pex_ground))
    if pex_ground_export is not None and (cli_ge_explicit or "ground_export" not in extra_params):
        sets.append(("ground_export", pex_ground_export))
    for k, v in extra_params.items():
        if v is None:
            continue
        if cli_ground_explicit and k == "ground":
            continue
        if cli_ge_explicit and k == "ground_export":
            continue
        sets.append((str(k), _format_seancer_value(v)))
    if pex_ground is None and "ground" in extra_params and extra_params["ground"] is not None:
        pex_ground = _format_seancer_value(extra_params["ground"]) or None
    if (
        pex_ground_export is None
        and "ground_export" in extra_params
        and extra_params["ground_export"] is not None
    ):
        pex_ground_export = _format_seancer_value(extra_params["ground_export"]).lower() or None
    return (
        inputs,
        sets,
        {
            "sched_mode": sched_mode,
            "pex_mode": None,
            "coupling": None,
            "extract": pex_extract,
            "ground": pex_ground,
            "ground_export": pex_ground_export,
        },
    )


def _preflight_seancer_usage(
    seancer_bin: str,
    cfg: dict[str, Any],
    min_budget_cpu_min: float | None,
    cwd: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run lightweight `seancer --json usage` pre-flight check before live submission.

    Degrades gracefully if an older Seancer client does not support `usage`.
    Blocks submission when `can_submit: false`, `in_debt: true`, or balance < min_budget_cpu_min.
    """
    cmd = [seancer_bin, "--json", "usage"]
    server = str(cfg.get("server") or "").strip()
    if server:
        cmd.extend(["--server", server])
    res = run_cmd(cmd, cwd=cwd, dry_run=False)
    step: dict[str, Any] = {"step": "seancer_usage_preflight", "returncode": res["returncode"], "cmd": cmd}
    payload = _parse_json_maybe(res["stdout"])
    if res["returncode"] == 2 or not isinstance(payload, dict):
        info = {
            "checked": False,
            "degraded": True,
            "blocked": False,
            "note": "seancer usage unsupported or returned non-JSON; proceeding with submit.",
        }
        return info, step

    # Collect quota/budget records from top-level, nested quota/billing/budget, or servers[]
    records: list[dict[str, Any]] = []
    if any(k in payload for k in ("can_submit", "in_debt", "balance", "cap")):
        records.append(payload)
    for nest_key in ("quota", "billing", "budget"):
        if isinstance(payload.get(nest_key), dict):
            records.append(payload[nest_key])
    for srv in payload.get("servers") or []:
        if not isinstance(srv, dict):
            continue
        if server and str(srv.get("name") or srv.get("server") or "").strip() not in ("", server):
            continue
        if any(k in srv for k in ("can_submit", "in_debt", "balance", "cap")):
            records.append(srv)
        for nest_key in ("quota", "billing", "budget"):
            if isinstance(srv.get(nest_key), dict):
                records.append(srv[nest_key])

    blocked_reason: str | None = None
    warnings_list: list[str] = []
    min_seen_balance: float | None = None
    for rec in records:
        if rec.get("can_submit") is False:
            blocked_reason = "Seancer gateway reports can_submit=false (quota exhausted or blocked)."
            break
        if rec.get("in_debt") is True:
            blocked_reason = "Seancer gateway reports in_debt=true."
            break
        bal = rec.get("balance")
        cap = rec.get("cap")
        if isinstance(bal, (int, float)):
            f_bal = float(bal)
            if min_seen_balance is None or f_bal < min_seen_balance:
                min_seen_balance = f_bal
            if min_budget_cpu_min is not None and f_bal < min_budget_cpu_min:
                blocked_reason = (
                    f"Seancer compute balance ({f_bal}) is below --min-budget-cpu-min ({min_budget_cpu_min})."
                )
                break
            if isinstance(cap, (int, float)) and float(cap) > 0 and (f_bal / float(cap)) < 0.10:
                warnings_list.append(f"Low Seancer compute balance: {f_bal}/{cap} ({rec.get('unit') or 'cpu-min'}).")

    info = {
        "checked": True,
        "degraded": False,
        "blocked": blocked_reason is not None,
        "balance": min_seen_balance,
        "warnings": warnings_list,
    }
    if blocked_reason:
        info["reason"] = blocked_reason
    return info, step


def _extract_seancer_output_metadata(info: dict[str, Any], fetch_dir: Path | None) -> bool:
    """Populate server_only ref/summary/preview fields from Seancer outputs; return pex_server_only."""
    outputs = info.get("outputs") if isinstance(info.get("outputs"), dict) else {}

    def _resolve_local(entry_key: str, default_name: str) -> Path | None:
        ent = outputs.get(entry_key)
        if isinstance(ent, dict) and ent.get("local"):
            cand = Path(str(ent["local"]))
            if not cand.is_absolute() and fetch_dir is not None:
                cand = (fetch_dir / cand).resolve()
            if cand.is_file():
                return cand.resolve()
        if fetch_dir is not None:
            cand = fetch_dir / default_name
            if cand.is_file():
                return cand.resolve()
        return None

    lay_out = outputs.get("layout")
    if isinstance(lay_out, dict):
        if lay_out.get("ref"):
            info["layout_ref"] = str(lay_out["ref"]).strip()
        info["layout_server_only"] = bool(lay_out.get("server_only", False))
        if lay_out.get("sha256"):
            info["gds_sha256"] = str(lay_out["sha256"]).strip()
        if lay_out.get("local"):
            info["layout_local"] = str(lay_out["local"])

    bs_path = _resolve_local("build_summary", "build-summary.json")
    if bs_path is not None:
        info["build_summary_path"] = str(bs_path)
        parsed_bs = _parse_json_maybe(bs_path.read_text(encoding="utf-8", errors="replace"))
        if parsed_bs is not None:
            info["build_summary"] = parsed_bs

    prev_path = _resolve_local("preview_png", "preview.png")
    if prev_path is not None:
        info["preview_png"] = str(prev_path)

    pex_server_only = False
    pex_out = outputs.get("pex_archive")
    if isinstance(pex_out, dict):
        if pex_out.get("ref"):
            info["pex_ref"] = str(pex_out["ref"]).strip()
        pex_server_only = bool(pex_out.get("server_only", False))
        info["pex_server_only"] = pex_server_only
        if pex_out.get("sha256"):
            info["pex_archive_sha256"] = str(pex_out["sha256"]).strip()

    ps_path = _resolve_local("pex_summary", "pex-summary.json")
    if ps_path is not None:
        info["pex_summary_path"] = str(ps_path)
        parsed_ps = _parse_json_maybe(ps_path.read_text(encoding="utf-8", errors="replace"))
        if parsed_ps is not None:
            info["pex_summary"] = parsed_ps

    pex_sp_path: Path | None = None
    for sp_key in ("pex_sp", "pex_netlist", "netlist", "pex"):
        pex_sp_path = _resolve_local(sp_key, "pex.sp")
        if pex_sp_path is not None:
            break
    if pex_sp_path is not None:
        info["pex_sp"] = str(pex_sp_path)

    diag_files: list[str] = []
    seen_diag: set[str] = set()

    def _add_diag(p: Path) -> None:
        rp = str(p.resolve())
        if rp not in seen_diag:
            seen_diag.add(rp)
            diag_files.append(rp)

    for ent in outputs.values():
        if isinstance(ent, dict) and ent.get("local"):
            cand = Path(str(ent["local"]))
            if not cand.is_absolute() and fetch_dir is not None:
                cand = fetch_dir / cand
            if cand.is_file():
                _add_diag(cand)
    if fetch_dir is not None and fetch_dir.is_dir():
        for fname in (
            "spectre.out",
            "spectre.log",
            "ngspice.log",
            "sim.log",
            "stdout.log",
            "stderr.log",
            "raw.tar.gz",
        ):
            cand = fetch_dir / fname
            if cand.is_file():
                _add_diag(cand)
    if diag_files:
        info["diagnostic_files"] = diag_files

    ref_net, ref_warns = _extract_seancer_reference_net(info)
    if ref_net is not None:
        info["reference_net"] = ref_net
    if ref_warns:
        existing_w = list(info.get("warnings") or [])
        for w in ref_warns:
            if w not in existing_w:
                existing_w.append(w)
        info["warnings"] = existing_w

    return pex_server_only


def _extract_seancer_reference_net(info: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    """Extract `summary.reference_net` (or `pex_summary.reference_net`) and build non-blocking warnings."""
    ref_net: dict[str, Any] | None = None
    for container_key in ("summary", "pex_summary"):
        cont = info.get(container_key)
        if isinstance(cont, dict) and isinstance(cont.get("reference_net"), dict):
            ref_net = cont["reference_net"]
            break
    if ref_net is None:
        return None, []

    warnings_out: list[str] = []
    binding = str(ref_net.get("binding") or "").strip()
    net_name = str(ref_net.get("net") or ref_net.get("name") or ref_net.get("ground") or "").strip()
    raw_warns = ref_net.get("warnings")
    extra_warns: list[str] = []
    if isinstance(raw_warns, list):
        extra_warns = [str(w).strip() for w in raw_warns if str(w).strip()]
    elif isinstance(raw_warns, str) and raw_warns.strip():
        extra_warns = [raw_warns.strip()]

    if binding.lower() == "floating_internal":
        net_desc = f" (net={net_name})" if net_name else ""
        warnings_out.append(
            f"PEX reference_net binding is 'floating_internal'{net_desc}: "
            "extracted ground/substrate reference is not bound to a top-level port; "
            "verify testbench reference connection or pass --pex-ground / --pex-ground-export global."
        )
    for w in extra_warns:
        if w not in warnings_out:
            warnings_out.append(w)
    return ref_net, warnings_out


_SIGSEGV_EXIT_CODES = (139, -11)


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _extract_seancer_payload_fields(payload: Any) -> dict[str, Any]:
    """Normalize handle, task_id, kind, state, verdict, summary, and outputs from Seancer JSON."""
    if not isinstance(payload, dict):
        return {}
    task_obj = payload.get("task") if isinstance(payload.get("task"), dict) else {}
    if not task_obj and isinstance(payload.get("tasks"), list) and payload["tasks"]:
        if isinstance(payload["tasks"][0], dict):
            task_obj = payload["tasks"][0]
    res_obj = payload.get("result") if isinstance(payload.get("result"), dict) else {}
    if not res_obj and isinstance(task_obj.get("result"), dict):
        res_obj = task_obj["result"]

    handle = payload.get("handle") or task_obj.get("handle")
    task_id = (
        payload.get("task_id")
        or task_obj.get("task_id")
        or task_obj.get("id")
        or res_obj.get("task_id")
    )
    if not task_id and isinstance(handle, str) and "/" in handle:
        cand_id = handle.rsplit("/", 1)[-1].strip()
        if cand_id:
            task_id = cand_id
    kind = payload.get("kind") or task_obj.get("kind") or res_obj.get("kind")
    state = payload.get("state") or task_obj.get("state") or res_obj.get("state")
    verdict = payload.get("verdict") if payload.get("verdict") is not None else res_obj.get("verdict")
    summary_obj = payload.get("summary") if payload.get("summary") is not None else res_obj.get("summary")
    outputs_obj = payload.get("outputs") if payload.get("outputs") is not None else res_obj.get("outputs")
    return {
        "handle": handle,
        "task_id": task_id,
        "kind": kind,
        "state": state,
        "verdict": verdict,
        "summary": summary_obj,
        "outputs": outputs_obj,
    }


def _merge_seancer_info(info: dict[str, Any], fields: dict[str, Any]) -> None:
    """Merge Seancer result/status/wait fields into `info` without dropping earlier diagnostics."""
    if fields.get("handle"):
        info["handle"] = fields["handle"]
    if fields.get("task_id"):
        info["task_id"] = fields["task_id"]
    if fields.get("kind"):
        info["job_kind"] = fields["kind"]
    if fields.get("state"):
        info["state"] = fields["state"]
    if fields.get("verdict") is not None:
        info["verdict"] = fields["verdict"]
    if fields.get("outputs") is not None:
        info["outputs"] = fields["outputs"]
    incoming_summary = fields.get("summary")
    if incoming_summary is not None:
        if isinstance(incoming_summary, dict) and isinstance(info.get("summary"), dict):
            merged = dict(info["summary"])
            merged.update(incoming_summary)
            info["summary"] = merged
        else:
            info["summary"] = incoming_summary


def _evaluate_seancer_sim_result(
    *,
    job_kind: str,
    outer_returncode: int,
    payload: Any,
    state: Any,
    verdict: Any,
    summary: Any,
    strict_sim_exit: bool = False,
) -> dict[str, Any]:
    """Fail-closed Seancer simulation verdict evaluator (shared by direct & resumed paths).

    Pass Condition A (clean exit):
      - outer_returncode == 0, payload.ok is True, state == "succeeded", verdict not failing
      - summary.errors in (None, 0)
      - summary.exit_code in (None, 0)
      - summary.raw_exit_code in (None, 0)
      - summary.teardown_sigsegv in (None, False)

    Pass Condition B (verified Spectre teardown SIGSEGV recovery, unless strict_sim_exit=True):
      - outer_returncode == 0, payload.ok is True, state == "succeeded", verdict not failing
      - summary.errors in (None, 0)
      - summary.teardown_sigsegv is True and summary.waveform_verified is True
      - At least one of summary.exit_code / summary.raw_exit_code is present, and every
        present value is a strict int in (139, -11)
      -> Passes with explicit warning, `teardown_sigsegv_recovered=True`, and `recovery_note`.

    All other cases fail closed.
    """
    if outer_returncode != 0:
        err_obj = payload.get("error") if isinstance(payload, dict) else None
        return {
            "ok": False,
            "status": "failed",
            "teardown_sigsegv_recovered": False,
            "recovery_note": None,
            "warnings": [],
            "error": str(err_obj) if err_obj else f"seancer exited with code {outer_returncode}",
        }
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        err_obj = payload.get("error") if isinstance(payload, dict) else None
        return {
            "ok": False,
            "status": "failed",
            "teardown_sigsegv_recovered": False,
            "recovery_note": None,
            "warnings": [],
            "error": str(err_obj) if err_obj else "seancer returned non-JSON or ok!=true",
        }

    state_low = str(state or "").strip().lower()
    if state_low != "succeeded":
        return {
            "ok": False,
            "status": "failed",
            "teardown_sigsegv_recovered": False,
            "recovery_note": None,
            "warnings": [],
            "error": f"Fail-closed: remote simulation state is {state!r} (expected 'succeeded').",
        }

    verdict_low = str(verdict or "").strip().lower()
    if verdict_low in ("fail", "failed", "error", "not_compared"):
        return {
            "ok": False,
            "status": "failed",
            "teardown_sigsegv_recovered": False,
            "recovery_note": None,
            "warnings": [],
            "error": f"Fail-closed: remote simulation reported failing verdict {verdict!r}.",
        }

    if summary is None:
        return {
            "ok": True,
            "status": "verified",
            "teardown_sigsegv_recovered": False,
            "recovery_note": None,
            "warnings": [],
            "error": None,
        }
    if not isinstance(summary, dict):
        return {
            "ok": False,
            "status": "failed",
            "teardown_sigsegv_recovered": False,
            "recovery_note": None,
            "warnings": [],
            "error": f"Fail-closed: invalid simulation summary type {type(summary).__name__}.",
        }

    errors_val = summary.get("errors")
    if errors_val is not None and not (_is_strict_int(errors_val) and errors_val == 0):
        return {
            "ok": False,
            "status": "failed",
            "teardown_sigsegv_recovered": False,
            "recovery_note": None,
            "warnings": [],
            "error": f"Fail-closed: simulation summary reported non-zero or invalid errors={errors_val!r}.",
        }

    exit_code = summary.get("exit_code")
    raw_exit_code = summary.get("raw_exit_code")
    teardown_sigsegv = summary.get("teardown_sigsegv")
    waveform_verified = summary.get("waveform_verified")

    clean_exit_code = exit_code is None or (_is_strict_int(exit_code) and exit_code == 0)
    clean_raw_exit_code = raw_exit_code is None or (_is_strict_int(raw_exit_code) and raw_exit_code == 0)
    clean_teardown = teardown_sigsegv in (None, False)

    if clean_exit_code and clean_raw_exit_code and clean_teardown:
        return {
            "ok": True,
            "status": "verified",
            "teardown_sigsegv_recovered": False,
            "recovery_note": None,
            "warnings": [],
            "error": None,
        }

    if teardown_sigsegv is True and _is_seancer_spectre_kind(job_kind):
        has_any_exit = (exit_code is not None) or (raw_exit_code is not None)
        exit_code_sigsegv = (exit_code is None) or (
            _is_strict_int(exit_code) and exit_code in _SIGSEGV_EXIT_CODES
        )
        raw_exit_code_sigsegv = (raw_exit_code is None) or (
            _is_strict_int(raw_exit_code) and raw_exit_code in _SIGSEGV_EXIT_CODES
        )
        if waveform_verified is not True:
            return {
                "ok": False,
                "status": "failed",
                "teardown_sigsegv_recovered": False,
                "recovery_note": None,
                "warnings": [],
                "error": (
                    "Fail-closed: summary.teardown_sigsegv=true without summary.waveform_verified=true "
                    f"(waveform_verified={waveform_verified!r}, exit_code={exit_code!r}, "
                    f"raw_exit_code={raw_exit_code!r})."
                ),
            }
        if not (has_any_exit and exit_code_sigsegv and raw_exit_code_sigsegv):
            return {
                "ok": False,
                "status": "failed",
                "teardown_sigsegv_recovered": False,
                "recovery_note": None,
                "warnings": [],
                "error": (
                    "Fail-closed: summary.teardown_sigsegv=true has exit codes outside (139, -11) "
                    f"(exit_code={exit_code!r}, raw_exit_code={raw_exit_code!r})."
                ),
            }
        if strict_sim_exit:
            return {
                "ok": False,
                "status": "failed",
                "teardown_sigsegv_recovered": False,
                "recovery_note": None,
                "warnings": [],
                "error": (
                    "Fail-closed (--strict-sim-exit): rejected Spectre teardown SIGSEGV recovery "
                    f"despite waveform_verified=true (exit_code={exit_code!r}, raw_exit_code={raw_exit_code!r})."
                ),
            }
        raw_files = summary.get("raw_files")
        raw_files_part = f", raw_files={raw_files}" if _is_strict_int(raw_files) else ""
        note = (
            f"Recovered Spectre teardown SIGSEGV ({job_kind}; "
            f"exit_code={exit_code}, raw_exit_code={raw_exit_code}, "
            f"errors={errors_val if errors_val is not None else 0}, "
            f"waveform_verified=true{raw_files_part}). "
            "Accepted via waveform-verified teardown recovery contract; "
            "pass --strict-sim-exit to require clean exit 0."
        )
        return {
            "ok": True,
            "status": "verified",
            "teardown_sigsegv_recovered": True,
            "recovery_note": note,
            "warnings": [note],
            "error": None,
        }

    return {
        "ok": False,
        "status": "failed",
        "teardown_sigsegv_recovered": False,
        "recovery_note": None,
        "warnings": [],
        "error": (
            "Fail-closed: simulation reported non-zero or invalid exit status "
            f"(exit_code={exit_code!r}, raw_exit_code={raw_exit_code!r}, "
            f"teardown_sigsegv={teardown_sigsegv!r}, waveform_verified={waveform_verified!r})."
        ),
    }


def _finalize_seancer_fetched_outputs(info: dict[str, Any], fetch_dir: Path | None) -> None:
    """Extract metadata and safe archives from fetched Seancer outputs without removing diagnostics."""
    pex_server_only = _extract_seancer_output_metadata(info, fetch_dir)
    if fetch_dir is None:
        return
    outputs_map = info.get("outputs") if isinstance(info.get("outputs"), dict) else {}
    raw_server_only = bool((outputs_map.get("raw_archive") or {}).get("server_only", False))
    raw_tar = fetch_dir / "raw.tar.gz"
    if not raw_server_only and raw_tar.is_file():
        info["extracted_raw"] = _safe_extract_tar_gz(raw_tar, fetch_dir)
    pex_tar = fetch_dir / "pex.tar.gz"
    if not pex_server_only and pex_tar.is_file():
        info["extracted_pex"] = _safe_extract_tar_gz(pex_tar, fetch_dir)
        info["extracted_pex_dir"] = str(fetch_dir)
        if "pex_sp" not in info and (fetch_dir / "pex.sp").is_file():
            info["pex_sp"] = str((fetch_dir / "pex.sp").resolve())


def _apply_seancer_sim_guard(
    *,
    job_kind: str,
    outer_returncode: int,
    payload: Any,
    info: dict[str, Any],
    sub_steps: list[dict[str, Any]],
    step_prefix: str,
    strict_sim_exit: bool,
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """Run the unified fail-closed simulation verdict guard and annotate recovery warnings."""
    eval_res = _evaluate_seancer_sim_result(
        job_kind=job_kind,
        outer_returncode=outer_returncode,
        payload=payload,
        state=info.get("state"),
        verdict=info.get("verdict"),
        summary=info.get("summary"),
        strict_sim_exit=strict_sim_exit,
    )
    if not eval_res["ok"]:
        info["status"] = "failed"
        info["ok"] = False
        info["teardown_sigsegv_recovered"] = False
        info["error"] = eval_res["error"]
        return "failed", info, sub_steps
    if eval_res["teardown_sigsegv_recovered"]:
        info["teardown_sigsegv_recovered"] = True
        info["recovery_note"] = eval_res["recovery_note"]
        info["warnings"] = list(eval_res["warnings"])
        sub_steps.append(
            {
                "step": f"{step_prefix}_seancer_teardown_recovery",
                "returncode": 0,
                "teardown_sigsegv_recovered": True,
                "note": eval_res["recovery_note"],
            }
        )
    else:
        info["teardown_sigsegv_recovered"] = False
    info["status"] = "verified"
    info["ok"] = True
    return "verified", info, sub_steps


def _submit_seancer_job(
    *,
    seancer_bin: str,
    job_kind: str,
    inputs: list[tuple[str, str]],
    sets: list[tuple[str, str]],
    run_id: str,
    cfg: dict[str, Any],
    wait: str | None,
    fetch_mode: str,
    fetch_dir: Path,
    cwd: Path,
    dry_run: bool,
    step_prefix: str,
    min_budget_cpu_min: float | None = None,
    skip_usage_check: bool = False,
    strict_sim_exit: bool = False,
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """Submit a live seancer job (opt-in --submit) and classify into the 5-state contract."""
    sub_steps: list[dict[str, Any]] = []
    usage_info: dict[str, Any] | None = None
    if not dry_run and not skip_usage_check:
        usage_info, u_step = _preflight_seancer_usage(seancer_bin, cfg, min_budget_cpu_min, cwd)
        sub_steps.append(u_step)
        if usage_info.get("blocked"):
            return (
                "failed",
                {
                    "status": "failed",
                    "ok": False,
                    "backend": "seancer",
                    "job_kind": job_kind,
                    "usage": usage_info,
                    "error": usage_info.get("reason") or "Blocked by Seancer quota pre-flight.",
                },
                sub_steps,
            )

    cmd = [seancer_bin, "--json", "run", job_kind]
    mode = str(cfg.get("mode") or "").strip()
    if mode:
        cmd.extend(["--mode", mode])
    server = str(cfg.get("server") or "").strip()
    if server:
        cmd.extend(["--server", server])
    if run_id:
        cmd.extend(["--run-id", run_id])
    for k, v in inputs:
        cmd.extend(["--in", f"{k}={v}"])
    for k, v in sets:
        cmd.extend(["--set", f"{k}={v}"])
    eff_wait = wait if wait is not None else (str(cfg.get("wait") or "").strip() or None)
    if eff_wait:
        cmd.extend(["--wait", eff_wait])
    for flag in cfg.get("flags") or []:
        cmd.append(str(flag))

    res = run_cmd(cmd, cwd=cwd, dry_run=dry_run)
    sub_steps.append({"step": f"{step_prefix}_seancer_run", "returncode": res["returncode"], "cmd": cmd})
    if dry_run:
        return (
            "dry_run",
            {
                "status": "dry_run",
                "ok": True,
                "backend": "seancer",
                "job_kind": job_kind,
                "inputs": [{"name": k, "value": v} for k, v in inputs],
                "sets": [{"name": k, "value": v} for k, v in sets],
                "cmd": cmd,
            },
            sub_steps,
        )

    payload = _parse_json_maybe(res["stdout"])
    fields = _extract_seancer_payload_fields(payload)
    handle = fields.get("handle")
    task_id = fields.get("task_id")
    state = fields.get("state")
    verdict = fields.get("verdict")
    summary_obj = fields.get("summary")
    outputs_obj = fields.get("outputs")

    info: dict[str, Any] = {
        "backend": "seancer",
        "job_kind": job_kind,
        "handle": handle,
        "task_id": task_id,
        "state": state,
        "verdict": verdict,
        "summary": summary_obj,
        "outputs": outputs_obj,
        "returncode": res["returncode"],
    }

    if res["returncode"] == 4:
        info["status"] = "handoff"
        info["ok"] = False
        info["note"] = "Remote seancer job is still queued/running; resume with `run_flow.py sim --resume <run_dir|handle>` or `seancer wait <handle>`."
        return "handoff", info, sub_steps

    verdict_low = str(verdict or "").strip().lower()
    state_low = str(state or "").strip().lower()
    succeeded = (
        res["returncode"] == 0
        and isinstance(payload, dict)
        and payload.get("ok") is True
        and state_low in ("", "succeeded")
        and verdict_low not in ("fail", "failed", "error", "not_compared")
    )

    if not succeeded:
        info["status"] = "failed"
        info["ok"] = False
        err_obj = payload.get("error") if isinstance(payload, dict) else None
        if err_obj:
            info["error"] = err_obj
        else:
            info["error"] = _snippet(res["stderr"] or res["stdout"]) or f"seancer exited with code {res['returncode']}"
        if res["stdout"].strip():
            sub_steps[-1]["stdout_snippet"] = _snippet(res["stdout"])
        if res["stderr"].strip():
            sub_steps[-1]["stderr_snippet"] = _snippet(res["stderr"])
        return "failed", info, sub_steps

    final_rc = res["returncode"]
    final_payload: Any = payload
    if handle and fetch_mode != "none":
        fetch_dir.mkdir(parents=True, exist_ok=True)
        fetch_cmd = [
            seancer_bin,
            "--json",
            "result",
            str(handle),
            "--fetch",
            fetch_mode,
            "-o",
            str(fetch_dir),
        ]
        f_res = run_cmd(fetch_cmd, cwd=cwd, dry_run=False)
        sub_steps.append(
            {"step": f"{step_prefix}_seancer_result", "returncode": f_res["returncode"], "cmd": fetch_cmd}
        )
        f_payload = _parse_json_maybe(f_res["stdout"])
        if f_res["returncode"] != 0 or not (isinstance(f_payload, dict) and f_payload.get("ok") is True):
            info["status"] = "failed"
            info["ok"] = False
            info["error"] = _snippet(f_res["stderr"] or f_res["stdout"]) or "seancer result fetch failed"
            return "failed", info, sub_steps
        info["fetched_dir"] = str(fetch_dir)
        _merge_seancer_info(info, _extract_seancer_payload_fields(f_payload))
        _finalize_seancer_fetched_outputs(info, fetch_dir)
        final_rc = f_res["returncode"]
        final_payload = f_payload
    else:
        _finalize_seancer_fetched_outputs(info, None)

    if str(info.get("job_kind") or job_kind).strip().lower().startswith("sim."):
        return _apply_seancer_sim_guard(
            job_kind=str(info.get("job_kind") or job_kind),
            outer_returncode=final_rc,
            payload=final_payload,
            info=info,
            sub_steps=sub_steps,
            step_prefix=step_prefix,
            strict_sim_exit=strict_sim_exit,
        )

    info["status"] = "verified"
    info["ok"] = True
    return "verified", info, sub_steps


def _resume_seancer_job(
    *,
    seancer_bin: str,
    handle: str,
    job_kind: str,
    cfg: dict[str, Any],
    wait: str | None,
    fetch_mode: str,
    fetch_dir: Path,
    cwd: Path,
    step_prefix: str,
    strict_sim_exit: bool = False,
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """Resume an existing Seancer job handle (`wait`/`status` + `result`) with unified fail-closed guard."""
    sub_steps: list[dict[str, Any]] = []
    eff_wait = wait if wait is not None else (str(cfg.get("wait") or "").strip() or None)
    if eff_wait:
        poll_cmd = [seancer_bin, "--json", "wait", str(handle), "--timeout", eff_wait]
        poll_step = f"{step_prefix}_seancer_wait"
    else:
        poll_cmd = [seancer_bin, "--json", "status", str(handle)]
        poll_step = f"{step_prefix}_seancer_status"

    p_res = run_cmd(poll_cmd, cwd=cwd, dry_run=False)
    sub_steps.append({"step": poll_step, "returncode": p_res["returncode"], "cmd": poll_cmd})
    p_payload = _parse_json_maybe(p_res["stdout"])
    p_fields = _extract_seancer_payload_fields(p_payload)

    info: dict[str, Any] = {
        "backend": "seancer",
        "resumed": True,
        "job_kind": str(p_fields.get("kind") or job_kind),
        "handle": p_fields.get("handle") or handle,
        "task_id": p_fields.get("task_id") or (handle.rsplit("/", 1)[-1].strip() if "/" in handle else None),
        "state": p_fields.get("state"),
        "verdict": p_fields.get("verdict"),
        "summary": p_fields.get("summary"),
        "outputs": p_fields.get("outputs"),
        "returncode": p_res["returncode"],
    }

    state_low = str(info.get("state") or "").strip().lower()
    if p_res["returncode"] == 4 or state_low in ("queued", "running", "pending"):
        info["status"] = "handoff"
        info["ok"] = False
        info["note"] = "Remote seancer job is still queued/running; resume again later with `--resume`."
        return "handoff", info, sub_steps

    verdict_low = str(info.get("verdict") or "").strip().lower()
    poll_ok = (
        p_res["returncode"] == 0
        and isinstance(p_payload, dict)
        and p_payload.get("ok") is True
        and state_low in ("", "succeeded")
        and verdict_low not in ("fail", "failed", "error", "not_compared")
    )
    if not poll_ok:
        info["status"] = "failed"
        info["ok"] = False
        err_obj = p_payload.get("error") if isinstance(p_payload, dict) else None
        if err_obj:
            info["error"] = err_obj
        elif state_low and state_low != "succeeded":
            info["error"] = f"Fail-closed: resumed remote job state is {info.get('state')!r} (expected 'succeeded')."
        else:
            info["error"] = _snippet(p_res["stderr"] or p_res["stdout"]) or f"seancer exited with code {p_res['returncode']}"
        if p_res["stdout"].strip():
            sub_steps[-1]["stdout_snippet"] = _snippet(p_res["stdout"])
        if p_res["stderr"].strip():
            sub_steps[-1]["stderr_snippet"] = _snippet(p_res["stderr"])
        return "failed", info, sub_steps

    fetch_cmd = [
        seancer_bin,
        "--json",
        "result",
        str(info["handle"]),
        "--fetch",
        fetch_mode,
    ]
    if fetch_mode != "none":
        fetch_dir.mkdir(parents=True, exist_ok=True)
        fetch_cmd.extend(["-o", str(fetch_dir)])
    f_res = run_cmd(fetch_cmd, cwd=cwd, dry_run=False)
    sub_steps.append({"step": f"{step_prefix}_seancer_result", "returncode": f_res["returncode"], "cmd": fetch_cmd})
    f_payload = _parse_json_maybe(f_res["stdout"])
    if f_res["returncode"] == 4:
        info["status"] = "handoff"
        info["ok"] = False
        info["note"] = "Remote seancer job is still queued/running; resume again later with `--resume`."
        return "handoff", info, sub_steps
    if f_res["returncode"] != 0 or not (isinstance(f_payload, dict) and f_payload.get("ok") is True):
        info["status"] = "failed"
        info["ok"] = False
        info["returncode"] = f_res["returncode"]
        err_obj = f_payload.get("error") if isinstance(f_payload, dict) else None
        info["error"] = str(err_obj) if err_obj else (_snippet(f_res["stderr"] or f_res["stdout"]) or "seancer result fetch failed")
        return "failed", info, sub_steps

    _merge_seancer_info(info, _extract_seancer_payload_fields(f_payload))
    if fetch_mode != "none":
        info["fetched_dir"] = str(fetch_dir)
        _finalize_seancer_fetched_outputs(info, fetch_dir)
    else:
        _finalize_seancer_fetched_outputs(info, None)

    eff_kind = str(info.get("job_kind") or job_kind)
    if eff_kind.strip().lower().startswith("sim."):
        return _apply_seancer_sim_guard(
            job_kind=eff_kind,
            outer_returncode=f_res["returncode"],
            payload=f_payload,
            info=info,
            sub_steps=sub_steps,
            step_prefix=step_prefix,
            strict_sim_exit=strict_sim_exit,
        )

    info["status"] = "verified"
    info["ok"] = True
    return "verified", info, sub_steps


def _parse_json_maybe(text: str) -> Any:
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _resolve_ngspice_scripts_dir(ng_bin: str, prefix: str | None) -> Path | None:
    """Locate `<prefix>/share/ngspice/scripts` containing `spinit` when running ngspice from a prefix."""
    candidates: list[Path] = []
    if prefix:
        candidates.append(Path(prefix).expanduser().resolve() / "share" / "ngspice" / "scripts")
    try:
        candidates.append(Path(ng_bin).resolve().parent.parent / "share" / "ngspice" / "scripts")
    except OSError:
        pass
    for cand in candidates:
        if (cand / "spinit").is_file():
            return cand
    return None


def _resolve_pdk_spinit(pdk_dir: Path | None) -> Path | None:
    """Locate an optional PDK-provided ngspice `spinit` (e.g. `set ngbehavior=hsa`)."""
    if not pdk_dir or not pdk_dir.is_dir():
        return None
    candidates: list[Path] = []
    pdk_json = pdk_dir / "pdk.json"
    if pdk_json.is_file():
        try:
            meta = json.loads(pdk_json.read_text(encoding="utf-8"))
            caps = meta.get("capabilities") or {}
            for cap_key in ("simulation", "models"):
                rel = (caps.get(cap_key) or {}).get("spinit")
                if isinstance(rel, str) and rel.strip():
                    cand = Path(rel.strip()).expanduser()
                    if not cand.is_absolute():
                        cand = (pdk_dir / cand).resolve()
                    candidates.append(cand)
        except (json.JSONDecodeError, OSError):
            pass
    candidates.extend(
        [
            pdk_dir / "frontend" / "models" / "libs.tech" / "combined" / "spinit",
            pdk_dir / "frontend" / "models" / "libs.tech" / "ngspice" / "spinit",
            pdk_dir / "frontend" / "models" / "spinit",
        ]
    )
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def _resolve_spinit_lines(spinit_path: Path, ng_bin: str | None = None) -> list[str]:
    """Read a `spinit` file and absolutize resolvable relative `codemodel`/`osdi` paths."""
    out: list[str] = []
    cm_re = re.compile(r"^(\s*(?:codemodel|osdi)\s+)([^\s]+)(.*)$", re.IGNORECASE)
    ng_bin_dir: Path | None = None
    if ng_bin:
        try:
            ng_bin_dir = Path(ng_bin).resolve().parent
        except OSError:
            ng_bin_dir = None
    for line in spinit_path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = cm_re.match(line)
        if m:
            head, target, tail = m.group(1), m.group(2), m.group(3)
            stripped_t = target.strip("\"'")
            if stripped_t and not stripped_t.startswith("$") and not Path(stripped_t).is_absolute():
                resolved_target: Path | None = None
                for base in (spinit_path.parent, ng_bin_dir):
                    if base is None:
                        continue
                    cand = (base / stripped_t).resolve()
                    if cand.exists():
                        resolved_target = cand
                        break
                if resolved_target is not None:
                    out.append(f"{head}{resolved_target.as_posix()}{tail}")
                    continue
        out.append(line)
    return out


def _same_path(a: Path, b: Path) -> bool:
    try:
        return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))
    except OSError:
        return os.path.normcase(str(a)) == os.path.normcase(str(b))


def _prepare_ngspice_scripts_dir(
    ng_bin: str,
    prefix: str | None,
    pdk_dir: Path | None,
    sim_dir: Path,
    *,
    existing_spice_scripts: str | None = None,
) -> Path | None:
    """Resolve `SPICE_SCRIPTS`, merging prefix `spinit` + PDK `spinit` when applicable.

    - If `existing_spice_scripts` is unset: merges prefix + PDK `spinit` (or returns whichever exists).
    - If `existing_spice_scripts` matches the active prefix's `share/ngspice/scripts` (e.g. exported by
      `env.ps1`/`env.sh`) and a PDK `spinit` exists: merges both into `<sim_dir>/.ngspice_scripts/spinit`.
    - If `existing_spice_scripts` points to any other custom directory: returns `None` to preserve it.
    """
    prefix_dir = _resolve_ngspice_scripts_dir(ng_bin, prefix)
    pdk_spinit = _resolve_pdk_spinit(pdk_dir)

    existing_raw = (existing_spice_scripts or "").strip()
    if existing_raw:
        existing_path = Path(existing_raw).expanduser()
        if prefix_dir is None or not _same_path(existing_path, prefix_dir):
            return None
        if not pdk_spinit:
            return None
        cand_existing_spinit = (existing_path / "spinit").resolve()
        prefix_spinit = cand_existing_spinit if cand_existing_spinit.is_file() else (prefix_dir / "spinit").resolve()
    else:
        prefix_spinit = (prefix_dir / "spinit").resolve() if prefix_dir else None

    if prefix_spinit and pdk_spinit:
        if _same_path(prefix_spinit, pdk_spinit):
            return prefix_dir
        merged_dir = sim_dir / ".ngspice_scripts"
        merged_dir.mkdir(parents=True, exist_ok=True)
        merged_lines: list[str] = [
            "* Merged prefix + PDK spinit (generated by scripts/run_flow.py)",
            *_resolve_spinit_lines(prefix_spinit, ng_bin=ng_bin),
            "",
            "* PDK spinit directives",
            *_resolve_spinit_lines(pdk_spinit, ng_bin=ng_bin),
        ]
        (merged_dir / "spinit").write_text("\n".join(merged_lines) + "\n", encoding="utf-8", newline="\n")
        return merged_dir.resolve()
    if pdk_spinit:
        return pdk_spinit.parent
    return prefix_dir


def _apply_sim_remote_summary_fields(summary: dict[str, Any], s_status: str, s_info: dict[str, Any]) -> None:
    """Propagate Seancer remote handle/task_id, teardown recovery warnings, and diagnostics onto summary."""
    summary["remote"] = s_info
    if s_info.get("job_kind"):
        summary["job_kind"] = s_info["job_kind"]
    if s_info.get("handle"):
        summary["handle"] = s_info["handle"]
    if s_info.get("task_id"):
        summary["task_id"] = s_info["task_id"]
    if s_info.get("fetched_dir"):
        summary["fetched_dir"] = s_info["fetched_dir"]
    if s_info.get("diagnostic_files"):
        summary["diagnostic_files"] = list(s_info["diagnostic_files"])
    if s_info.get("teardown_sigsegv_recovered"):
        summary["teardown_sigsegv_recovered"] = True
        if s_info.get("recovery_note"):
            summary["recovery_note"] = str(s_info["recovery_note"])
    if s_info.get("warnings"):
        warns = list(summary.get("warnings") or [])
        for w in s_info["warnings"]:
            if w not in warns:
                warns.append(w)
        summary["warnings"] = warns
    summary["status"] = s_status
    summary["verified"] = s_status == "verified"
    summary["ok"] = s_status == "verified"
    if s_status == "failed" and s_info.get("error"):
        summary["error"] = str(s_info["error"])


def cmd_sim(args: argparse.Namespace, root: Path, project: dict[str, Any], prefix: str | None) -> dict[str, Any]:
    lib_dir = (root / (args.lib or (project.get("paths") or {}).get("toa_lib") or "toa-lib")).resolve()
    pdk_dir = resolve_pdk_dir(root, project, args.pdk_path, prefix)
    pdk_pack_kind = resolve_pdk_pack_kind(pdk_dir)
    is_stub_pdk = pdk_pack_kind == "stub"
    sim_cfg = (project.get("execution") or {}).get("simulator") or {}
    backend = sim_cfg.get("backend", "ngspice")
    strict_sim_exit = bool(
        getattr(args, "strict_sim_exit", False)
        or (
            _parse_seancer_bool(sim_cfg.get("strict_sim_exit"), "execution.simulator.strict_sim_exit")
            if sim_cfg.get("strict_sim_exit") is not None
            else False
        )
    )

    resume_arg = (getattr(args, "resume", None) or "").strip()
    if resume_arg:
        if backend != "seancer":
            raise ValueError(
                f"--resume requires execution.simulator.backend='seancer', got {backend!r}."
            )
        seancer_bin = find_tool(str(sim_cfg.get("command") or "seancer"), None, prefix)
        if not seancer_bin:
            raise RuntimeError("seancer binary not found on PATH or --prefix / PLAIN_ANALOG_HOME.")

        cand_path = Path(resume_arg).expanduser()
        prior_summary: dict[str, Any] | None = None
        resume_handle: str | None = None
        run_dir: Path
        if cand_path.is_dir() or cand_path.is_file():
            prior_file: Path | None = None
            if cand_path.is_file():
                prior_file = cand_path.resolve()
                run_dir = prior_file.parent
            else:
                run_dir = cand_path.resolve()
                for fname in ("evidence-summary.json", "summary.json"):
                    f_cand = run_dir / fname
                    if f_cand.is_file():
                        prior_file = f_cand
                        break
            if prior_file is None:
                raise ValueError(
                    f"--resume directory {resume_arg!r} does not contain evidence-summary.json or summary.json."
                )
            parsed_prior = _parse_json_maybe(prior_file.read_text(encoding="utf-8"))
            if not isinstance(parsed_prior, dict):
                raise ValueError(f"--resume summary file {prior_file} is not valid JSON.")
            prior_summary = parsed_prior
            prior_remote = prior_summary.get("remote") if isinstance(prior_summary.get("remote"), dict) else {}
            resume_handle = (
                str(
                    prior_summary.get("handle")
                    or prior_remote.get("handle")
                    or prior_summary.get("task_id")
                    or prior_remote.get("task_id")
                    or ""
                ).strip()
                or None
            )
            if not resume_handle:
                raise ValueError(
                    f"--resume summary {prior_file} does not contain a Seancer handle or task_id."
                )
        else:
            resume_handle = resume_arg
            run_dir = make_run_dir(root, project, "sim", args.run_id)

        sim_dir = run_dir / "assemble"
        run_json_path = sim_dir / "toa-run.json"
        if run_json_path.is_file():
            run_spec = json.loads(run_json_path.read_text(encoding="utf-8"))
            sim_info = run_spec.get("simulator") or {}
            results_rel = sim_info.get("results", "results")
            results_dir = sim_dir / results_rel
        else:
            run_spec = {}
            results_dir = run_dir / "results"
        results_dir.mkdir(parents=True, exist_ok=True)

        prior_remote = (
            prior_summary.get("remote")
            if isinstance(prior_summary, dict) and isinstance(prior_summary.get("remote"), dict)
            else {}
        )
        job_kind = str(
            (prior_summary.get("job_kind") if isinstance(prior_summary, dict) else None)
            or prior_remote.get("job_kind")
            or sim_cfg.get("job_type")
            or "sim.spectre@1"
        )
        steps: list[dict[str, Any]] = []
        s_status, s_info, s_steps = _resume_seancer_job(
            seancer_bin=seancer_bin,
            handle=resume_handle,
            job_kind=job_kind,
            cfg=sim_cfg,
            wait=args.wait,
            fetch_mode=args.fetch,
            fetch_dir=results_dir,
            cwd=run_dir,
            step_prefix="sim",
            strict_sim_exit=strict_sim_exit,
        )
        steps.extend(s_steps)
        summary: dict[str, Any] = {
            "schema": "plain-analog-evidence-summary/1",
            "stage": "sim",
            "status": s_status,
            "verified": False,
            "ok": False,
            "dry_run": False,
            "resumed": True,
            "backend": backend,
            "pdk_dir": str(pdk_dir) if pdk_dir else None,
            "pdk_pack_kind": pdk_pack_kind,
            "run_dir": str(run_dir),
            "steps": steps,
            "metrics": None,
        }
        _apply_sim_remote_summary_fields(summary, s_status, s_info)

        analysis = run_spec.get("analysis") or {}
        analysis_entry = analysis.get("entry")
        if summary["status"] == "verified" and analysis_entry:
            if not args.allow_analyze:
                summary["analysis_skipped"] = (
                    "Pass --allow-analyze after human review of analysis.entry (TOA Rule 3)."
                )
            else:
                out_dir = run_dir / "analysis"
                out_dir.mkdir(parents=True, exist_ok=True)
                an_cmd = [sys.executable, "-B", str(analysis_entry), str(results_dir), str(out_dir)]
                an_cwd = sim_dir if sim_dir.is_dir() else run_dir
                an_res = run_cmd(an_cmd, cwd=an_cwd, dry_run=False, env={"PYTHONDONTWRITEBYTECODE": "1"})
                steps.append({"step": "analyze", "returncode": an_res["returncode"], "cmd": an_cmd})
                if an_res["returncode"] != 0:
                    summary["status"] = "failed"
                    summary["verified"] = False
                    summary["ok"] = False
                    summary["error"] = an_res["stderr"] or an_res["stdout"]
                else:
                    metrics_file = out_dir / "metrics.json"
                    if metrics_file.is_file():
                        summary["metrics"] = json.loads(metrics_file.read_text(encoding="utf-8"))
                    if getattr(args, "cleanup_raw", False):
                        removed_archives: list[str] = []
                        for arch in sorted(results_dir.glob("*.tar.gz")):
                            if arch.is_file():
                                arch.unlink()
                                removed_archives.append(arch.name)
                        if removed_archives:
                            summary["cleaned_raw_archives"] = removed_archives

        (run_dir / "evidence-summary.json").write_text(
            json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        return summary

    if not args.tpl:
        raise ValueError("sim requires --tpl <object> unless --resume <handle|run_dir> is specified.")

    toa_bin = find_tool("toa", args.toa, prefix)
    if not toa_bin:
        raise RuntimeError("toa binary not found; install plain-analog/tools or pass --toa / --prefix.")

    pex_ref: str | None = (getattr(args, "pex_ref", None) or "").strip() or None
    if not pex_ref and getattr(args, "pex_run", None):
        pex_ref, _ = _resolve_run_ref(
            str(args.pex_run),
            key="pex_ref",
            summary_files=("summary.json", "verify-summary.json"),
            nested_stage="pex",
        )
        if not pex_ref:
            raise ValueError(
                f"--pex-run {args.pex_run!r} does not contain a 'pex_ref' in summary.json or verify-summary.json."
            )
    if pex_ref and backend != "seancer":
        raise ValueError(
            f"--pex-ref / --pex-run requires execution.simulator.backend='seancer', got {backend!r}."
        )

    tpl_dir = _resolve_toa_object_dir(root, lib_dir, args.tpl)
    tpl_target = str(tpl_dir) if tpl_dir is not None else args.tpl

    sim_warnings: list[str] = []
    extra_model_files: list[str] = []
    if backend == "seancer" and is_stub_pdk:
        declared_models = _collect_tpl_model_files(tpl_dir)
        existing_models: set[str] = set()
        if pdk_dir and (pdk_dir / "frontend" / "models").is_dir():
            for mf in (pdk_dir / "frontend" / "models").rglob("*"):
                if mf.is_file():
                    existing_models.add(mf.name)
        extra_model_files = [m for m in declared_models if m not in existing_models]
        if extra_model_files:
            sim_warnings.append(
                f"Stub PDK ({pdk_dir.name if pdk_dir else 'stub'}) has no local frontend/models/; "
                f"supplied zero-byte scratch placeholder(s) for {', '.join(extra_model_files)} during local "
                "toa tpl assemble (stripped before Seancer submission). "
                "For clean `toa evd new` under stub mode, prefer `models: []` in tpl.yaml."
            )

    run_dir = make_run_dir(root, project, "sim", args.run_id)
    ws_path = write_workspace_list(
        run_dir, pdk_dir, root=root, extra_model_files=extra_model_files or None, lib_dir=lib_dir
    )
    sim_dir = run_dir / "assemble"

    assemble_cmd = [
        toa_bin,
        "-C",
        str(root if (root / "library.source.jsonl").is_file() else lib_dir),
        "-w",
        str(ws_path),
        "--offline",
        "tpl",
        "assemble",
        tpl_target,
        "-o",
        str(sim_dir),
        "--json",
    ]
    use_lang_switch = _needs_lang_switch(args, root, lib_dir, sim_cfg)
    if args.test:
        assemble_cmd.extend(["-t", args.test])
    if args.official:
        assemble_cmd.append("-k")
    if use_lang_switch:
        assemble_cmd.append("--lang-switch")
    if args.dry_run:
        assemble_cmd.append("-n")

    steps: list[dict[str, Any]] = []
    asm = run_cmd(assemble_cmd, cwd=root, dry_run=False)
    steps.append({"step": "toa_tpl_assemble", "returncode": asm["returncode"], "cmd": assemble_cmd})
    if asm["returncode"] != 0:
        err_summary: dict[str, Any] = {
            "schema": "plain-analog-evidence-summary/1",
            "stage": "sim",
            "status": "failed",
            "verified": False,
            "ok": False,
            "run_dir": str(run_dir),
            "steps": steps,
            "error": asm["stdout"] or asm["stderr"],
        }
        if sim_warnings:
            err_summary["warnings"] = sim_warnings
        return err_summary

    summary: dict[str, Any] = {
        "schema": "plain-analog-evidence-summary/1",
        "stage": "sim",
        "status": "dry_run" if args.dry_run else "verified",
        "verified": False,
        "ok": True,
        "dry_run": args.dry_run,
        "backend": backend,
        "lang_switch": use_lang_switch,
        "pdk_dir": str(pdk_dir) if pdk_dir else None,
        "pdk_pack_kind": pdk_pack_kind,
        "run_dir": str(run_dir),
        "steps": steps,
        "metrics": None,
    }
    if pex_ref:
        summary["pex_ref"] = pex_ref
    if sim_warnings:
        summary["warnings"] = sim_warnings

    if args.dry_run:
        if backend == "seancer":
            job_kind = str(sim_cfg.get("job_type") or "sim.spectre@1")
            preview_inputs, preview_sets = _build_seancer_sim_spec(
                job_kind=job_kind,
                sim_cfg=sim_cfg,
                project=project,
                run_spec=None,
                sim_info=None,
                entry_default=None,
                netlist_input="<assembled>",
                pex_ref=pex_ref,
                pex_top=getattr(args, "pex_top", None),
                pex_include=getattr(args, "pex_include", None),
            )
            summary["job_kind"] = job_kind
            summary["inputs"] = [{"name": k, "value": v} for k, v in preview_inputs]
            summary["sets"] = [{"name": k, "value": v} for k, v in preview_sets]
        return summary

    run_json_path = sim_dir / "toa-run.json"
    run_spec = json.loads(run_json_path.read_text(encoding="utf-8"))
    top_netlist = run_spec.get("top")
    sim_info = run_spec.get("simulator") or {}
    results_rel = sim_info.get("results", "results")
    results_dir = sim_dir / results_rel
    results_dir.mkdir(parents=True, exist_ok=True)
    if "conditions_json" in run_spec:
        (results_dir / "conditions.json").write_text(
            json.dumps(run_spec["conditions_json"], indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    if backend == "ngspice":
        ng_bin = find_tool(str(sim_cfg.get("command") or "ngspice"), None, prefix)
        if not ng_bin:
            raise RuntimeError("ngspice binary not found on PATH or --prefix / PLAIN_ANALOG_HOME.")
        flags = list(sim_cfg.get("flags") or ["-b"])
        raw_out = results_dir / "sim.raw"
        sim_cmd = [ng_bin, *flags, "-r", str(raw_out), str(top_netlist)]
        ng_env: dict[str, str] | None = None
        scripts_dir = _prepare_ngspice_scripts_dir(
            ng_bin,
            prefix,
            pdk_dir,
            sim_dir,
            existing_spice_scripts=os.environ.get("SPICE_SCRIPTS"),
        )
        if scripts_dir is not None:
            ng_env = {"SPICE_SCRIPTS": str(scripts_dir)}
        res = run_cmd(sim_cmd, cwd=sim_dir, dry_run=False, env=ng_env)
        (results_dir / "ngspice.stdout.log").write_text(res["stdout"], encoding="utf-8")
        (results_dir / "ngspice.stderr.log").write_text(res["stderr"], encoding="utf-8")
        steps.append({"step": "ngspice", "returncode": res["returncode"], "cmd": sim_cmd})
        if res["returncode"] != 0:
            summary["status"] = "failed"
            summary["verified"] = False
            summary["ok"] = False
            summary["error"] = f"ngspice exited with code {res['returncode']}: {res['stderr'].strip()}"
        else:
            summary["status"] = "verified"
            summary["verified"] = True
    elif backend == "seancer" and args.submit:
        seancer_bin = find_tool(str(sim_cfg.get("command") or "seancer"), None, prefix)
        if not seancer_bin:
            raise RuntimeError("seancer binary not found on PATH or --prefix / PLAIN_ANALOG_HOME.")
        job_kind = str(sim_cfg.get("job_type") or "sim.spectre@1")
        bundle_dir = run_dir / "seancer_bundle"
        bundle_info = _stage_seancer_sim_bundle(sim_dir, run_spec, bundle_dir)
        steps.append(
            {
                "step": "stage_seancer_bundle",
                "returncode": 0,
                "bundle_dir": str(bundle_dir),
                "staged_files": len(bundle_info["staged_files"]),
                "commented_model_includes": len(bundle_info["commented_model_includes"]),
            }
        )
        sim_inputs, sets = _build_seancer_sim_spec(
            job_kind=job_kind,
            sim_cfg=sim_cfg,
            project=project,
            run_spec=run_spec,
            sim_info=sim_info,
            entry_default=str(bundle_info["entry"]) if bundle_info.get("entry") else None,
            netlist_input=str(bundle_dir),
            pex_ref=pex_ref,
            pex_top=getattr(args, "pex_top", None),
            pex_include=getattr(args, "pex_include", None),
        )
        s_status, s_info, s_steps = _submit_seancer_job(
            seancer_bin=seancer_bin,
            job_kind=job_kind,
            inputs=sim_inputs,
            sets=sets,
            run_id=run_dir.name,
            cfg=sim_cfg,
            wait=args.wait,
            fetch_mode=args.fetch,
            fetch_dir=results_dir,
            cwd=run_dir,
            dry_run=False,
            step_prefix="sim",
            min_budget_cpu_min=args.min_budget_cpu_min,
            skip_usage_check=bool(args.skip_usage_check),
            strict_sim_exit=strict_sim_exit,
        )
        s_info["bundle"] = bundle_info
        steps.extend(s_steps)
        _apply_sim_remote_summary_fields(summary, s_status, s_info)
    elif backend in ("seancer", "custom"):
        handoff_path = run_dir / f"{backend}-sim-handoff.json"
        handoff: dict[str, Any] = {
            "backend": backend,
            "config": sim_cfg,
            "toa_run_json": str(run_json_path),
            "sim_dir": str(sim_dir),
            "top": top_netlist,
            "results_dir": str(results_dir),
        }
        if backend == "seancer":
            job_kind = str(sim_cfg.get("job_type") or "sim.spectre@1")
            sim_inputs, sim_sets = _build_seancer_sim_spec(
                job_kind=job_kind,
                sim_cfg=sim_cfg,
                project=project,
                run_spec=run_spec,
                sim_info=sim_info,
                entry_default=str(top_netlist) if top_netlist else None,
                netlist_input=str(sim_dir),
                pex_ref=pex_ref,
                pex_top=getattr(args, "pex_top", None),
                pex_include=getattr(args, "pex_include", None),
            )
            handoff["job_kind"] = job_kind
            handoff["inputs"] = [{"name": k, "value": v} for k, v in sim_inputs]
            handoff["sets"] = [{"name": k, "value": v} for k, v in sim_sets]
            summary["job_kind"] = job_kind
            summary["inputs"] = handoff["inputs"]
            summary["sets"] = handoff["sets"]
        if pex_ref:
            handoff["pex_ref"] = pex_ref
        if getattr(args, "pex_top", None):
            handoff["pex_top"] = str(args.pex_top).strip()
        if getattr(args, "pex_include", None):
            handoff["pex_include"] = str(args.pex_include).strip()
        handoff_path.write_text(json.dumps(handoff, indent=2) + "\n", encoding="utf-8")
        steps.append({"step": f"{backend}_handoff", "returncode": 0, "handoff": str(handoff_path)})
        summary["handoff"] = str(handoff_path)
        summary["status"] = "handoff"
        summary["verified"] = False
        summary["ok"] = False
    else:
        raise RuntimeError(f"Unsupported simulator backend: {backend}")

    analysis = run_spec.get("analysis") or {}
    analysis_entry = analysis.get("entry")
    if summary["status"] == "verified" and analysis_entry:
        if not args.allow_analyze:
            summary["analysis_skipped"] = (
                "Pass --allow-analyze after human review of analysis.entry (TOA Rule 3)."
            )
        else:
            out_dir = run_dir / "analysis"
            out_dir.mkdir(parents=True, exist_ok=True)
            an_cmd = [sys.executable, "-B", str(analysis_entry), str(results_dir), str(out_dir)]
            an_res = run_cmd(an_cmd, cwd=sim_dir, dry_run=False, env={"PYTHONDONTWRITEBYTECODE": "1"})
            steps.append({"step": "analyze", "returncode": an_res["returncode"], "cmd": an_cmd})
            if an_res["returncode"] != 0:
                summary["status"] = "failed"
                summary["verified"] = False
                summary["ok"] = False
                summary["error"] = an_res["stderr"] or an_res["stdout"]
            else:
                metrics_file = out_dir / "metrics.json"
                if metrics_file.is_file():
                    summary["metrics"] = json.loads(metrics_file.read_text(encoding="utf-8"))
                if getattr(args, "cleanup_raw", False):
                    removed_archives: list[str] = []
                    for arch in sorted(results_dir.glob("*.tar.gz")):
                        if arch.is_file():
                            arch.unlink()
                            removed_archives.append(arch.name)
                    if removed_archives:
                        summary["cleaned_raw_archives"] = removed_archives

    (run_dir / "evidence-summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return summary


def cmd_layout(args: argparse.Namespace, root: Path, project: dict[str, Any], prefix: str | None) -> dict[str, Any]:
    layout_cfg = (project.get("execution") or {}).get("layout") or {}
    layout_backend = str(getattr(args, "backend", None) or layout_cfg.get("backend") or "local").strip().lower()
    if layout_backend not in ("local", "seancer"):
        raise ValueError(f"Unsupported layout backend: {layout_backend!r} (expected 'local' or 'seancer').")

    toa_bin = find_tool("toa", args.toa, prefix)
    laylark_bin = find_tool("laylark", args.laylark, prefix)
    if not toa_bin:
        raise RuntimeError("toa binary not found; pass --toa / --prefix or install plain-analog/tools.")
    if layout_backend == "local" and not laylark_bin and not args.dry_run:
        raise RuntimeError("laylark binary not found; pass --laylark / --prefix or install plain-analog/tools.")

    lib_dir = (root / (args.lib or (project.get("paths") or {}).get("toa_lib") or "toa-lib")).resolve()
    pdk_dir = resolve_pdk_dir(root, project, args.pdk_path, prefix)
    pdk_pack_kind = resolve_pdk_pack_kind(pdk_dir)
    is_stub_pdk = pdk_pack_kind == "stub"
    run_dir = make_run_dir(root, project, "layout", args.run_id)
    ws_path = write_workspace_list(run_dir, pdk_dir, root=root, lib_dir=lib_dir)
    asm_dir = run_dir / "assemble"
    # Keep Laylark --out-dir strictly disjoint from assemble/ and eval-config.json
    build_dir = run_dir / "out"
    lay_dir = _resolve_toa_object_dir(root, lib_dir, args.lay)
    lay_target = str(lay_dir) if lay_dir is not None else args.lay

    asm_cmd = [
        toa_bin,
        "-C",
        str(root if (root / "library.source.jsonl").is_file() else lib_dir),
        "-w",
        str(ws_path),
        "--offline",
        "lay",
        "assemble",
        lay_target,
        "--entry",
        args.entry,
        "-o",
        str(asm_dir),
        "--json",
    ]
    if args.ckt:
        ckt_dir = _resolve_toa_object_dir(root, lib_dir, args.ckt)
        asm_cmd.extend(["--netlist", f"sch={ckt_dir if ckt_dir is not None else args.ckt}"])

    mounts = list(args.mount or [])
    lay_yaml = (lay_dir / "lay.yaml") if lay_dir else (lib_dir / args.lay / "lay.yaml")
    lay_yaml_text = lay_yaml.read_text(encoding="utf-8") if lay_yaml.is_file() else ""
    if (
        pdk_dir
        and not any(m.startswith("pdk=") for m in mounts)
        and _lay_uses_external_slot(lay_yaml_text, "pdk")
    ):
        pdk_lyk = resolve_laylark_pdk_root(pdk_dir)
        if pdk_lyk is not None:
            mounts.append(f"pdk={pdk_lyk}")
    if (
        pdk_dir
        and not any(m.startswith("native=") for m in mounts)
        and _lay_uses_external_slot(lay_yaml_text, "native")
    ):
        native_lyk = resolve_laylark_native_root(pdk_dir)
        if native_lyk is not None:
            mounts.append(f"native={native_lyk}")
    for m in mounts:
        asm_cmd.extend(["--mount", m])
    if args.dry_run:
        asm_cmd.append("-n")

    steps: list[dict[str, Any]] = []
    asm = run_cmd(asm_cmd, cwd=root, dry_run=False)
    steps.append({"step": "toa_lay_assemble", "returncode": asm["returncode"], "cmd": asm_cmd})
    if asm["returncode"] != 0:
        return {
            "schema": "plain-analog-layout-summary/1",
            "stage": "layout",
            "backend": layout_backend,
            "status": "failed",
            "verified": False,
            "ok": False,
            "run_dir": str(run_dir),
            "steps": steps,
            "error": asm["stdout"] or asm["stderr"],
        }

    eval_cfg = asm_dir / "eval-config.json"
    configured_pdk_maturity = resolve_pdk_maturity(project, pdk_dir)
    # Stub PDK packs are always placeholder locally even when project.yaml declares maturity=release
    # (production=true is reserved for the remote real-PDK build on Seancer).
    local_pdk_maturity = "placeholder" if is_stub_pdk else configured_pdk_maturity
    if not args.dry_run:
        eval_cfg = _apply_pdk_maturity_to_eval_config(eval_cfg, local_pdk_maturity)
    local_use_production = False if is_stub_pdk else (bool(args.production) or (local_pdk_maturity == "release"))
    remote_use_production = bool(args.production) or (configured_pdk_maturity == "release")

    raw_max_work = (
        args.max_check_work
        if getattr(args, "max_check_work", None) is not None
        else layout_cfg.get("max_check_work")
    )
    max_check_work: int | None = None
    if raw_max_work is not None and str(raw_max_work).strip() != "":
        max_check_work = int(raw_max_work)
        if max_check_work <= 0:
            raise ValueError(f"max_check_work must be a positive integer, got {max_check_work}.")

    raw_max_occ = (
        args.max_occurrences
        if getattr(args, "max_occurrences", None) is not None
        else layout_cfg.get("max_occurrences")
    )
    max_occurrences: int | None = None
    if raw_max_occ is not None and str(raw_max_occ).strip() != "":
        max_occurrences = int(raw_max_occ)
        if max_occurrences <= 0:
            raise ValueError(f"max_occurrences must be a positive integer, got {max_occurrences}.")

    if layout_backend == "seancer":
        local_check_ok = True
        layout_error: str | None = None
        if laylark_bin and not args.dry_run:
            pre_cmd = [laylark_bin, "check", "--config", str(eval_cfg), "--deep", "--json"]
            if local_use_production:
                pre_cmd.append("--production")
            pre_res = run_cmd(pre_cmd, cwd=run_dir, dry_run=False)
            pre_step: dict[str, Any] = {
                "step": "laylark_check_local",
                "returncode": pre_res["returncode"],
                "cmd": pre_cmd,
            }
            if pre_res["returncode"] != 0:
                if pre_res["stdout"].strip():
                    log_out = run_dir / "laylark_check_local.stdout.log"
                    log_out.write_text(pre_res["stdout"], encoding="utf-8")
                    pre_step["stdout_log"] = str(log_out)
                    pre_step["stdout_snippet"] = _snippet(pre_res["stdout"])
                if pre_res["stderr"].strip():
                    log_err = run_dir / "laylark_check_local.stderr.log"
                    log_err.write_text(pre_res["stderr"], encoding="utf-8")
                    pre_step["stderr_log"] = str(log_err)
                    pre_step["stderr_snippet"] = _snippet(pre_res["stderr"])
                diag_text = _snippet(pre_res["stderr"] or pre_res["stdout"])
                layout_error = (
                    f"laylark_check_local exited with code {pre_res['returncode']}: {diag_text}"
                    if diag_text
                    else f"laylark_check_local exited with code {pre_res['returncode']}"
                )
                local_check_ok = False
            steps.append(pre_step)
        elif not args.dry_run:
            steps.append(
                {
                    "step": "laylark_check_local_skipped",
                    "returncode": 0,
                    "note": "laylark binary not found locally; proceeding to remote layout.laylark-build@1.",
                }
            )

        if not local_check_ok:
            fail_summary: dict[str, Any] = {
                "schema": "plain-analog-layout-summary/1",
                "stage": "layout",
                "backend": "seancer",
                "status": "failed",
                "verified": False,
                "ok": False,
                "dry_run": args.dry_run,
                "layout": lay_dir.name if lay_dir is not None else args.lay,
                "pdk_pack_kind": pdk_pack_kind,
                "pdk_maturity": configured_pdk_maturity,
                "local_pdk_maturity": local_pdk_maturity,
                "local_production": local_use_production,
                "production": remote_use_production,
                "run_dir": str(run_dir),
                "steps": steps,
                "error": layout_error,
            }
            for fname in ("layout-summary.json", "summary.json"):
                (run_dir / fname).write_text(
                    json.dumps(fail_summary, indent=2) + "\n", encoding="utf-8", newline="\n"
                )
            return fail_summary

        bundle_dir = run_dir / "seancer_layout_bundle"
        if args.dry_run:
            entry_str = str(args.entry or "main.lyk:main").strip()
            e_file, e_name = entry_str.split(":", 1) if ":" in entry_str else (entry_str, "main")
            bundle_info: dict[str, Any] = {
                "bundle_dir": str(bundle_dir),
                "entry_file": e_file.replace("\\", "/").lstrip("./"),
                "entry_name": e_name.strip() or "main",
                "staged_files": [],
                "schematic_path": None,
                "netlist_name": None,
            }
        else:
            bundle_info = _stage_seancer_layout_bundle(
                lay_dir, asm_dir, args.entry, bundle_dir, run_dir=run_dir
            )
            steps.append(
                {
                    "step": "stage_seancer_layout_bundle",
                    "returncode": 0,
                    "bundle_dir": str(bundle_dir),
                    "staged_files": len(bundle_info["staged_files"]),
                }
            )

        job_kind = str(layout_cfg.get("job_type") or "layout.laylark-build@1")
        remote_pdk = str(layout_cfg.get("pdk") or (project.get("pdk") or {}).get("id") or "").strip()
        extra_lay_params = layout_cfg.get("params") if isinstance(layout_cfg.get("params"), dict) else {}
        lay_inputs: list[tuple[str, str]] = [("source", str(bundle_dir))]
        if bundle_info.get("schematic_path"):
            lay_inputs.append(("schematic", str(bundle_info["schematic_path"])))
        lay_sets: list[tuple[str, str]] = []
        if remote_pdk and "pdk" not in extra_lay_params:
            lay_sets.append(("pdk", remote_pdk))
        if bundle_info.get("entry_file") and "entry" not in extra_lay_params:
            lay_sets.append(("entry", str(bundle_info["entry_file"])))
        if bundle_info.get("entry_name") and "entry_name" not in extra_lay_params:
            lay_sets.append(("entry_name", str(bundle_info["entry_name"])))
        if getattr(args, "top_cell", None) and "top_cell" not in extra_lay_params:
            lay_sets.append(("top_cell", str(args.top_cell).strip()))
        if "check_level" not in extra_lay_params:
            lay_sets.append(("check_level", "full"))
        if max_check_work is not None and "max_check_work" not in extra_lay_params:
            lay_sets.append(("max_check_work", str(max_check_work)))
        if max_occurrences is not None and "max_occurrences" not in extra_lay_params:
            lay_sets.append(("max_occurrences", str(max_occurrences)))
        if "production" not in extra_lay_params:
            lay_sets.append(("production", "true" if remote_use_production else "false"))
        if "render" not in extra_lay_params:
            lay_sets.append(("render", "true" if args.render else "false"))
        if args.render:
            if "render_theme" not in extra_lay_params:
                lay_sets.append(("render_theme", str(getattr(args, "render_theme", None) or "light")))
            if "render_annotate" not in extra_lay_params:
                lay_sets.append(("render_annotate", "true"))
        if bundle_info.get("netlist_name") and "netlist_name" not in extra_lay_params:
            lay_sets.append(("netlist_name", str(bundle_info["netlist_name"])))
        for k, v in extra_lay_params.items():
            lay_sets.append((str(k), str(v)))

        lay_submit_cfg = dict(layout_cfg)
        lay_submit_cfg.setdefault("mode", "batch")

        summary_seancer: dict[str, Any] = {
            "schema": "plain-analog-layout-summary/1",
            "stage": "layout",
            "backend": "seancer",
            "dry_run": args.dry_run,
            "layout": lay_dir.name if lay_dir is not None else args.lay,
            "pdk_pack_kind": pdk_pack_kind,
            "pdk_maturity": configured_pdk_maturity,
            "local_pdk_maturity": local_pdk_maturity,
            "local_production": local_use_production,
            "production": remote_use_production,
            "run_dir": str(run_dir),
            "bundle_dir": str(bundle_dir),
            "layout_ref": None,
            "layout_server_only": None,
            "gds_sha256": None,
            "build_summary": None,
            "preview_png": None,
            "steps": steps,
        }

        if getattr(args, "submit", False) and not args.dry_run:
            seancer_bin = find_tool(str(layout_cfg.get("command") or "seancer"), None, prefix)
            if not seancer_bin:
                raise RuntimeError("seancer binary not found on PATH or --prefix / PLAIN_ANALOG_HOME.")
            s_status, s_info, s_steps = _submit_seancer_job(
                seancer_bin=seancer_bin,
                job_kind=job_kind,
                inputs=lay_inputs,
                sets=lay_sets,
                run_id=run_dir.name,
                cfg=lay_submit_cfg,
                wait=getattr(args, "wait", None),
                fetch_mode=getattr(args, "fetch", "auto"),
                fetch_dir=run_dir / "layout-out",
                cwd=run_dir,
                dry_run=False,
                step_prefix="layout",
                min_budget_cpu_min=getattr(args, "min_budget_cpu_min", None),
                skip_usage_check=bool(getattr(args, "skip_usage_check", False)),
            )
            s_info["bundle"] = bundle_info
            steps.extend(s_steps)
            summary_seancer["remote"] = s_info
            summary_seancer["status"] = s_status
            summary_seancer["verified"] = s_status == "verified"
            summary_seancer["ok"] = s_status == "verified"
            summary_seancer["layout_ref"] = s_info.get("layout_ref")
            summary_seancer["layout_server_only"] = s_info.get("layout_server_only")
            summary_seancer["gds_sha256"] = s_info.get("gds_sha256")
            summary_seancer["build_summary"] = s_info.get("build_summary")
            if s_info.get("build_summary_path"):
                summary_seancer["build_summary_path"] = s_info["build_summary_path"]
            summary_seancer["preview_png"] = s_info.get("preview_png")
            if s_status == "failed" and s_info.get("error"):
                summary_seancer["error"] = str(s_info["error"])
        else:
            handoff_path = run_dir / "seancer-layout-handoff.json"
            handoff_doc = {
                "backend": "seancer",
                "job_kind": job_kind,
                "config": lay_submit_cfg,
                "inputs": [{"name": k, "value": v} for k, v in lay_inputs],
                "sets": [{"name": k, "value": v} for k, v in lay_sets],
                "bundle": bundle_info,
            }
            if not args.dry_run:
                handoff_path.write_text(
                    json.dumps(handoff_doc, indent=2) + "\n", encoding="utf-8", newline="\n"
                )
            steps.append(
                {"step": "layout_seancer_handoff", "returncode": 0, "handoff": str(handoff_path)}
            )
            summary_seancer["status"] = "dry_run" if args.dry_run else "handoff"
            summary_seancer["verified"] = False
            summary_seancer["ok"] = bool(args.dry_run)
            summary_seancer["handoff"] = str(handoff_path)

        for fname in ("layout-summary.json", "summary.json"):
            (run_dir / fname).write_text(
                json.dumps(summary_seancer, indent=2) + "\n", encoding="utf-8", newline="\n"
            )
        return summary_seancer

    pdk_maturity = local_pdk_maturity
    use_production = local_use_production

    ll = laylark_bin or "laylark"
    check_cmd = [ll, "check", "--config", str(eval_cfg), "--deep", "--json"]
    build_cmd = [
        ll,
        "build",
        "--config",
        str(eval_cfg),
        "--out-dir",
        str(build_dir),
        "--check",
        "--check-level",
        "full",
        "--fail-on",
        "violation,unchecked",
        "--json",
    ]
    if use_production:
        check_cmd.append("--production")
        build_cmd.append("--production")
    replay_report_path = run_dir / "replay-report.json"
    assert_cmd = [
        ll,
        "assert",
        str(build_dir / "layout.gds"),
        str(build_dir / "check-evidence.json"),
        "--check-level",
        "full",
        "--fail-on",
        "violation,unchecked",
        "--out",
        str(replay_report_path),
        "--json",
    ]
    if max_check_work is not None:
        build_cmd.extend(["--max-check-work", str(max_check_work)])
        assert_cmd.extend(["--max-check-work", str(max_check_work)])

    ok = True
    assert_summary: Any = None
    layout_error: str | None = None
    for step_name, cmd in (
        ("laylark_check_deep", check_cmd),
        ("laylark_build_full", build_cmd),
        ("laylark_assert_replay", assert_cmd),
    ):
        res = run_cmd(cmd, cwd=run_dir, dry_run=args.dry_run)
        step_rec: dict[str, Any] = {"step": step_name, "returncode": res["returncode"], "cmd": cmd}
        if step_name == "laylark_assert_replay" and res["returncode"] == 0 and not args.dry_run:
            for line in reversed(res["stdout"].splitlines()):
                rec = _parse_json_maybe(line)
                if isinstance(rec, dict) and "report" in rec:
                    assert_summary = rec["report"]
                    break
        if res["returncode"] != 0:
            if res["stdout"].strip():
                log_out = run_dir / f"{step_name}.stdout.log"
                log_out.write_text(res["stdout"], encoding="utf-8")
                step_rec["stdout_log"] = str(log_out)
                step_rec["stdout_snippet"] = _snippet(res["stdout"])
            if res["stderr"].strip():
                log_err = run_dir / f"{step_name}.stderr.log"
                log_err.write_text(res["stderr"], encoding="utf-8")
                step_rec["stderr_log"] = str(log_err)
                step_rec["stderr_snippet"] = _snippet(res["stderr"])
            diag_text = _snippet(res["stderr"] or res["stdout"])
            layout_error = (
                f"{step_name} exited with code {res['returncode']}: {diag_text}"
                if diag_text
                else f"{step_name} exited with code {res['returncode']}"
            )
            steps.append(step_rec)
            ok = False
            break
        steps.append(step_rec)

    if ok and args.render:
        render_cmd = [
            ll,
            "--json",
            "render",
            "--config",
            str(eval_cfg),
            "--annotate",
            "--theme",
            str(getattr(args, "render_theme", None) or "light"),
            "--preset",
            "translucent",
            "-o",
            str(run_dir / "preview.png"),
        ]
        if args.styles:
            render_cmd.extend(["--styles", str(Path(args.styles).resolve())])
        r_res = run_cmd(render_cmd, cwd=run_dir, dry_run=args.dry_run)
        r_step: dict[str, Any] = {"step": "laylark_render", "returncode": r_res["returncode"], "cmd": render_cmd}
        if r_res["returncode"] != 0:
            if r_res["stdout"].strip():
                log_out = run_dir / "laylark_render.stdout.log"
                log_out.write_text(r_res["stdout"], encoding="utf-8")
                r_step["stdout_log"] = str(log_out)
                r_step["stdout_snippet"] = _snippet(r_res["stdout"])
            if r_res["stderr"].strip():
                log_err = run_dir / "laylark_render.stderr.log"
                log_err.write_text(r_res["stderr"], encoding="utf-8")
                r_step["stderr_log"] = str(log_err)
                r_step["stderr_snippet"] = _snippet(r_res["stderr"])
            diag_text = _snippet(r_res["stderr"] or r_res["stdout"])
            layout_error = (
                f"laylark_render exited with code {r_res['returncode']}: {diag_text}"
                if diag_text
                else f"laylark_render exited with code {r_res['returncode']}"
            )
            ok = False
        steps.append(r_step)

    gds_out_path = build_dir / "layout.gds"
    summary = {
        "schema": "plain-analog-layout-summary/1",
        "stage": "layout",
        "backend": "local",
        "status": "dry_run" if args.dry_run else ("verified" if ok else "failed"),
        "verified": (not args.dry_run) and ok,
        "ok": ok,
        "dry_run": args.dry_run,
        "layout": lay_dir.name if lay_dir is not None else args.lay,
        "pdk_pack_kind": pdk_pack_kind,
        "pdk_maturity": pdk_maturity,
        "local_pdk_maturity": local_pdk_maturity,
        "production": use_production,
        "run_dir": str(run_dir),
        "build_dir": str(build_dir),
        "gds": str(gds_out_path),
        "gds_sha256": _file_sha256(gds_out_path) if (not args.dry_run and gds_out_path.is_file()) else None,
        "gds_md5": _file_md5(gds_out_path) if (not args.dry_run and gds_out_path.is_file()) else None,
        "replay_report": str(replay_report_path) if (not args.dry_run and replay_report_path.is_file()) else None,
        "assert_report": assert_summary,
        "steps": steps,
    }
    if layout_error:
        summary["error"] = layout_error
    for fname in ("layout-summary.json", "summary.json"):
        (run_dir / fname).write_text(
            json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
    return summary


def _find_klayout_runner(pdk_dir: Path | None) -> Path | None:
    if not pdk_dir or not pdk_dir.is_dir():
        return None
    pdk_json = pdk_dir / "pdk.json"
    if pdk_json.is_file():
        try:
            meta = json.loads(pdk_json.read_text(encoding="utf-8"))
            rel = (meta.get("verification") or {}).get("klayout_runner")
            if rel and (pdk_dir / rel).is_file():
                return (pdk_dir / rel).resolve()
        except (json.JSONDecodeError, OSError):
            pass
    default_runner = pdk_dir / "verification" / "run_klayout.py"
    return default_runner.resolve() if default_runner.is_file() else None


def _run_pa_verify_drc(
    *,
    pa_ver_bin: str | None,
    pdk_dir: Path | None,
    gds_path: Path,
    top: str | None,
    flags: list[Any],
    run_dir: Path,
    dry_run: bool,
) -> tuple[str, Any, dict[str, Any]]:
    if not dry_run:
        if not pa_ver_bin:
            raise RuntimeError(
                "pa-verify binary not found on PATH or --prefix / PLAIN_ANALOG_HOME; install plain-analog/tools."
            )
        if not pdk_dir or not pdk_dir.is_dir():
            raise RuntimeError(
                "PDK directory not found for pa-verify; configure pdk.path or pass --pdk-path / --prefix."
            )
    cmd = [
        pa_ver_bin or "pa-verify",
        "drc",
        "--pdk",
        str(pdk_dir or "<pdk_dir>"),
        "--gds",
        str(gds_path),
        "--json",
    ]
    if top:
        cmd.extend(["--top", top])
    for fl in flags:
        cmd.append(str(fl))
    res = run_cmd(cmd, cwd=run_dir, dry_run=dry_run)
    parsed = _parse_json_maybe(res["stdout"])
    step: dict[str, Any] = {"step": "drc_pa_verify", "returncode": res["returncode"], "cmd": cmd}
    if dry_run:
        return "dry_run", {"status": "dry_run", "ok": True, "backend": "pa-verify", "cmd": cmd}, step
    if res["returncode"] == 0 and isinstance(parsed, dict) and parsed.get("ok") is True:
        return "verified", parsed, step
    if res["stdout"].strip():
        step["stdout_snippet"] = _snippet(res["stdout"])
    if res["stderr"].strip():
        step["stderr_snippet"] = _snippet(res["stderr"])
    err_result = (
        parsed
        if isinstance(parsed, dict)
        else {
            "status": "failed",
            "ok": False,
            "backend": "pa-verify",
            "returncode": res["returncode"],
            "error": _snippet(res["stderr"] or res["stdout"]),
        }
    )
    return "failed", err_result, step


def _run_pa_verify_lvs(
    *,
    pa_ver_bin: str | None,
    pdk_dir: Path | None,
    gds_path: Path,
    netlist_path: Path | None,
    lvs_ext: str,
    top: str | None,
    subckt_name: str | None,
    flags: list[Any],
    run_dir: Path,
    dry_run: bool,
) -> tuple[str, Any, dict[str, Any]]:
    if not dry_run:
        if not pa_ver_bin:
            raise RuntimeError(
                "pa-verify binary not found on PATH or --prefix / PLAIN_ANALOG_HOME; install plain-analog/tools."
            )
        if not pdk_dir or not pdk_dir.is_dir():
            raise RuntimeError(
                "PDK directory not found for pa-verify; configure pdk.path or pass --pdk-path / --prefix."
            )
        if not netlist_path:
            raise RuntimeError("LVS requires --ckt or --schematic.")
    cmd = [
        pa_ver_bin or "pa-verify",
        "lvs",
        "--pdk",
        str(pdk_dir or "<pdk_dir>"),
        "--gds",
        str(gds_path),
        "--schematic",
        str(netlist_path or f"<assembled.{lvs_ext}>"),
        "--json",
    ]
    if top:
        cmd.extend(["--top", top])
    if subckt_name:
        cmd.extend(["--subckt", subckt_name])
    for fl in flags:
        cmd.append(str(fl))
    res = run_cmd(cmd, cwd=run_dir, dry_run=dry_run)
    parsed = _parse_json_maybe(res["stdout"])
    step: dict[str, Any] = {"step": "lvs_pa_verify", "returncode": res["returncode"], "cmd": cmd}
    if dry_run:
        return "dry_run", {"status": "dry_run", "ok": True, "backend": "pa-verify", "cmd": cmd}, step
    if res["returncode"] == 0 and isinstance(parsed, dict) and parsed.get("ok") is True:
        return "verified", parsed, step
    if res["stdout"].strip():
        step["stdout_snippet"] = _snippet(res["stdout"])
    if res["stderr"].strip():
        step["stderr_snippet"] = _snippet(res["stderr"])
    err_result = (
        parsed
        if isinstance(parsed, dict)
        else {
            "status": "failed",
            "ok": False,
            "backend": "pa-verify",
            "returncode": res["returncode"],
            "error": _snippet(res["stderr"] or res["stdout"]),
        }
    )
    return "failed", err_result, step


def _run_pa_verify_pex(
    *,
    pa_ver_bin: str | None,
    pdk_dir: Path | None,
    gds_path: Path,
    out_path: Path,
    schematic_path: Path | None,
    top: str | None,
    mode: str,
    no_coupling: bool,
    stack_path: Path | None,
    flags: list[Any],
    run_dir: Path,
    dry_run: bool,
) -> tuple[str, Any, dict[str, Any]]:
    if not dry_run:
        if not pa_ver_bin:
            raise RuntimeError(
                "pa-verify binary not found on PATH or --prefix / PLAIN_ANALOG_HOME; install plain-analog/tools."
            )
        if not pdk_dir or not pdk_dir.is_dir():
            raise RuntimeError(
                "PDK directory not found for pa-verify; configure pdk.path or pass --pdk-path / --prefix."
            )
        out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        pa_ver_bin or "pa-verify",
        "pex",
        "--pdk",
        str(pdk_dir or "<pdk_dir>"),
        "--gds",
        str(gds_path),
    ]
    if schematic_path:
        cmd.extend(["--schematic", str(schematic_path)])
    if top:
        cmd.extend(["--top", top])
    cmd.extend(["--out", str(out_path), "--mode", mode])
    if no_coupling:
        cmd.append("--no-coupling")
    if stack_path:
        cmd.extend(["--stack", str(stack_path)])
    cmd.append("--json")
    for fl in flags:
        cmd.append(str(fl))
    res = run_cmd(cmd, cwd=run_dir, dry_run=dry_run)
    parsed = _parse_json_maybe(res["stdout"])
    step: dict[str, Any] = {"step": "pex_pa_verify", "returncode": res["returncode"], "cmd": cmd}
    if dry_run:
        return (
            "dry_run",
            {
                "status": "dry_run",
                "ok": True,
                "backend": "pa-verify",
                "mode": mode,
                "out_file": str(out_path),
                "cmd": cmd,
            },
            step,
        )
    if res["returncode"] == 0 and isinstance(parsed, dict) and parsed.get("ok") is True:
        return "verified", parsed, step
    if res["stdout"].strip():
        step["stdout_snippet"] = _snippet(res["stdout"])
    if res["stderr"].strip():
        step["stderr_snippet"] = _snippet(res["stderr"])
    err_result = (
        parsed
        if isinstance(parsed, dict)
        else {
            "status": "failed",
            "ok": False,
            "backend": "pa-verify",
            "returncode": res["returncode"],
            "error": _snippet(res["stderr"] or res["stdout"]),
        }
    )
    return "failed", err_result, step


def _strname(val: Any) -> str:
    if isinstance(val, dict) and isinstance(val.get("utf8"), str):
        return val["utf8"]
    if isinstance(val, str):
        return val
    return ""


def _load_laylark_check_report(path: Path) -> dict[str, Any]:
    raw_text = path.read_text(encoding="utf-8")
    parsed = _parse_json_maybe(raw_text)
    if isinstance(parsed, dict):
        if parsed.get("schema") == "plain-analog-layout-summary/1":
            rep = parsed.get("assert_report")
            if isinstance(rep, dict):
                return rep
            raise ValueError(f"Layout summary {path} does not contain a valid offline assert_report.")
        if isinstance(parsed.get("report"), dict):
            return parsed["report"]
        return parsed
    # Support JSON Lines captured from `laylark assert --json`
    for line in reversed(raw_text.splitlines()):
        rec = _parse_json_maybe(line)
        if isinstance(rec, dict) and isinstance(rec.get("report"), dict):
            return rec["report"]
    raise ValueError(f"Unable to parse Laylark check report JSON from {path}")


def _validate_laylark_check_report(
    report: dict[str, Any],
    *,
    label: str,
    selected_root_id: str,
    selected_top: str,
    gds_md5: str,
    gds_sha256: str,
    ce_md5: str,
) -> dict[str, Any]:
    if report.get("completed") is not True:
        raise ValueError(f"Signoff {label} is incomplete (completed={report.get('completed')!r}).")
    check_level = report.get("check_level")
    if check_level is not None and str(check_level).strip().lower() != "full":
        raise ValueError(f"Signoff {label} must use check_level='full', got {check_level!r}.")
    tops = report.get("tops")
    if not isinstance(tops, list) or not tops:
        raise ValueError(f"Signoff {label} contains no checked tops.")

    matched_tops: list[dict[str, Any]] = []
    for top_rec in tops:
        if not isinstance(top_rec, dict):
            continue
        ct = top_rec.get("check_top") or {}
        if not isinstance(ct, dict):
            continue
        ct_root = str(ct.get("logical_root_id") or "").strip()
        ct_name = _strname(ct.get("final_strname"))
        if ct_root == selected_root_id and (not ct_name or ct_name == selected_top):
            matched_tops.append(top_rec)
    if len(matched_tops) != 1:
        raise ValueError(
            f"Signoff {label} must contain exactly 1 checked top for {selected_root_id} ('{selected_top}'), "
            f"found {len(matched_tops)}."
        )
    top_rec = matched_tops[0]
    if top_rec.get("completed") is not True:
        raise ValueError(f"Signoff {label} top '{selected_top}' is incomplete.")
    summary_obj = top_rec.get("summary")
    if not isinstance(summary_obj, dict):
        raise ValueError(f"Signoff {label} top '{selected_top}' missing summary.")
    counts = summary_obj.get("state_counts")
    if not isinstance(counts, dict):
        raise ValueError(f"Signoff {label} top '{selected_top}' missing summary.state_counts.")
    if "violation" not in counts or "unchecked" not in counts:
        raise ValueError(f"Signoff {label} top '{selected_top}' missing violation/unchecked counts.")
    violations = int(counts["violation"])
    unchecked = int(counts["unchecked"])
    skipped_subcells = int(summary_obj.get("skipped_subcell_assertions", 0))
    if violations != 0 or unchecked != 0 or skipped_subcells != 0:
        raise ValueError(
            f"Signoff {label} failed for '{selected_top}': "
            f"violations={violations}, unchecked={unchecked}, skipped_subcell_assertions={skipped_subcells}."
        )

    inputs_md5 = top_rec.get("inputs_md5")
    if isinstance(inputs_md5, dict):
        if inputs_md5.get("gds") is not None and str(inputs_md5["gds"]).lower() != gds_md5.lower():
            raise ValueError(
                f"Signoff {label} GDS MD5 mismatch: report={inputs_md5['gds']} vs actual={gds_md5}."
            )
        if inputs_md5.get("gds_sha256") is not None and str(inputs_md5["gds_sha256"]).lower() != gds_sha256.lower():
            raise ValueError(
                f"Signoff {label} GDS SHA-256 mismatch: report={inputs_md5['gds_sha256']} vs actual={gds_sha256}."
            )
        if inputs_md5.get("check_evidence") is not None and str(inputs_md5["check_evidence"]).lower() != ce_md5.lower():
            raise ValueError(
                f"Signoff {label} check-evidence MD5 mismatch: report={inputs_md5['check_evidence']} vs actual={ce_md5}."
            )
    return {
        "completed": True,
        "check_level": str(check_level or "full"),
        "logical_root_id": selected_root_id,
        "satisfied": int(counts.get("satisfied", 0)),
        "violation": violations,
        "unchecked": unchecked,
        "waived": int(counts.get("waived", 0)),
    }


def _verify_gds_digests(doc: dict[str, Any], label: str, gds_md5: str, gds_sha256: str) -> None:
    has_any = False
    if doc.get("gds_sha256") is not None:
        has_any = True
        if str(doc["gds_sha256"]).strip().lower() != gds_sha256.lower():
            raise ValueError(
                f"Signoff GDS SHA-256 mismatch in {label}: expected {doc['gds_sha256']}, actual {gds_sha256}."
            )
    if doc.get("gds_md5") is not None:
        has_any = True
        if str(doc["gds_md5"]).strip().lower() != gds_md5.lower():
            raise ValueError(
                f"Signoff GDS MD5 mismatch in {label}: expected {doc['gds_md5']}, actual {gds_md5}."
            )
    if not has_any:
        raise ValueError(f"Signoff {label} missing gds_md5/gds_sha256 digest.")


def _validate_assembled_ckt_run(
    ckt_out: Path, ckt_id: str, expected_subckt: str | None = None
) -> dict[str, Any]:
    """Validate assembled TOA circuit `toa-run.json` inputs, sealed objects, and written file SHA-256 digests."""
    run_json_path = ckt_out / "toa-run.json"
    if not run_json_path.is_file():
        raise ValueError(f"Signoff circuit assembly missing toa-run.json in {ckt_out}.")
    run_data = json.loads(run_json_path.read_text(encoding="utf-8"))
    if run_data.get("kind") != "circuit":
        raise ValueError(f"Signoff circuit assembly kind must be 'circuit', got {run_data.get('kind')!r}.")
    inputs_obj = run_data.get("inputs")
    if isinstance(inputs_obj, dict) and inputs_obj.get("ckt") is not None:
        if str(inputs_obj["ckt"]).strip() != ckt_id:
            raise ValueError(
                f"Signoff circuit assembly input mismatch: toa-run.json has {inputs_obj['ckt']!r}, expected {ckt_id!r}."
            )
    if expected_subckt and run_data.get("subckt") and str(run_data["subckt"]).strip() != expected_subckt:
        raise ValueError(
            f"Signoff circuit assembly subckt mismatch: toa-run.json has {run_data['subckt']!r}, expected {expected_subckt!r}."
        )
    for obj in run_data.get("objects") or []:
        obj_name = str(obj.get("object") if isinstance(obj, dict) else obj).strip()
        if not obj_name or not SEALED_ANY_RE.fullmatch(obj_name):
            raise ValueError(f"Signoff circuit assembly contains unsealed object reference: {obj_name!r}.")
    written = run_data.get("written")
    if not isinstance(written, list) or not written:
        raise ValueError("Signoff circuit assembly toa-run.json missing 'written' file digests.")
    for item in written:
        if not isinstance(item, dict) or not item.get("path") or not item.get("sha256"):
            raise ValueError(f"Signoff circuit assembly invalid written entry: {item!r}.")
        rel_p = Path(str(item["path"]))
        fpath = rel_p if rel_p.is_absolute() else (ckt_out / rel_p).resolve()
        if not fpath.is_file():
            raise ValueError(f"Signoff circuit assembly missing written file: {item['path']}.")
        actual_sha = _file_sha256(fpath)
        if actual_sha.lower() != str(item["sha256"]).strip().lower():
            raise ValueError(
                f"Signoff circuit assembly digest mismatch for {item['path']}: "
                f"expected {item['sha256']}, actual {actual_sha}."
            )
    return run_data


def _resolve_sealed_object(
    root: Path, lib_dir: Path, ref: str, pattern: re.Pattern[str], kind_label: str
) -> tuple[str, Path]:
    cand = Path(ref).expanduser()
    if cand.is_dir():
        obj_dir = cand.resolve()
    else:
        found = _resolve_toa_object_dir(root, lib_dir, ref)
        if found is None:
            raise ValueError(f"Signoff sealed {kind_label} object not found: {ref!r}.")
        obj_dir = found.resolve()
    obj_id = obj_dir.name
    if not pattern.fullmatch(obj_id):
        raise ValueError(
            f"Signoff requires a sealed {kind_label}_<40-hex> object, got {obj_id!r} (drafts are rejected)."
        )
    if not (obj_dir / "toa.yaml").is_file() or not (obj_dir / f"{kind_label}.yaml").is_file():
        raise ValueError(f"Signoff {kind_label} object {obj_id} missing toa.yaml or {kind_label}.yaml.")
    return obj_id, obj_dir


def _verify_signoff_provenance(
    *,
    root: Path,
    lib_dir: Path,
    args: argparse.Namespace,
    gds_path: Path,
) -> dict[str, Any]:
    """Enforce strict --signoff provenance binding GDS, selected top root, sealed lay, and sealed ckt/ifc."""
    if getattr(args, "schematic", None):
        raise ValueError(
            "--signoff rejects direct --schematic references; supply sealed --ckt <ckt_40hex> and --lay <lay_40hex>."
        )
    if not getattr(args, "lay", None):
        raise ValueError("--signoff requires sealed --lay / --layout <lay_40hex>.")
    if not getattr(args, "ckt", None):
        raise ValueError("--signoff requires sealed --ckt <ckt_40hex>.")
    if not getattr(args, "top", None) or not str(args.top).strip():
        raise ValueError("--signoff requires explicit --top <gds_top_cell>.")
    if not gds_path.is_file():
        raise FileNotFoundError(f"Signoff GDS file not found: {gds_path}")

    selected_top = str(args.top).strip()
    lay_id, lay_dir = _resolve_sealed_object(root, lib_dir, str(args.lay), SEALED_LAY_RE, "lay")
    ckt_id, ckt_dir = _resolve_sealed_object(root, lib_dir, str(args.ckt), SEALED_CKT_RE, "ckt")

    ckt_meta = parse_simple_yaml((ckt_dir / "ckt.yaml").read_text(encoding="utf-8"))
    ckt_ifc = str(ckt_meta.get("ifc") or "").strip()
    if not SEALED_IFC_RE.fullmatch(ckt_ifc):
        raise ValueError(f"Signoff circuit {ckt_id}/ckt.yaml must bind a sealed ifc_<40-hex>, got {ckt_ifc!r}.")
    ckt_subckt = str(ckt_meta.get("subckt") or "").strip()
    if not ckt_subckt:
        raise ValueError(f"Signoff circuit {ckt_id}/ckt.yaml missing 'subckt'.")
    if getattr(args, "subckt", None) and str(args.subckt).strip() != ckt_subckt:
        raise ValueError(
            f"Signoff --subckt {args.subckt!r} disagrees with {ckt_id}/ckt.yaml subckt {ckt_subckt!r}."
        )

    lay_meta = parse_simple_yaml((lay_dir / "lay.yaml").read_text(encoding="utf-8"))
    lay_cells = lay_meta.get("cells")
    if not isinstance(lay_cells, dict) or not lay_cells:
        raise ValueError(f"Signoff layout {lay_id}/lay.yaml missing 'cells' declarations.")

    build_dir = Path(args.build_dir).expanduser().resolve() if getattr(args, "build_dir", None) else gds_path.parent
    sm_path = build_dir / "structure-manifest.json"
    ce_path = build_dir / "check-evidence.json"
    cr_path = build_dir / "check-report.json"
    for req_label, req_path in (
        ("structure-manifest.json", sm_path),
        ("check-evidence.json", ce_path),
        ("check-report.json", cr_path),
    ):
        if not req_path.is_file():
            raise ValueError(f"Signoff requires checked Laylark build artifact {req_label} in {build_dir}.")

    replay_path: Path | None = None
    if getattr(args, "replay_evidence", None):
        replay_path = Path(args.replay_evidence).expanduser().resolve()
        if not replay_path.is_file():
            raise ValueError(f"Signoff --replay-evidence file not found: {replay_path}")
    else:
        for cand in (
            build_dir / "replay-report.json",
            build_dir / "assert-report.json",
            build_dir.parent / "replay-report.json",
            build_dir.parent / "assert-report.json",
            build_dir.parent / "layout-summary.json",
        ):
            if cand.is_file():
                replay_path = cand.resolve()
                break
    if replay_path is None:
        raise ValueError(
            f"Signoff requires offline `laylark assert` replay evidence (--replay-evidence or sibling replay-report.json near {build_dir})."
        )
    if _same_path(replay_path, cr_path):
        raise ValueError("Signoff --replay-evidence must be a distinct offline `laylark assert` replay report, not check-report.json.")

    gds_sha256 = _file_sha256(gds_path)
    gds_md5 = _file_md5(gds_path)
    ce_md5 = _file_md5(ce_path)
    sm_md5 = _file_md5(sm_path)

    sm = json.loads(sm_path.read_text(encoding="utf-8"))
    ce = json.loads(ce_path.read_text(encoding="utf-8"))
    _verify_gds_digests(sm, "structure-manifest.json", gds_md5, gds_sha256)
    _verify_gds_digests(ce, "check-evidence.json", gds_md5, gds_sha256)

    # Cross-check optional eval-report.json, delivery-manifest.public.json, and layout-summary.json digests
    eval_rep_path = build_dir / "eval-report.json"
    if eval_rep_path.is_file():
        eval_rep = json.loads(eval_rep_path.read_text(encoding="utf-8"))
        if eval_rep.get("completed") is not True:
            raise ValueError("Signoff eval-report.json is incomplete.")
        outs = eval_rep.get("outputs") or {}
        if isinstance(outs, dict):
            if outs.get("gds_md5") is not None and str(outs["gds_md5"]).lower() != gds_md5.lower():
                raise ValueError(f"Signoff eval-report.json gds_md5 mismatch: {outs['gds_md5']} vs {gds_md5}.")
            if outs.get("gds_sha256") is not None and str(outs["gds_sha256"]).lower() != gds_sha256.lower():
                raise ValueError(f"Signoff eval-report.json gds_sha256 mismatch: {outs['gds_sha256']} vs {gds_sha256}.")
            if outs.get("check_evidence_md5") is not None and str(outs["check_evidence_md5"]).lower() != ce_md5.lower():
                raise ValueError(
                    f"Signoff eval-report.json check_evidence_md5 mismatch: {outs['check_evidence_md5']} vs {ce_md5}."
                )
            if (
                outs.get("structure_manifest_md5") is not None
                and str(outs["structure_manifest_md5"]).lower() != sm_md5.lower()
            ):
                raise ValueError(
                    f"Signoff eval-report.json structure_manifest_md5 mismatch: {outs['structure_manifest_md5']} vs {sm_md5}."
                )

    for deliv_cand in (build_dir / "delivery-manifest.public.json", build_dir.parent / "layout-summary.json"):
        if not deliv_cand.is_file():
            continue
        d_obj = json.loads(deliv_cand.read_text(encoding="utf-8"))
        if not isinstance(d_obj, dict):
            continue
        rec_sha = d_obj.get("gds_sha256")
        if rec_sha is None and isinstance(d_obj.get("outputs"), dict):
            gds_ent = d_obj["outputs"].get("layout.gds") or d_obj["outputs"].get(gds_path.name)
            if isinstance(gds_ent, dict):
                rec_sha = gds_ent.get("sha256")
        if rec_sha is not None and str(rec_sha).strip().lower() != gds_sha256.lower():
            raise ValueError(
                f"Signoff GDS SHA-256 mismatch in {deliv_cand.name}: expected {rec_sha}, actual {gds_sha256}."
            )

    # Verify toa lay assemble `toa-run.json` assembly hashes when supplied or co-located
    lay_run_dir: Path | None = None
    lay_run_data: dict[str, Any] | None = None
    if getattr(args, "lay_run", None):
        lay_run_dir = Path(args.lay_run).expanduser().resolve()
        if not (lay_run_dir / "toa-run.json").is_file() and (lay_run_dir / "assemble" / "toa-run.json").is_file():
            lay_run_dir = (lay_run_dir / "assemble").resolve()
        if not (lay_run_dir / "toa-run.json").is_file():
            raise ValueError(f"Signoff --lay-run directory missing toa-run.json: {lay_run_dir}")
    elif (build_dir.parent / "assemble" / "toa-run.json").is_file():
        lay_run_dir = (build_dir.parent / "assemble").resolve()
    if lay_run_dir is not None:
        lay_run_data = json.loads((lay_run_dir / "toa-run.json").read_text(encoding="utf-8"))
        if lay_run_data.get("kind") != "layout":
            raise ValueError(f"Signoff layout assembly kind must be 'layout', got {lay_run_data.get('kind')!r}.")
        if lay_run_data.get("draft") is True:
            raise ValueError("Signoff rejects draft layout assembly (toa-run.json has draft=true).")
        if str(lay_run_data.get("target") or "").strip() != lay_id:
            raise ValueError(
                f"Signoff layout assembly target mismatch: toa-run.json has {lay_run_data.get('target')!r}, expected {lay_id!r}."
            )
        written_lay = lay_run_data.get("written")
        if not isinstance(written_lay, list) or not written_lay:
            raise ValueError("Signoff layout assembly toa-run.json missing 'written' file digests.")
        for item in written_lay:
            if not isinstance(item, dict) or not item.get("path") or not item.get("sha256"):
                raise ValueError(f"Signoff layout assembly invalid written entry: {item!r}.")
            rel_p = Path(str(item["path"]))
            fpath = rel_p if rel_p.is_absolute() else (lay_run_dir / rel_p).resolve()
            if not fpath.is_file():
                raise ValueError(f"Signoff layout assembly missing written file: {item['path']}.")
            actual_sha = _file_sha256(fpath)
            if actual_sha.lower() != str(item["sha256"]).strip().lower():
                raise ValueError(
                    f"Signoff layout assembly hash mismatch for {item['path']}: "
                    f"expected {item['sha256']}, actual {actual_sha}."
                )
        for cov in lay_run_data.get("input_coverage") or []:
            if not isinstance(cov, dict) or cov.get("status") != "sealed" or not cov.get("sha256"):
                continue
            if cov.get("root") == lay_id and cov.get("rel"):
                src_f = lay_dir / "src" / str(cov["rel"])
                if not src_f.is_file() or _file_sha256(src_f).lower() != str(cov["sha256"]).lower():
                    raise ValueError(f"Signoff layout source hash mismatch for {lay_id}/src/{cov['rel']}.")
            elif cov.get("owner") == ckt_id and cov.get("rel"):
                ckt_f = ckt_dir / str(cov["rel"])
                if not ckt_f.is_file() or _file_sha256(ckt_f).lower() != str(cov["sha256"]).lower():
                    raise ValueError(f"Signoff circuit source hash mismatch for {ckt_id}/{cov['rel']}.")

    # Exact selected-root binding in multi-root manifests:
    # selected --top -> output_roots -> logical_roots (manifest + evidence) -> generations -> masters -> cell_source -> lay.yaml
    sm_gens = sm.get("generations")
    if not isinstance(sm_gens, list) or not sm_gens:
        raise ValueError("Signoff structure-manifest.json missing 'generations'.")
    gen_by_id: dict[str, dict[str, Any]] = {}
    for g_ent in sm_gens:
        if not isinstance(g_ent, dict):
            raise ValueError("Signoff structure-manifest.json contains malformed generation record.")
        gid = str(g_ent.get("gen_id") or "").strip()
        if not gid:
            raise ValueError("Signoff structure-manifest.json generation missing 'gen_id'.")
        if gid in gen_by_id:
            raise ValueError(f"Signoff structure-manifest.json contains duplicate gen_id {gid!r}.")
        gen_by_id[gid] = g_ent

    ce_gens = ce.get("generations")
    if isinstance(ce_gens, list):
        ce_gen_ids: set[str] = set()
        for cg in ce_gens:
            if not isinstance(cg, dict):
                continue
            cgid = str(cg.get("gen_id") or "").strip()
            if not cgid:
                raise ValueError("Signoff check-evidence.json generation missing 'gen_id'.")
            if cgid in ce_gen_ids:
                raise ValueError(f"Signoff check-evidence.json contains duplicate gen_id {cgid!r}.")
            ce_gen_ids.add(cgid)

    output_roots = sm.get("output_roots")
    if not isinstance(output_roots, list) or not output_roots:
        raise ValueError("Signoff structure-manifest.json missing 'output_roots'.")
    matched_out_roots = [r for r in output_roots if isinstance(r, dict) and _strname(r.get("final_strname")) == selected_top]
    if len(matched_out_roots) != 1:
        raise ValueError(
            f"Signoff selected --top '{selected_top}' must match exactly 1 output_root in structure-manifest.json, "
            f"found {len(matched_out_roots)}."
        )
    out_root = matched_out_roots[0]
    selected_root_id = str(out_root.get("logical_root_id") or "").strip()
    selected_gen_id = str(out_root.get("gen_id") or "").strip()
    if not selected_root_id or not selected_gen_id:
        raise ValueError(
            f"Signoff output_root '{selected_top}' missing logical_root_id ({selected_root_id!r}) or gen_id ({selected_gen_id!r})."
        )

    for lr_label, lr_list in (
        ("structure-manifest.json", sm.get("logical_roots")),
        ("check-evidence.json", ce.get("logical_roots")),
    ):
        if not isinstance(lr_list, list) or not lr_list:
            raise ValueError(f"Signoff {lr_label} missing 'logical_roots'.")
        matched_lr = [
            lr for lr in lr_list if isinstance(lr, dict) and str(lr.get("logical_root_id") or "").strip() == selected_root_id
        ]
        if len(matched_lr) != 1:
            raise ValueError(
                f"Signoff {lr_label} must contain exactly 1 logical_root for {selected_root_id!r}, found {len(matched_lr)}."
            )
        lr_entry = matched_lr[0]
        if _strname(lr_entry.get("final_strname")) != selected_top:
            raise ValueError(
                f"Signoff {lr_label} logical_root {selected_root_id} final_strname "
                f"{_strname(lr_entry.get('final_strname'))!r} != selected --top {selected_top!r}."
            )
        if str(lr_entry.get("gen_id") or "").strip() != selected_gen_id:
            raise ValueError(
                f"Signoff {lr_label} logical_root {selected_root_id} gen_id "
                f"{lr_entry.get('gen_id')!r} != output_root gen_id {selected_gen_id!r}."
            )

    gen_entry = gen_by_id.get(selected_gen_id)
    if gen_entry is None:
        raise ValueError(
            f"Signoff selected --top '{selected_top}' references unknown gen_id {selected_gen_id!r}."
        )
    if _strname(gen_entry.get("final_strname")) != selected_top:
        raise ValueError(
            f"Signoff generation {selected_gen_id} final_strname {_strname(gen_entry.get('final_strname'))!r} "
            f"!= selected --top {selected_top!r}."
        )

    masters = sm.get("masters")
    if not isinstance(masters, list) or not masters:
        raise ValueError("Signoff structure-manifest.json missing 'masters'.")
    matched_masters = [m for m in masters if isinstance(m, dict) and _strname(m.get("final_strname")) == selected_top]
    if len(matched_masters) != 1:
        raise ValueError(
            f"Signoff selected --top '{selected_top}' must match exactly 1 master in structure-manifest.json, "
            f"found {len(matched_masters)}."
        )
    master_entry = matched_masters[0]
    m_gens = master_entry.get("logical_generations")
    if not isinstance(m_gens, list) or not m_gens:
        raise ValueError(f"Signoff master '{selected_top}' missing 'logical_generations'.")
    seen_mg_ids: set[str] = set()
    matched_m_gen: dict[str, Any] | None = None
    distinct_master_sources: set[tuple[str, str, str]] = set()
    for mg in m_gens:
        if not isinstance(mg, dict):
            raise ValueError(f"Signoff master '{selected_top}' contains malformed logical_generation.")
        mgid = str(mg.get("gen_id") or "").strip()
        if not mgid:
            raise ValueError(f"Signoff master '{selected_top}' logical_generation missing 'gen_id'.")
        if mgid in seen_mg_ids:
            raise ValueError(f"Signoff master '{selected_top}' contains duplicate gen_id {mgid!r}.")
        seen_mg_ids.add(mgid)
        mcs = mg.get("cell_source")
        if isinstance(mcs, dict):
            distinct_master_sources.add(
                (str(mcs.get("root") or "").strip(), str(mcs.get("file") or "").strip(), str(mcs.get("cell") or "").strip())
            )
        if mgid == selected_gen_id:
            matched_m_gen = mg
    if matched_m_gen is None:
        raise ValueError(
            f"Signoff master '{selected_top}' does not contain selected gen_id {selected_gen_id!r}."
        )
    if len(distinct_master_sources) != 1:
        raise ValueError(
            f"Signoff master '{selected_top}' merges multiple distinct source cells: {sorted(distinct_master_sources)}."
        )

    gen_cs = gen_entry.get("cell_source")
    master_cs = matched_m_gen.get("cell_source")
    if not isinstance(gen_cs, dict) or not isinstance(master_cs, dict):
        raise ValueError(f"Signoff generation {selected_gen_id} missing 'cell_source'.")
    cs_tuple_gen = (
        str(gen_cs.get("root") or "").strip(),
        str(gen_cs.get("file") or "").strip(),
        str(gen_cs.get("cell") or "").strip(),
    )
    cs_tuple_master = (
        str(master_cs.get("root") or "").strip(),
        str(master_cs.get("file") or "").strip(),
        str(master_cs.get("cell") or "").strip(),
    )
    if not all(cs_tuple_gen) or cs_tuple_gen != cs_tuple_master:
        raise ValueError(
            f"Signoff cell_source mismatch between generation {cs_tuple_gen} and master {cs_tuple_master}."
        )
    src_root, src_file, src_cell = cs_tuple_gen
    if src_root != lay_id:
        raise ValueError(
            f"Signoff selected --top '{selected_top}' came from root {src_root!r}, expected sealed layout {lay_id!r}."
        )

    source_cell_key = f"{src_file}:{src_cell}"
    cell_decl = lay_cells.get(source_cell_key)
    if not isinstance(cell_decl, dict):
        raise ValueError(
            f"Signoff source cell {source_cell_key!r} (resolved from --top '{selected_top}') "
            f"not declared in {lay_id}/lay.yaml cells."
        )
    decl_ckt = str(cell_decl.get("ckt") or "").strip()
    decl_ifc = str(cell_decl.get("ifc") or "").strip()
    if decl_ckt != ckt_id:
        raise ValueError(
            f"Signoff circuit mismatch for selected top '{selected_top}' ({source_cell_key}): "
            f"lay.yaml declares ckt={decl_ckt!r}, requested --ckt={ckt_id!r}."
        )
    if decl_ifc != ckt_ifc:
        raise ValueError(
            f"Signoff interface mismatch for selected top '{selected_top}' ({source_cell_key}): "
            f"lay.yaml declares ifc={decl_ifc!r}, {ckt_id}/ckt.yaml declares ifc={ckt_ifc!r}."
        )

    # Verify optional top_netlist_binding consistency with sealed ckt
    tnb = out_root.get("top_netlist_binding")
    if isinstance(tnb, dict):
        if tnb.get("subckt") and str(tnb["subckt"]).strip() != ckt_subckt:
            raise ValueError(
                f"Signoff top_netlist_binding subckt {tnb['subckt']!r} != {ckt_id}/ckt.yaml subckt {ckt_subckt!r}."
            )
        nl_name = str(tnb.get("netlist_name") or "").strip()
        if nl_name and lay_run_data is not None:
            eff_nls = (lay_run_data.get("netlists") or {}).get("effective") or {}
            if nl_name in eff_nls and str(eff_nls[nl_name]).strip() != ckt_id:
                raise ValueError(
                    f"Signoff layout assembly bound logical netlist {nl_name!r} to {eff_nls[nl_name]!r}, expected {ckt_id!r}."
                )
        if nl_name:
            src_nls = (ce.get("source_inputs") or {}).get("netlists") or []
            ckt_slug = ckt_id.replace("_", "-")
            for nl_rec in src_nls:
                if not isinstance(nl_rec, dict) or nl_rec.get("logical_name") != nl_name:
                    continue
                for nf in nl_rec.get("files") or []:
                    if not isinstance(nf, dict) or not nf.get("rel_path") or not nf.get("md5"):
                        continue
                    rp = str(nf["rel_path"]).replace("\\", "/")
                    prefix_slug = f"src/{ckt_slug}/"
                    if rp.startswith(prefix_slug):
                        leaf = ckt_dir / rp[len(prefix_slug) :]
                        if not leaf.is_file() or _file_md5(leaf).lower() != str(nf["md5"]).lower():
                            raise ValueError(
                                f"Signoff check-evidence netlist hash mismatch for {ckt_id}/{rp[len(prefix_slug):]}."
                            )

    # Validate BOTH checked build report AND offline laylark assert replay report
    build_report_obj = _load_laylark_check_report(cr_path)
    replay_report_obj = _load_laylark_check_report(replay_path)
    build_check_audit = _validate_laylark_check_report(
        build_report_obj,
        label="checked build report (check-report.json)",
        selected_root_id=selected_root_id,
        selected_top=selected_top,
        gds_md5=gds_md5,
        gds_sha256=gds_sha256,
        ce_md5=ce_md5,
    )
    replay_check_audit = _validate_laylark_check_report(
        replay_report_obj,
        label=f"offline replay report ({replay_path.name})",
        selected_root_id=selected_root_id,
        selected_top=selected_top,
        gds_md5=gds_md5,
        gds_sha256=gds_sha256,
        ce_md5=ce_md5,
    )

    return {
        "layout": lay_id,
        "layout_dir": lay_dir,
        "circuit": ckt_id,
        "circuit_dir": ckt_dir,
        "interface": ckt_ifc,
        "subckt": ckt_subckt,
        "top": selected_top,
        "source_cell": source_cell_key,
        "logical_root_id": selected_root_id,
        "gen_id": selected_gen_id,
        "gds_sha256": gds_sha256,
        "gds_md5": gds_md5,
        "build_dir": str(build_dir),
        "build_check_report": str(cr_path),
        "replay_check_report": str(replay_path),
        "build_check": build_check_audit,
        "replay_check": replay_check_audit,
    }


def _classify_stage_statuses(
    result: Any,
    stage_status: str | None,
    *,
    backend: str,
    submitted: bool,
    dry_run: bool,
    is_lvs: bool = False,
) -> dict[str, str]:
    """Produce separate `handoff_status`, `job_status`, and (for LVS) `lvs_verdict` fields."""
    if stage_status is None:
        out: dict[str, str] = {"handoff_status": "not_run", "job_status": "not_run"}
        if is_lvs:
            out["lvs_verdict"] = "not_run"
        return out

    if dry_run or stage_status == "dry_run":
        out = {"handoff_status": "created", "job_status": "not_run"}
        if is_lvs:
            out["lvs_verdict"] = "not_run"
        return out

    res_dict = result if isinstance(result, dict) else {}
    if backend == "seancer":
        if submitted:
            handoff_status = "submitted"
            state_low = str(res_dict.get("state") or "").strip().lower()
            verdict_low = str(res_dict.get("verdict") or "").strip().lower()
            if stage_status == "handoff" or res_dict.get("returncode") == 4:
                job_status = "queued_or_running"
                lvs_verdict = "pending"
            elif stage_status == "verified":
                job_status = "succeeded"
                lvs_verdict = "match"
            else:
                if state_low == "succeeded" and verdict_low in ("fail", "failed", "mismatch", "incorrect", "not_compared"):
                    job_status = "succeeded"
                    lvs_verdict = "not_compared" if verdict_low == "not_compared" else "mismatch"
                else:
                    job_status = "failed"
                    lvs_verdict = (
                        "mismatch"
                        if verdict_low in ("fail", "failed", "mismatch", "incorrect")
                        else "not_compared"
                    )
        else:
            handoff_status = "created"
            job_status = "not_run"
            lvs_verdict = "not_run"
    elif backend in ("pa-verify", "klayout"):
        handoff_status = "local"
        if stage_status == "verified":
            job_status = "succeeded"
            lvs_verdict = "match"
        elif stage_status == "unchecked":
            job_status = "succeeded"
            lvs_verdict = "not_compared"
        else:
            # Distinguish structured LVS comparison mismatch from tool execution crash
            verdict_low = str(res_dict.get("verdict") or "").strip().lower()
            has_structured_lvs = (
                is_lvs
                and isinstance(result, dict)
                and (
                    verdict_low in ("fail", "failed", "mismatch", "incorrect", "not_compared")
                    or "matched" in res_dict
                    or "mismatches" in res_dict
                    or "devices" in res_dict
                    or "nets" in res_dict
                    or res_dict.get("ok") is False
                    and "error" not in res_dict
                )
            )
            if has_structured_lvs:
                job_status = "succeeded"
                lvs_verdict = "not_compared" if verdict_low == "not_compared" else "mismatch"
            else:
                job_status = "failed"
                lvs_verdict = "not_compared"
    else:
        handoff_status = "created"
        job_status = "not_run"
        lvs_verdict = "not_run"

    out = {"handoff_status": handoff_status, "job_status": job_status}
    if is_lvs:
        out["lvs_verdict"] = lvs_verdict
    return out


def cmd_verify(args: argparse.Namespace, root: Path, project: dict[str, Any], prefix: str | None) -> dict[str, Any]:
    pdk_dir = resolve_pdk_dir(root, project, args.pdk_path, prefix)
    pdk_pack_kind = resolve_pdk_pack_kind(pdk_dir)
    lib_dir = (root / (args.lib or (project.get("paths") or {}).get("toa_lib") or "toa-lib")).resolve()
    exe = project.get("execution") or {}
    gds_path: Path | None = Path(args.gds).resolve() if getattr(args, "gds", None) else None
    layout_ref: str | None = (getattr(args, "layout_ref", None) or "").strip() or None
    layout_ref_gds_sha256: str | None = None
    no_server_device_map = bool(getattr(args, "no_server_device_map", False))

    if gds_path is None and layout_ref is None and getattr(args, "lay_run", None):
        found_ref, lay_summary = _resolve_run_ref(
            str(args.lay_run),
            key="layout_ref",
            summary_files=("summary.json", "layout-summary.json"),
        )
        if found_ref:
            layout_ref = found_ref
            if isinstance(lay_summary, dict) and isinstance(lay_summary.get("gds_sha256"), str):
                layout_ref_gds_sha256 = lay_summary["gds_sha256"].strip() or None
        elif isinstance(lay_summary, dict) and isinstance(lay_summary.get("gds"), str) and lay_summary["gds"].strip():
            cand_gds = Path(lay_summary["gds"]).expanduser()
            if cand_gds.is_file():
                gds_path = cand_gds.resolve()
        if gds_path is None and layout_ref is None:
            raise ValueError(
                f"--lay-run {args.lay_run!r} does not contain a 'layout_ref' or existing 'gds' in summary.json / layout-summary.json."
            )

    if gds_path is None and layout_ref is None:
        raise ValueError(
            "verify requires --gds <file>, or --layout-ref <ref> / --lay-run <dir> (when backend is 'seancer')."
        )

    need_drc = args.kind in ("drc", "both", "all")
    need_lvs = args.kind in ("lvs", "both", "all")
    need_pex = args.kind in ("pex", "all")

    if gds_path is None:
        for stage_name, active in (("drc", need_drc), ("lvs", need_lvs), ("pex", need_pex)):
            if not active:
                continue
            st_backend = str((exe.get(stage_name) or {}).get("backend") or "pa-verify")
            if st_backend != "seancer":
                raise ValueError(
                    f"--layout-ref / remote --lay-run without local --gds requires backend='seancer' "
                    f"(stage '{stage_name}' is configured as {st_backend!r})."
                )

    signoff_mode = bool(getattr(args, "signoff", False))
    signoff_ctx: dict[str, Any] | None = None
    if signoff_mode:
        if args.dry_run:
            raise ValueError("--signoff cannot be combined with --dry-run; real checked artifacts are required.")
        if gds_path is None:
            raise ValueError("--signoff requires a local --gds and checked build artifacts.")
        signoff_ctx = _verify_signoff_provenance(root=root, lib_dir=lib_dir, args=args, gds_path=gds_path)

    run_dir = make_run_dir(root, project, "verify", args.run_id)
    steps: list[dict[str, Any]] = []
    check_statuses: list[str] = []
    drc_result: Any = None
    lvs_result: Any = None
    pex_result: Any = None
    drc_stage_status: str | None = None
    lvs_stage_status: str | None = None
    pex_stage_status: str | None = None

    if gds_path is not None and not gds_path.is_file() and not args.dry_run:
        raise FileNotFoundError(f"GDS file not found: {gds_path}")
    layout_input = layout_ref if layout_ref else str(gds_path)
    gds_sha256_initial = (
        signoff_ctx["gds_sha256"]
        if signoff_ctx is not None
        else (
            _file_sha256(gds_path)
            if (gds_path is not None and gds_path.is_file())
            else layout_ref_gds_sha256
        )
    )
    if signoff_ctx is not None:
        steps.append(
            {
                "step": "signoff_provenance_check",
                "returncode": 0,
                "layout": signoff_ctx["layout"],
                "circuit": signoff_ctx["circuit"],
                "interface": signoff_ctx["interface"],
                "top": signoff_ctx["top"],
                "source_cell": signoff_ctx["source_cell"],
                "gds_sha256": signoff_ctx["gds_sha256"],
            }
        )

    py_runner = _find_klayout_runner(pdk_dir)
    failed = False
    drc_failed = False
    continue_on_drc_fail = bool(getattr(args, "continue_on_drc_fail", False))

    if need_drc:
        drc_cfg = exe.get("drc") or {}
        backend = drc_cfg.get("backend", "pa-verify")
        if backend == "pa-verify":
            pa_ver_bin = find_tool(str(drc_cfg.get("command") or "pa-verify"), None, prefix)
            st, drc_result, step = _run_pa_verify_drc(
                pa_ver_bin=pa_ver_bin,
                pdk_dir=pdk_dir,
                gds_path=gds_path,
                top=args.top,
                flags=list(drc_cfg.get("flags") or []),
                run_dir=run_dir,
                dry_run=args.dry_run,
            )
            steps.append(step)
            check_statuses.append(st)
            if st == "failed":
                drc_failed = True
        elif backend == "klayout":
            pa_ver_bin = find_tool("pa-verify", None, prefix)
            kl_py = find_tool("klayout-py", None, prefix)
            if py_runner and pa_ver_bin:
                st, drc_result, step = _run_pa_verify_drc(
                    pa_ver_bin=pa_ver_bin,
                    pdk_dir=pdk_dir,
                    gds_path=gds_path,
                    top=args.top,
                    flags=[],
                    run_dir=run_dir,
                    dry_run=args.dry_run,
                )
                steps.append(step)
                check_statuses.append(st)
                if st == "failed":
                    drc_failed = True
            elif py_runner and (kl_py or args.dry_run):
                cmd = [
                    kl_py or "klayout-py",
                    "run",
                    str(py_runner),
                    "drc",
                    "--gds",
                    str(gds_path),
                    "--json",
                ]
                if args.top:
                    cmd.extend(["--top", args.top])
                res = run_cmd(cmd, cwd=run_dir, dry_run=args.dry_run)
                drc_result = _parse_json_maybe(res["stdout"])
                steps.append({"step": "drc_klayout_py", "returncode": res["returncode"], "cmd": cmd})
                if args.dry_run:
                    check_statuses.append("dry_run")
                elif res["returncode"] == 0 and isinstance(drc_result, dict) and drc_result.get("ok") is True:
                    check_statuses.append("verified")
                else:
                    check_statuses.append("failed")
                    drc_failed = True
            else:
                deck = (
                    next(iter(sorted((pdk_dir / "verification" / "drc").glob("*.drc"))), None)
                    if pdk_dir and (pdk_dir / "verification" / "drc").is_dir()
                    else None
                )
                kl = find_tool(str(drc_cfg.get("command") or "klayout"), None, prefix) or "klayout"
                rdb = run_dir / "drc.rdb"
                cmd = [
                    kl,
                    *(drc_cfg.get("flags") or ["-b"]),
                    "-r",
                    str(deck or "<pdk>/verification/drc/rules.drc"),
                    "-rd",
                    f"input={gds_path}",
                    "-rd",
                    f"report={rdb}",
                ]
                res = run_cmd(cmd, cwd=run_dir, dry_run=args.dry_run)
                steps.append({"step": "drc_klayout", "returncode": res["returncode"], "cmd": cmd})
                if args.dry_run:
                    check_statuses.append("dry_run")
                elif res["returncode"] != 0:
                    drc_result = {"status": "failed", "returncode": res["returncode"], "report": str(rdb)}
                    check_statuses.append("failed")
                    drc_failed = True
                else:
                    # Raw `klayout -b` exits 0 even when a DRC deck writes violations to RDB.
                    # Never report verified PASS without a structured verdict parser.
                    drc_result = {
                        "status": "unchecked",
                        "ok": False,
                        "report": str(rdb),
                        "note": "Raw batch DRC exited 0 without structured verdict parsing; inspect report or use pa-verify.",
                    }
                    check_statuses.append("unchecked")
        elif backend == "seancer" and args.submit:
            seancer_bin = find_tool(str(drc_cfg.get("command") or "seancer"), None, prefix) or (
                str(drc_cfg.get("command") or "seancer") if args.dry_run else None
            )
            if not seancer_bin:
                raise RuntimeError("seancer binary not found on PATH or --prefix / PLAIN_ANALOG_HOME.")
            job_kind = str(drc_cfg.get("job_type") or "layout.calibre-drc@1")
            drc_inputs, sets = _build_seancer_drc_spec(
                job_kind=job_kind,
                drc_cfg=drc_cfg,
                project=project,
                layout_input=layout_input,
                top=args.top,
            )
            drc_submit_cfg = dict(drc_cfg)
            drc_submit_cfg.setdefault("mode", "batch")
            s_status, drc_result, s_steps = _submit_seancer_job(
                seancer_bin=seancer_bin,
                job_kind=job_kind,
                inputs=drc_inputs,
                sets=sets,
                run_id=f"{run_dir.name}-drc",
                cfg=drc_submit_cfg,
                wait=args.wait,
                fetch_mode=args.fetch,
                fetch_dir=run_dir / "drc-out",
                cwd=run_dir,
                dry_run=args.dry_run,
                step_prefix="drc",
                min_budget_cpu_min=args.min_budget_cpu_min,
                skip_usage_check=bool(args.skip_usage_check),
            )
            steps.extend(s_steps)
            check_statuses.append(s_status)
            if s_status == "failed":
                drc_failed = True
        else:
            handoff = run_dir / f"{backend}-drc-handoff.json"
            drc_handoff_doc: dict[str, Any] = {
                "backend": backend,
                "config": drc_cfg,
                "gds": str(gds_path) if gds_path is not None else None,
                "layout_ref": layout_ref,
            }
            drc_result = {
                "status": "dry_run" if args.dry_run else "handoff",
                "ok": False,
                "backend": backend,
                "handoff": str(handoff),
            }
            if backend == "seancer":
                job_kind = str(drc_cfg.get("job_type") or "layout.calibre-drc@1")
                drc_inputs, drc_sets = _build_seancer_drc_spec(
                    job_kind=job_kind,
                    drc_cfg=drc_cfg,
                    project=project,
                    layout_input=layout_input,
                    top=args.top,
                )
                drc_handoff_doc["job_kind"] = job_kind
                drc_handoff_doc["inputs"] = [{"name": k, "value": v} for k, v in drc_inputs]
                drc_handoff_doc["sets"] = [{"name": k, "value": v} for k, v in drc_sets]
                drc_result["job_kind"] = job_kind
                drc_result["inputs"] = drc_handoff_doc["inputs"]
                drc_result["sets"] = drc_handoff_doc["sets"]
            if not args.dry_run:
                handoff.write_text(
                    json.dumps(drc_handoff_doc, indent=2) + "\n",
                    encoding="utf-8",
                )
            steps.append({"step": f"drc_{backend}_handoff", "returncode": 0, "handoff": str(handoff)})
            check_statuses.append("dry_run" if args.dry_run else "handoff")

        if drc_failed and not continue_on_drc_fail:
            failed = True
        drc_stage_status = check_statuses[-1] if check_statuses else None

    # Assemble shared reference schematic (and apply device_map.json once) when LVS and/or PEX is requested
    lvs_cfg = exe.get("lvs") or {}
    pex_cfg = exe.get("pex") or {}
    lvs_format = str(args.lvs_format or lvs_cfg.get("format") or "spice").strip().lower()
    if lvs_format not in ("spice", "cdl"):
        raise ValueError(f"Unsupported LVS netlist format: {lvs_format!r} (expected 'spice' or 'cdl').")
    lvs_ext = "cdl" if lvs_format == "cdl" else "sp"
    base_netlist_path: Path | None = None
    mapped_netlist_path: Path | None = None
    device_map_info: dict[str, Any] | None = None
    cdl_sha256: str | None = None
    subckt_name: str | None = signoff_ctx["subckt"] if signoff_ctx is not None else args.subckt

    if not failed and (need_lvs or need_pex):
        if args.ckt:
            toa_bin = find_tool("toa", args.toa, prefix)
            if not toa_bin:
                raise RuntimeError("toa binary required to assemble --ckt for LVS/PEX.")
            ckt_out = run_dir / "lvs-ckt"
            ckt_dir = (
                signoff_ctx["circuit_dir"]
                if signoff_ctx is not None
                else _resolve_toa_object_dir(root, lib_dir, args.ckt)
            )
            ckt_target = str(ckt_dir) if ckt_dir is not None else args.ckt
            asm_cmd = [
                toa_bin,
                "-C",
                str(root if (root / "library.source.jsonl").is_file() else lib_dir),
                "--offline",
                "--no-workspace",
                "ckt",
                "assemble",
                ckt_target,
                "--relative",
                "--format",
                lvs_format,
                "-o",
                str(ckt_out),
                "--json",
            ]
            asm = run_cmd(asm_cmd, cwd=root, dry_run=args.dry_run)
            steps.append({"step": "toa_ckt_assemble", "returncode": asm["returncode"], "cmd": asm_cmd})
            if asm["returncode"] != 0:
                failed = True
                check_statuses.append("failed")
            elif not args.dry_run:
                if signoff_ctx is not None:
                    run_data = _validate_assembled_ckt_run(ckt_out, signoff_ctx["circuit"], signoff_ctx["subckt"])
                else:
                    run_data = json.loads((ckt_out / "toa-run.json").read_text(encoding="utf-8"))
                top_rel = run_data.get("top")
                if top_rel:
                    cand = Path(top_rel)
                    top_sp = cand if cand.is_absolute() else (ckt_out / cand).resolve()
                    base_netlist_path = _flatten_spice_includes(top_sp, ckt_out / f"flattened.{lvs_ext}")
                if not subckt_name and run_data.get("subckt"):
                    subckt_name = str(run_data["subckt"])
        elif args.schematic:
            base_netlist_path = Path(args.schematic).resolve()

        mapped_netlist_path = base_netlist_path
        map_cfg = lvs_cfg if lvs_cfg.get("device_map") else pex_cfg
        device_map_path = resolve_device_map(root, pdk_dir, map_cfg, args.device_map)
        if not failed and device_map_path and mapped_netlist_path and not args.dry_run:
            mapped_out = run_dir / "lvs-ckt" / f"lvs_mapped.{lvs_ext}"
            device_map_info = _apply_lvs_device_map(
                mapped_netlist_path, device_map_path, mapped_out, lvs_format=lvs_format
            )
            mapped_netlist_path = mapped_out
            step_map: dict[str, Any] = {
                "step": "lvs_device_map",
                "returncode": 0,
                "device_map": str(device_map_path),
                "device_map_sha256": device_map_info["device_map_sha256"],
                "rewritten_instances": device_map_info["rewritten_instances"],
            }
            if device_map_info.get("normalized_spectre_instances"):
                step_map["normalized_spectre_instances"] = device_map_info["normalized_spectre_instances"]
            if device_map_info.get("appended_stubs"):
                step_map["appended_stubs"] = device_map_info["appended_stubs"]
            steps.append(step_map)
        if not failed and mapped_netlist_path and mapped_netlist_path.is_file() and not args.dry_run:
            cdl_sha256 = _file_sha256(mapped_netlist_path)
        if signoff_ctx is not None and not failed:
            if not mapped_netlist_path or not mapped_netlist_path.is_file() or not cdl_sha256:
                raise ValueError("Signoff failed to derive mapped CDL/SPICE netlist from sealed --ckt.")
            if _file_sha256(gds_path) != gds_sha256_initial:
                raise ValueError("Signoff GDS file changed on disk before verification.")

    if not failed and need_lvs:
        backend = lvs_cfg.get("backend", "pa-verify")
        netlist_path: Path | None = mapped_netlist_path

        if not failed:
            if backend == "pa-verify":
                pa_ver_bin = find_tool(str(lvs_cfg.get("command") or "pa-verify"), None, prefix)
                st, lvs_result, step = _run_pa_verify_lvs(
                    pa_ver_bin=pa_ver_bin,
                    pdk_dir=pdk_dir,
                    gds_path=gds_path,
                    netlist_path=netlist_path,
                    lvs_ext=lvs_ext,
                    top=args.top,
                    subckt_name=subckt_name,
                    flags=list(lvs_cfg.get("flags") or []),
                    run_dir=run_dir,
                    dry_run=args.dry_run,
                )
                if isinstance(lvs_result, dict):
                    lvs_result.setdefault("lvs_format", lvs_format)
                    if device_map_info:
                        lvs_result["device_map"] = device_map_info
                steps.append(step)
                check_statuses.append(st)
                if st == "failed":
                    failed = True
            elif backend == "klayout":
                pa_ver_bin = find_tool("pa-verify", None, prefix)
                kl_py = find_tool("klayout-py", None, prefix)
                if py_runner and pa_ver_bin:
                    st, lvs_result, step = _run_pa_verify_lvs(
                        pa_ver_bin=pa_ver_bin,
                        pdk_dir=pdk_dir,
                        gds_path=gds_path,
                        netlist_path=netlist_path,
                        lvs_ext=lvs_ext,
                        top=args.top,
                        subckt_name=subckt_name,
                        flags=[],
                        run_dir=run_dir,
                        dry_run=args.dry_run,
                    )
                    if isinstance(lvs_result, dict):
                        lvs_result.setdefault("lvs_format", lvs_format)
                        if device_map_info:
                            lvs_result["device_map"] = device_map_info
                    steps.append(step)
                    check_statuses.append(st)
                    if st == "failed":
                        failed = True
                elif py_runner and (kl_py or args.dry_run):
                    cmd = [
                        kl_py or "klayout-py",
                        "run",
                        str(py_runner),
                        "lvs",
                        "--gds",
                        str(gds_path),
                        "--schematic",
                        str(netlist_path or f"<assembled.{lvs_ext}>"),
                        "--json",
                    ]
                    if args.top:
                        cmd.extend(["--top", args.top])
                    if subckt_name:
                        cmd.extend(["--subckt", subckt_name])
                    res = run_cmd(cmd, cwd=run_dir, dry_run=args.dry_run)
                    lvs_result = _parse_json_maybe(res["stdout"])
                    steps.append({"step": "lvs_klayout_py", "returncode": res["returncode"], "cmd": cmd})
                    if args.dry_run:
                        check_statuses.append("dry_run")
                    elif res["returncode"] == 0 and isinstance(lvs_result, dict) and lvs_result.get("ok") is True:
                        check_statuses.append("verified")
                    else:
                        check_statuses.append("failed")
                        failed = True
                else:
                    deck = (
                        next(iter(sorted((pdk_dir / "verification" / "lvs").glob("*.lvs"))), None)
                        if pdk_dir and (pdk_dir / "verification" / "lvs").is_dir()
                        else None
                    )
                    kl = find_tool(str(lvs_cfg.get("command") or "klayout"), None, prefix) or "klayout"
                    rep = run_dir / "lvs.lvsdb"
                    cmd = [
                        kl,
                        *(lvs_cfg.get("flags") or ["-b"]),
                        "-r",
                        str(deck or "<pdk>/verification/lvs/rules.lvs"),
                        "-rd",
                        f"input={gds_path}",
                        "-rd",
                        f"schematic={netlist_path or f'<assembled.{lvs_ext}>'}",
                        "-rd",
                        f"report={rep}",
                    ]
                    if args.top:
                        cmd.extend(["-rd", f"top={args.top}"])
                    res = run_cmd(cmd, cwd=run_dir, dry_run=args.dry_run)
                    steps.append({"step": "lvs_klayout", "returncode": res["returncode"], "cmd": cmd})
                    if args.dry_run:
                        check_statuses.append("dry_run")
                    elif res["returncode"] != 0:
                        lvs_result = {"status": "failed", "returncode": res["returncode"], "report": str(rep)}
                        check_statuses.append("failed")
                        failed = True
                    else:
                        lvs_result = {
                            "status": "unchecked",
                            "ok": False,
                            "report": str(rep),
                            "note": "Raw batch LVS exited 0 without structured verdict parsing; inspect report or use pa-verify.",
                        }
                        check_statuses.append("unchecked")
            elif backend == "seancer" and args.submit:
                seancer_bin = find_tool(str(lvs_cfg.get("command") or "seancer"), None, prefix) or (
                    str(lvs_cfg.get("command") or "seancer") if args.dry_run else None
                )
                if not seancer_bin:
                    raise RuntimeError("seancer binary not found on PATH or --prefix / PLAIN_ANALOG_HOME.")
                if not netlist_path and not args.dry_run:
                    raise RuntimeError("LVS requires --ckt or --schematic.")
                job_kind = str(lvs_cfg.get("job_type") or "layout.calibre-lvs@1")
                lvs_inputs, sets = _build_seancer_lvs_spec(
                    job_kind=job_kind,
                    lvs_cfg=lvs_cfg,
                    project=project,
                    layout_input=layout_input,
                    schematic_input=str(netlist_path or f"<assembled.{lvs_ext}>"),
                    top=args.top,
                    subckt_name=subckt_name,
                    no_server_device_map=no_server_device_map,
                )
                lvs_submit_cfg = dict(lvs_cfg)
                lvs_submit_cfg.setdefault("mode", "batch")
                s_status, lvs_result, s_steps = _submit_seancer_job(
                    seancer_bin=seancer_bin,
                    job_kind=job_kind,
                    inputs=lvs_inputs,
                    sets=sets,
                    run_id=f"{run_dir.name}-lvs",
                    cfg=lvs_submit_cfg,
                    wait=args.wait,
                    fetch_mode=args.fetch,
                    fetch_dir=run_dir / "lvs-out",
                    cwd=run_dir,
                    dry_run=args.dry_run,
                    step_prefix="lvs",
                    min_budget_cpu_min=args.min_budget_cpu_min,
                    skip_usage_check=bool(args.skip_usage_check),
                )
                if isinstance(lvs_result, dict):
                    lvs_result["lvs_format"] = lvs_format
                    if device_map_info:
                        lvs_result["device_map"] = device_map_info
                steps.extend(s_steps)
                check_statuses.append(s_status)
                if s_status == "failed":
                    failed = True
            else:
                handoff = run_dir / f"{backend}-lvs-handoff.json"
                lvs_handoff_doc: dict[str, Any] = {
                    "backend": backend,
                    "handoff_status": "created",
                    "job_status": "not_run",
                    "lvs_verdict": "not_run",
                    "signoff": signoff_mode,
                    "reference_origin": (
                        "sealed_circuit_signoff"
                        if signoff_ctx is not None
                        else ("direct_schematic_exploratory" if args.schematic else "assembled_circuit_exploratory")
                    ),
                    "config": lvs_cfg,
                    "gds": str(gds_path) if gds_path is not None else None,
                    "layout_ref": layout_ref,
                    "gds_sha256": gds_sha256_initial,
                    "schematic": str(netlist_path) if netlist_path else None,
                    "cdl_sha256": cdl_sha256,
                    "lvs_format": lvs_format,
                    "device_map": device_map_info,
                    "no_server_device_map": no_server_device_map,
                    "top": args.top,
                    "subckt": subckt_name,
                }
                lvs_result = {
                    "status": "dry_run" if args.dry_run else "handoff",
                    "ok": False,
                    "backend": backend,
                    "lvs_format": lvs_format,
                    "device_map": device_map_info,
                    "handoff": str(handoff),
                }
                if backend == "seancer":
                    job_kind = str(lvs_cfg.get("job_type") or "layout.calibre-lvs@1")
                    lvs_inputs, lvs_sets = _build_seancer_lvs_spec(
                        job_kind=job_kind,
                        lvs_cfg=lvs_cfg,
                        project=project,
                        layout_input=layout_input,
                        schematic_input=str(netlist_path or f"<assembled.{lvs_ext}>"),
                        top=args.top,
                        subckt_name=subckt_name,
                        no_server_device_map=no_server_device_map,
                    )
                    lvs_handoff_doc["job_kind"] = job_kind
                    lvs_handoff_doc["inputs"] = [{"name": k, "value": v} for k, v in lvs_inputs]
                    lvs_handoff_doc["sets"] = [{"name": k, "value": v} for k, v in lvs_sets]
                    lvs_result["job_kind"] = job_kind
                    lvs_result["inputs"] = lvs_handoff_doc["inputs"]
                    lvs_result["sets"] = lvs_handoff_doc["sets"]
                if not args.dry_run:
                    handoff.write_text(
                        json.dumps(lvs_handoff_doc, indent=2) + "\n",
                        encoding="utf-8",
                    )
                steps.append({"step": f"lvs_{backend}_handoff", "returncode": 0, "handoff": str(handoff)})
                check_statuses.append("dry_run" if args.dry_run else "handoff")
        lvs_stage_status = check_statuses[-1] if check_statuses else None

    if not failed and need_pex:
        if signoff_ctx is not None:
            if _file_sha256(gds_path) != gds_sha256_initial:
                raise ValueError("Signoff GDS file changed on disk before PEX.")
            if mapped_netlist_path and cdl_sha256 and _file_sha256(mapped_netlist_path) != cdl_sha256:
                raise ValueError("Signoff derived CDL file changed on disk before PEX.")
        backend = pex_cfg.get("backend", "pa-verify")
        pex_netlist_path: Path | None = mapped_netlist_path
        pex_stem = args.top or subckt_name or (gds_path.stem if gds_path is not None else "layout")
        pex_out = (
            Path(args.pex_out).expanduser().resolve()
            if args.pex_out
            else (run_dir / "pex" / f"{pex_stem}_pex.sp").resolve()
        )
        pex_stack = Path(args.pex_stack).expanduser().resolve() if args.pex_stack else None

        if backend == "pa-verify":
            if getattr(args, "pex_ground", None) is not None and str(args.pex_ground).strip():
                raise ValueError(
                    "--pex-ground is only supported for remote layout.calibre-pex@1, not local pa-verify "
                    "(override substrate_net via --pex-stack / --stack)."
                )
            if getattr(args, "pex_ground_export", None) is not None and str(args.pex_ground_export).strip():
                raise ValueError(
                    "--pex-ground-export is only supported for remote layout.calibre-pex@1, not local pa-verify."
                )
            pex_mode = str(args.pex_mode or pex_cfg.get("mode") or "rc").strip().lower()
            if pex_mode not in ("c", "rc"):
                raise ValueError(f"Unsupported pa-verify PEX mode: {pex_mode!r} (expected 'c' or 'rc').")
            pa_ver_bin = find_tool(str(pex_cfg.get("command") or "pa-verify"), None, prefix)
            st, pex_result, step = _run_pa_verify_pex(
                pa_ver_bin=pa_ver_bin,
                pdk_dir=pdk_dir,
                gds_path=gds_path,
                out_path=pex_out,
                schematic_path=pex_netlist_path,
                top=args.top or subckt_name,
                mode=pex_mode,
                no_coupling=bool(args.pex_no_coupling),
                stack_path=pex_stack,
                flags=list(pex_cfg.get("flags") or []),
                run_dir=run_dir,
                dry_run=args.dry_run,
            )
            if isinstance(pex_result, dict) and device_map_info:
                pex_result["device_map"] = device_map_info
            steps.append(step)
            check_statuses.append(st)
            if st == "failed":
                failed = True
        elif backend == "seancer" and args.submit:
            seancer_bin = find_tool(str(pex_cfg.get("command") or "seancer"), None, prefix) or (
                str(pex_cfg.get("command") or "seancer") if args.dry_run else None
            )
            if not seancer_bin:
                raise RuntimeError("seancer binary not found on PATH or --prefix / PLAIN_ANALOG_HOME.")
            job_kind = str(pex_cfg.get("job_type") or "layout.calibre-pex@1")
            is_pa_verify_pex = _is_seancer_pa_verify_kind(job_kind)
            if not is_pa_verify_pex and not pex_netlist_path and not args.dry_run:
                raise RuntimeError("Remote seancer PEX requires --ckt or --schematic.")
            if pex_netlist_path is not None:
                pex_sch_input: str | None = str(pex_netlist_path)
            elif is_pa_verify_pex:
                pex_sch_input = f"<assembled.{lvs_ext}>" if (args.dry_run and args.ckt) else None
            else:
                pex_sch_input = f"<assembled.{lvs_ext}>"
            pex_inputs, sets, pex_meta = _build_seancer_pex_spec(
                job_kind=job_kind,
                pex_cfg=pex_cfg,
                project=project,
                pdk_dir=pdk_dir,
                layout_input=layout_input,
                schematic_input=pex_sch_input,
                top=args.top,
                subckt_name=subckt_name,
                cli_extract=args.extract,
                cli_pex_mode=args.pex_mode,
                cli_no_coupling=bool(args.pex_no_coupling),
                no_server_device_map=no_server_device_map,
                cli_pex_ground=getattr(args, "pex_ground", None),
                cli_pex_ground_export=getattr(args, "pex_ground_export", None),
            )
            pex_submit_cfg = dict(pex_cfg)
            pex_submit_cfg["mode"] = pex_meta["sched_mode"]
            s_status, pex_result, s_steps = _submit_seancer_job(
                seancer_bin=seancer_bin,
                job_kind=job_kind,
                inputs=pex_inputs,
                sets=sets,
                run_id=f"{run_dir.name}-pex",
                cfg=pex_submit_cfg,
                wait=args.wait,
                fetch_mode=args.fetch,
                fetch_dir=run_dir / "pex-out",
                cwd=run_dir,
                dry_run=args.dry_run,
                step_prefix="pex",
                min_budget_cpu_min=args.min_budget_cpu_min,
                skip_usage_check=bool(args.skip_usage_check),
            )
            if isinstance(pex_result, dict):
                pex_result["lvs_format"] = lvs_format
                if device_map_info:
                    pex_result["device_map"] = device_map_info
                if is_pa_verify_pex:
                    pex_result["pex_mode"] = pex_meta["pex_mode"]
                    pex_result["coupling"] = pex_meta["coupling"]
                else:
                    if pex_meta.get("ground") is not None:
                        pex_result["ground"] = pex_meta["ground"]
                    if pex_meta.get("ground_export") is not None:
                        pex_result["ground_export"] = pex_meta["ground_export"]
            steps.extend(s_steps)
            if isinstance(pex_result, dict) and pex_result.get("reference_net") is not None and pex_result.get("warnings"):
                steps.append(
                    {
                        "step": "pex_reference_net_warning",
                        "returncode": 0,
                        "reference_net": pex_result["reference_net"],
                        "warnings": list(pex_result["warnings"]),
                    }
                )
            check_statuses.append(s_status)
            if s_status == "failed":
                failed = True
        else:
            handoff = run_dir / f"{backend}-pex-handoff.json"
            if backend == "seancer":
                job_kind = str(pex_cfg.get("job_type") or "layout.calibre-pex@1")
                is_pa_verify_pex = _is_seancer_pa_verify_kind(job_kind)
                if pex_netlist_path is not None:
                    pex_sch_input = str(pex_netlist_path)
                elif is_pa_verify_pex:
                    pex_sch_input = f"<assembled.{lvs_ext}>" if (args.dry_run and args.ckt) else None
                else:
                    pex_sch_input = f"<assembled.{lvs_ext}>"
                pex_inputs, pex_sets, pex_meta = _build_seancer_pex_spec(
                    job_kind=job_kind,
                    pex_cfg=pex_cfg,
                    project=project,
                    pdk_dir=pdk_dir,
                    layout_input=layout_input,
                    schematic_input=pex_sch_input,
                    top=args.top,
                    subckt_name=subckt_name,
                    cli_extract=args.extract,
                    cli_pex_mode=args.pex_mode,
                    cli_no_coupling=bool(args.pex_no_coupling),
                    no_server_device_map=no_server_device_map,
                    cli_pex_ground=getattr(args, "pex_ground", None),
                    cli_pex_ground_export=getattr(args, "pex_ground_export", None),
                )
                handoff_mode = pex_meta["sched_mode"]
                pex_extract = pex_meta["extract"]
            else:
                job_kind = ""
                is_pa_verify_pex = False
                pex_inputs = []
                pex_sets = []
                pex_meta = {
                    "sched_mode": None,
                    "pex_mode": None,
                    "coupling": None,
                    "extract": None,
                    "ground": None,
                    "ground_export": None,
                }
                handoff_mode = str(args.pex_mode or pex_cfg.get("mode") or "rc").strip().lower()
                pex_extract = _resolve_calibre_pex_extract(pdk_dir, pex_cfg, args.extract, args.pex_mode)

            pex_handoff_doc: dict[str, Any] = {
                "backend": backend,
                "handoff_status": "created",
                "job_status": "not_run",
                "signoff": signoff_mode,
                "reference_origin": (
                    "sealed_circuit_signoff"
                    if signoff_ctx is not None
                    else (
                        "direct_schematic_exploratory"
                        if args.schematic
                        else ("assembled_circuit_exploratory" if args.ckt else "none")
                    )
                ),
                "config": pex_cfg,
                "gds": str(gds_path) if gds_path is not None else None,
                "layout_ref": layout_ref,
                "gds_sha256": gds_sha256_initial,
                "schematic": str(pex_netlist_path) if pex_netlist_path else None,
                "cdl_sha256": cdl_sha256,
                "lvs_format": lvs_format,
                "device_map": device_map_info,
                "no_server_device_map": no_server_device_map,
                "top": args.top,
                "subckt": subckt_name,
                "mode": handoff_mode,
                "extract": pex_extract,
                "out": str(pex_out),
            }
            pex_result = {
                "status": "dry_run" if args.dry_run else "handoff",
                "ok": False,
                "backend": backend,
                "lvs_format": lvs_format,
                "device_map": device_map_info,
                "mode": handoff_mode,
                "extract": pex_extract,
                "handoff": str(handoff),
            }
            if backend == "seancer":
                pex_handoff_doc["job_kind"] = job_kind
                pex_handoff_doc["inputs"] = [{"name": k, "value": v} for k, v in pex_inputs]
                pex_handoff_doc["sets"] = [{"name": k, "value": v} for k, v in pex_sets]
                pex_result["job_kind"] = job_kind
                pex_result["inputs"] = pex_handoff_doc["inputs"]
                pex_result["sets"] = pex_handoff_doc["sets"]
                if is_pa_verify_pex:
                    pex_handoff_doc["pex_mode"] = pex_meta["pex_mode"]
                    pex_handoff_doc["coupling"] = pex_meta["coupling"]
                    pex_result["pex_mode"] = pex_meta["pex_mode"]
                    pex_result["coupling"] = pex_meta["coupling"]
                else:
                    if pex_meta.get("ground") is not None:
                        pex_handoff_doc["ground"] = pex_meta["ground"]
                        pex_result["ground"] = pex_meta["ground"]
                    if pex_meta.get("ground_export") is not None:
                        pex_handoff_doc["ground_export"] = pex_meta["ground_export"]
                        pex_result["ground_export"] = pex_meta["ground_export"]
            if not args.dry_run:
                handoff.write_text(
                    json.dumps(pex_handoff_doc, indent=2) + "\n",
                    encoding="utf-8",
                )
            steps.append({"step": f"pex_{backend}_handoff", "returncode": 0, "handoff": str(handoff)})
            check_statuses.append("dry_run" if args.dry_run else "handoff")
        pex_stage_status = check_statuses[-1] if check_statuses else None

    # Attach separated handoff_status / job_status / lvs_verdict fields per stage and top-level
    drc_backend = str((exe.get("drc") or {}).get("backend") or "pa-verify")
    lvs_backend = str(lvs_cfg.get("backend") or "pa-verify")
    pex_backend = str(pex_cfg.get("backend") or "pa-verify")
    drc_st_fields = _classify_stage_statuses(
        drc_result, drc_stage_status, backend=drc_backend, submitted=bool(args.submit), dry_run=bool(args.dry_run)
    )
    lvs_st_fields = _classify_stage_statuses(
        lvs_result,
        lvs_stage_status,
        backend=lvs_backend,
        submitted=bool(args.submit),
        dry_run=bool(args.dry_run),
        is_lvs=True,
    )
    pex_st_fields = _classify_stage_statuses(
        pex_result, pex_stage_status, backend=pex_backend, submitted=bool(args.submit), dry_run=bool(args.dry_run)
    )
    if isinstance(drc_result, dict):
        drc_result.update(drc_st_fields)
    if isinstance(lvs_result, dict):
        lvs_result.update(lvs_st_fields)
    if isinstance(pex_result, dict):
        pex_result.update(pex_st_fields)

    active_stage_fields = [
        f
        for st_val, f in (
            (drc_stage_status, drc_st_fields),
            (lvs_stage_status, lvs_st_fields),
            (pex_stage_status, pex_st_fields),
        )
        if st_val is not None
    ]
    h_vals = [f["handoff_status"] for f in active_stage_fields]
    j_vals = [f["job_status"] for f in active_stage_fields]
    if "submitted" in h_vals:
        overall_handoff_status = "submitted"
    elif "created" in h_vals:
        overall_handoff_status = "created"
    elif "local" in h_vals:
        overall_handoff_status = "local"
    else:
        overall_handoff_status = "not_run"

    if "failed" in j_vals:
        overall_job_status = "failed"
    elif "queued_or_running" in j_vals:
        overall_job_status = "queued_or_running"
    elif "succeeded" in j_vals:
        overall_job_status = "succeeded"
    else:
        overall_job_status = "not_run"

    overall_lvs_verdict = lvs_st_fields["lvs_verdict"]

    if signoff_ctx is not None:
        reference_origin = "sealed_circuit_signoff"
    elif args.schematic:
        reference_origin = "direct_schematic_exploratory"
    elif args.ckt:
        reference_origin = "assembled_circuit_exploratory"
    else:
        reference_origin = "none"

    provenance: dict[str, Any] = {
        "signoff": signoff_mode,
        "reference_origin": reference_origin,
        "circuit": signoff_ctx["circuit"] if signoff_ctx is not None else args.ckt,
        "layout": signoff_ctx["layout"] if signoff_ctx is not None else getattr(args, "lay", None),
        "interface": signoff_ctx["interface"] if signoff_ctx is not None else None,
        "top": signoff_ctx["top"] if signoff_ctx is not None else args.top,
        "subckt": subckt_name,
        "source_cell": signoff_ctx["source_cell"] if signoff_ctx is not None else None,
        "logical_root_id": signoff_ctx["logical_root_id"] if signoff_ctx is not None else None,
        "gen_id": signoff_ctx["gen_id"] if signoff_ctx is not None else None,
        "gds": str(gds_path) if gds_path is not None else None,
        "layout_ref": layout_ref,
        "gds_sha256": gds_sha256_initial,
        "pdk_pack_kind": pdk_pack_kind,
        "no_server_device_map": no_server_device_map,
        "cdl": str(mapped_netlist_path) if mapped_netlist_path is not None else None,
        "cdl_sha256": cdl_sha256,
        "device_map": (
            {
                "path": device_map_info["device_map"],
                "sha256": device_map_info["device_map_sha256"],
                "schema": device_map_info.get("device_map_schema"),
            }
            if device_map_info is not None
            else None
        ),
        "converter_version": CONVERTER_VERSION,
    }
    if signoff_ctx is not None:
        provenance["build_check_report"] = signoff_ctx["build_check_report"]
        provenance["replay_check_report"] = signoff_ctx["replay_check_report"]
        provenance["build_check"] = signoff_ctx["build_check"]
        provenance["replay_check"] = signoff_ctx["replay_check"]

    if failed or "failed" in check_statuses:
        status = "failed"
    elif args.dry_run:
        status = "dry_run"
    elif "unchecked" in check_statuses:
        status = "unchecked"
    elif "handoff" in check_statuses:
        status = "handoff"
    elif check_statuses and all(s == "verified" for s in check_statuses):
        status = "verified"
    else:
        status = "failed"

    verified = status == "verified"
    ok = status in ("verified", "dry_run")
    summary = {
        "schema": "plain-analog-verify-summary/1",
        "stage": "verify",
        "status": status,
        "handoff_status": overall_handoff_status,
        "job_status": overall_job_status,
        "lvs_verdict": overall_lvs_verdict,
        "verified": verified,
        "ok": ok,
        "dry_run": args.dry_run,
        "run_dir": str(run_dir),
        "provenance": provenance,
        "drc": drc_result,
        "lvs": lvs_result,
        "pex": pex_result,
        "steps": steps,
    }
    if continue_on_drc_fail:
        summary["continue_on_drc_fail"] = True
    if layout_ref:
        summary["layout_ref"] = layout_ref
    if isinstance(pex_result, dict):
        if pex_result.get("pex_ref"):
            summary["pex_ref"] = pex_result["pex_ref"]
        if "pex_server_only" in pex_result:
            summary["pex_server_only"] = pex_result["pex_server_only"]
        if pex_result.get("pex_archive_sha256"):
            summary["pex_archive_sha256"] = pex_result["pex_archive_sha256"]
        if pex_result.get("pex_summary") is not None:
            summary["pex_summary"] = pex_result["pex_summary"]
        if pex_result.get("pex_summary_path"):
            summary["pex_summary_path"] = pex_result["pex_summary_path"]
        if pex_result.get("pex_sp"):
            summary["pex_sp"] = pex_result["pex_sp"]
        if pex_result.get("reference_net") is not None:
            summary["reference_net"] = pex_result["reference_net"]
    verify_warnings: list[str] = []
    for stage_res in (drc_result, lvs_result, pex_result):
        if isinstance(stage_res, dict):
            for w in stage_res.get("warnings") or []:
                ws = str(w).strip()
                if ws and ws not in verify_warnings:
                    verify_warnings.append(ws)
    if verify_warnings:
        summary["warnings"] = verify_warnings
    for fname in ("verify-summary.json", "summary.json"):
        (run_dir / fname).write_text(
            json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PlainAnalog thin execution runner.")
    parser.add_argument(
        "--root",
        default=str(Path(__file__).resolve().parent.parent),
        help="Repository root containing project.yaml.",
    )
    parser.add_argument("--prefix", default=None, help="PlainAnalog toolchain prefix (contains bin/ and pdks/).")
    parser.add_argument("--toa", default=None, help="Explicit path to toa binary.")
    parser.add_argument("--laylark", default=None, help="Explicit path to laylark binary.")
    parser.add_argument(
        "--pdk",
        "--pdk-path",
        dest="pdk_path",
        default=None,
        help="Override PDK pack directory (highest priority over private/project PDK resolution).",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")

    sub = parser.add_subparsers(dest="subcmd", required=True)

    p_sim = sub.add_parser("sim", help="Assemble and run a TOA tpl simulation.")
    p_sim.add_argument("--tpl", default=None, help="TOA tpl object or draft name (required unless --resume is set).")
    p_sim.add_argument(
        "--resume",
        default=None,
        help="Resume an existing Seancer simulation from a handle/task_id or prior run directory (reads evidence-summary.json).",
    )
    p_sim.add_argument(
        "--strict-sim-exit",
        action="store_true",
        help="Require clean exit_code=0 / raw_exit_code=0 on Seancer sim (reject even waveform-verified Spectre teardown SIGSEGV recovery).",
    )
    p_sim.add_argument("--test", default=None, help="Specific test name inside tpl.")
    p_sim.add_argument("--lib", default=None, help="TOA library directory (default: paths.toa_lib).")
    p_sim.add_argument("--run-id", default=None, help="Unique run ID under runs/.")
    p_sim.add_argument("--official", action="store_true", help="Freeze drafts into kind=run (-k).")
    p_sim.add_argument(
        "--lang-switch",
        action="store_true",
        help="Force --lang-switch on toa tpl assemble (auto-enabled for Spectre/mixed-dialect testbenches).",
    )
    p_sim.add_argument(
        "--submit",
        action="store_true",
        help="Opt-in live remote submission when backend is seancer (default emits safe handoff JSON and exits 2).",
    )
    p_sim.add_argument(
        "--wait",
        default=None,
        help="Wait budget passed to `seancer run --wait` when --submit is set (e.g. 30s, 10m, inf, 0).",
    )
    p_sim.add_argument(
        "--fetch",
        choices=("none", "auto", "all"),
        default="auto",
        help="Result fetch policy for `seancer result --fetch` after terminal success (default: auto).",
    )
    p_sim.add_argument(
        "--min-budget-cpu-min",
        type=float,
        default=None,
        help="Minimum Seancer compute balance (cpu-min) required before --submit.",
    )
    p_sim.add_argument(
        "--skip-usage-check",
        action="store_true",
        help="Skip pre-flight `seancer usage` quota check before --submit.",
    )
    p_sim.add_argument(
        "--cleanup-raw",
        action="store_true",
        help="Remove downloaded *.tar.gz raw waveform archives after analyze.py succeeds.",
    )
    p_sim.add_argument(
        "--pex-ref",
        default=None,
        help="Remote Seancer server_only pex_archive ref (<server>:<kind>/<task_id>/pex.tar.gz) for post-layout sim.spectre@1.",
    )
    p_sim.add_argument(
        "--pex-run",
        default=None,
        help="Prior verify run directory (summary.json / verify-summary.json) to auto-discover pex_ref for post-layout sim.",
    )
    p_sim.add_argument(
        "--pex-top",
        default=None,
        help="Optional subcircuit name inside pex_archive forwarded as --set pex_top=<subckt>.",
    )
    p_sim.add_argument(
        "--pex-include",
        choices=("auto", "manual"),
        default=None,
        help="Optional PEX include mode forwarded as --set pex_include=auto|manual.",
    )
    p_sim.add_argument(
        "--allow-analyze",
        action="store_true",
        help="Explicit opt-in to execute tbn analysis.entry after human review.",
    )
    p_sim.add_argument("--dry-run", action="store_true", help="Preview assembly without running simulator.")
    p_sim.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output.")

    p_lay = sub.add_parser("layout", help="Assemble and run Laylark full check/build/assert.")
    p_lay.add_argument("--lay", required=True, help="TOA lay object or draft name.")
    p_lay.add_argument("--entry", default="main.lyk:main", help="Laylark entry FILE:FUNC.")
    p_lay.add_argument("--ckt", default=None, help="Optional TOA ckt object bound to logical netlist 'sch'.")
    p_lay.add_argument("--lib", default=None, help="TOA library directory.")
    p_lay.add_argument("--mount", action="append", default=[], help="Extra slot mount SLOT=DIR.")
    p_lay.add_argument("--run-id", default=None, help="Unique run ID under runs/.")
    p_lay.add_argument(
        "--backend",
        choices=("local", "seancer"),
        default=None,
        help="Layout execution backend: local or seancer (default: execution.layout.backend or local).",
    )
    p_lay.add_argument("--top-cell", default=None, help="Optional top cell name passed as --set top_cell=... for remote layout.laylark-build@1.")
    p_lay.add_argument("--render", action="store_true", help="Also render preview.png with laylark render (or remote render=true).")
    p_lay.add_argument(
        "--render-theme",
        choices=("dark", "light"),
        default="light",
        help="Preview render theme (default: light).",
    )
    p_lay.add_argument("--styles", default=None, help="Optional custom Laylark styles JSON for --render.")
    p_lay.add_argument(
        "--production",
        action="store_true",
        help="Force Laylark --production (or remote production=true on seancer; never applied to local stub PDK check).",
    )
    p_lay.add_argument(
        "--max-check-work",
        type=int,
        default=None,
        help="Optional Laylark assertion work budget forwarded as --max-check-work <N> (overrides execution.layout.max_check_work).",
    )
    p_lay.add_argument(
        "--max-occurrences",
        type=int,
        default=None,
        help="Optional Laylark occurrence limit forwarded as --set max_occurrences=<N> to layout.laylark-build@1.",
    )
    p_lay.add_argument(
        "--submit",
        action="store_true",
        help="Opt-in live remote submission when layout backend is seancer (default emits safe handoff JSON and exits 2).",
    )
    p_lay.add_argument(
        "--wait",
        default=None,
        help="Wait budget passed to `seancer run --wait` when --submit is set (e.g. 30s, 10m, inf, 0).",
    )
    p_lay.add_argument(
        "--fetch",
        choices=("none", "auto", "all"),
        default="auto",
        help="Result fetch policy for `seancer result --fetch` after terminal success (default: auto).",
    )
    p_lay.add_argument(
        "--min-budget-cpu-min",
        type=float,
        default=None,
        help="Minimum Seancer compute balance (cpu-min) required before --submit.",
    )
    p_lay.add_argument(
        "--skip-usage-check",
        action="store_true",
        help="Skip pre-flight `seancer usage` quota check before --submit.",
    )
    p_lay.add_argument("--dry-run", action="store_true", help="Preview assembly and commands only.")
    p_lay.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output.")

    p_ver = sub.add_parser("verify", help="Run read-only DRC, LVS, and/or 2.5D PEX via pa-verify or configured backend.")
    p_ver.add_argument(
        "--kind",
        choices=("drc", "lvs", "both", "pex", "all"),
        default="both",
        help="Verification stages: drc, lvs, both (drc+lvs), pex (2.5D RC extraction), or all (drc+lvs+pex).",
    )
    p_ver.add_argument(
        "--gds",
        default=None,
        help="Path to local built layout GDS (omit when using --layout-ref or remote --lay-run with backend=seancer).",
    )
    p_ver.add_argument(
        "--layout-ref",
        default=None,
        help="Remote Seancer server_only layout ref (<server>:<kind>/<task_id>/layout.gds) for remote Seancer DRC/LVS/PEX without local GDS.",
    )
    p_ver.add_argument(
        "--no-server-device-map",
        action="store_true",
        help="Disable server-side device_map.json translation on Seancer Calibre LVS/PEX (--set device_map=false).",
    )
    p_ver.add_argument("--ckt", default=None, help="TOA ckt object for LVS schematic assembly.")
    p_ver.add_argument(
        "--lay",
        "--layout",
        dest="lay",
        default=None,
        help="Sealed TOA lay_<40-hex> object for --signoff selected-root provenance verification.",
    )
    p_ver.add_argument("--schematic", default=None, help="Direct SPICE netlist path for LVS (exploratory only; rejected by --signoff).")
    p_ver.add_argument(
        "--signoff",
        action="store_true",
        help="Strict signoff provenance mode: requires sealed --lay + --ckt + --gds + --top + checked build & offline replay evidence; rejects direct --schematic.",
    )
    p_ver.add_argument(
        "--build-dir",
        default=None,
        help="Laylark checked build output directory (default: parent directory of --gds).",
    )
    p_ver.add_argument(
        "--replay-evidence",
        "--replay-report",
        dest="replay_evidence",
        default=None,
        help="Offline `laylark assert --check-level full --out` report JSON (auto-discovered near --build-dir if omitted).",
    )
    p_ver.add_argument(
        "--lay-run",
        default=None,
        help="Prior layout run directory: auto-discovers remote layout_ref when --gds is omitted, or cross-checks toa-run.json in --signoff.",
    )
    p_ver.add_argument("--lib", default=None, help="TOA library directory.")
    p_ver.add_argument("--top", default=None, help="Top cell name for DRC/LVS.")
    p_ver.add_argument("--subckt", default=None, help="Reference SPICE subckt name for LVS.")
    p_ver.add_argument(
        "--lvs-format",
        choices=("spice", "cdl"),
        default=None,
        help="Assembled LVS schematic format (default: execution.lvs.format or spice).",
    )
    p_ver.add_argument(
        "--device-map",
        default=None,
        help="Optional declarative JSON mapping macro subcircuit calls (X...) to LVS primitives (M...).",
    )
    p_ver.add_argument(
        "--pex-out",
        default=None,
        help="Output post-layout SPICE file path for PEX (default: runs/<id>/pex/<top>_pex.sp).",
    )
    p_ver.add_argument(
        "--pex-mode",
        choices=("c", "rc", "rcc"),
        default=None,
        help="PEX extraction mode: c|rc for pa-verify pex / layout.pa-verify-pex@1, or rcc|rc|c for layout.calibre-pex@1 (overrides config).",
    )
    p_ver.add_argument(
        "--pex-no-coupling",
        action="store_true",
        help="Extract grounded capacitance only (--no-coupling in pa-verify pex; --set coupling=false in layout.pa-verify-pex@1).",
    )
    p_ver.add_argument(
        "--pex-stack",
        default=None,
        help="Optional explicit path to plain-analog-pex-stack/1 JSON file for pa-verify pex.",
    )
    p_ver.add_argument(
        "--extract",
        choices=("rcc", "rc", "c", "r"),
        default=None,
        help="Extraction mode for remote Calibre PEX (rcc|rc|c|r); overrides execution.pex.extract and calibre.json.",
    )
    p_ver.add_argument(
        "--pex-ground",
        default=None,
        help="Reference ground net name or '0' for remote layout.calibre-pex@1 (--set ground=<val>; overrides execution.pex.ground). Not supported on pa-verify (use --pex-stack to override substrate_net).",
    )
    p_ver.add_argument(
        "--pex-ground-export",
        choices=("none", "global"),
        default=None,
        help="Ground export policy for remote layout.calibre-pex@1 (--set ground_export=none|global; overrides execution.pex.ground_export). Omitted by default.",
    )
    p_ver.add_argument(
        "--submit",
        action="store_true",
        help="Opt-in live remote submission when backend is seancer (default emits safe handoff JSON and exits 2).",
    )
    p_ver.add_argument(
        "--wait",
        default=None,
        help="Wait budget passed to `seancer run --wait` when --submit is set (e.g. 30s, 10m, inf, 0).",
    )
    p_ver.add_argument(
        "--fetch",
        choices=("none", "auto", "all"),
        default="auto",
        help="Result fetch policy for `seancer result --fetch` after terminal success (default: auto).",
    )
    p_ver.add_argument(
        "--min-budget-cpu-min",
        type=float,
        default=None,
        help="Minimum Seancer compute balance (cpu-min) required before --submit.",
    )
    p_ver.add_argument(
        "--skip-usage-check",
        action="store_true",
        help="Skip pre-flight `seancer usage` quota check before --submit.",
    )
    p_ver.add_argument(
        "--continue-on-drc-fail",
        action="store_true",
        help="Proceed to LVS and PEX even if DRC fails (overall summary still preserves DRC failure).",
    )
    p_ver.add_argument("--run-id", default=None, help="Unique run ID under runs/.")
    p_ver.add_argument("--dry-run", action="store_true", help="Preview commands without running engines.")
    p_ver.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output.")

    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        project = load_project(root)
        prefix = resolve_prefix(project, args.prefix)
        if args.subcmd == "sim":
            out = cmd_sim(args, root, project, prefix)
        elif args.subcmd == "layout":
            out = cmd_layout(args, root, project, prefix)
        else:
            out = cmd_verify(args, root, project, prefix)
    except Exception as exc:
        err_obj = {"ok": False, "error": str(exc)}
        if args.json:
            print(json.dumps(err_obj, indent=2))
        else:
            print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    status = out.get("status") or ("verified" if out.get("ok") else "failed")
    label_map = {
        "verified": "PASS",
        "dry_run": "DRY-RUN",
        "handoff": "HANDOFF (not verified - remote execution required)",
        "unchecked": "UNCHECKED (raw report written; structured verdict not verified)",
        "failed": "FAIL",
    }
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"PlainAnalog flow ({args.subcmd}): {label_map.get(status, status.upper())}")
        print(f"  Run dir: {out.get('run_dir')}")
        for st in out.get("steps", []):
            print(f"  - {st['step']}: rc={st['returncode']}")
        if out.get("analysis_skipped"):
            print(f"  [note] {out['analysis_skipped']}")
        for warn in out.get("warnings") or []:
            print(f"  [warning] {warn}")
        if out.get("error"):
            print(f"  [ERROR] {out['error']}")
    if status in ("verified", "dry_run"):
        return 0
    if status in ("handoff", "unchecked"):
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
