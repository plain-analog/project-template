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
import json
import os
import re
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

# Reuse the stdlib YAML parser, prefix/PDK lookup, and tool discovery from check_project.py
sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_project import (  # noqa: E402
    find_tool,
    parse_simple_yaml,
    resolve_pdk_dir,
    resolve_prefix,
)

TOA_FILE_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}$")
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


def write_workspace_list(run_dir: Path, pdk_dir: Path | None) -> Path:
    """Create a run-local workspace.source.jsonl scanning frontend/models/** recursively."""
    ws_path = run_dir / "workspace.source.jsonl"
    lines = [json.dumps({"toa": "source/2"})]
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
            seen_names: set[str] = set()
            for _, _, mf in candidates:
                if mf.name in seen_names:
                    continue
                seen_names.add(mf.name)
                lines.append(
                    json.dumps({"file": mf.name, "path": mf.resolve().as_posix()})
                )
    ws_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return ws_path


def run_cmd(cmd: list[str], cwd: Path, dry_run: bool) -> dict[str, Any]:
    if dry_run:
        return {"cmd": cmd, "cwd": str(cwd), "dry_run": True, "returncode": 0, "stdout": "", "stderr": ""}
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=False)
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


def _apply_pdk_maturity_to_eval_config(eval_cfg: Path, pdk_maturity: str) -> None:
    """Declare maturity='placeholder' on the mounted @pdk root in eval-config.json."""
    if pdk_maturity != "placeholder" or not eval_cfg.is_file():
        return
    cfg = json.loads(eval_cfg.read_text(encoding="utf-8"))
    roots = cfg.get("roots")
    if not isinstance(roots, dict):
        return
    pdk_root_ids: set[str] = set()
    for root_spec in roots.values():
        if isinstance(root_spec, dict):
            mounts = root_spec.get("mounts")
            if isinstance(mounts, dict) and isinstance(mounts.get("pdk"), str):
                pdk_root_ids.add(mounts["pdk"])
    changed = False
    for rid in pdk_root_ids:
        target = roots.get(rid)
        if isinstance(target, dict) and target.get("maturity") != "placeholder":
            target["maturity"] = "placeholder"
            changed = True
    if changed:
        eval_cfg.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8", newline="\n")


def _snippet(text: str, limit: int = 2000) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    head = limit // 2
    tail = limit - head - 25
    return f"{cleaned[:head]}\n... [truncated] ...\n{cleaned[-tail:]}"


def resolve_laylark_pdk_root(pdk_dir: Path | None) -> Path | None:
    """Resolve @pdk Laylark root: pdk.json capabilities.layout.laylark_root -> backend/laylark/tech -> backend/laylark."""
    if not pdk_dir or not pdk_dir.is_dir():
        return None
    pdk_json = pdk_dir / "pdk.json"
    if pdk_json.is_file():
        try:
            meta = json.loads(pdk_json.read_text(encoding="utf-8"))
            rel = ((meta.get("capabilities") or {}).get("layout") or {}).get("laylark_root")
            if isinstance(rel, str) and rel.strip():
                cand = Path(rel.strip()).expanduser()
                if not cand.is_absolute():
                    cand = (pdk_dir / cand).resolve()
                if cand.is_dir():
                    return cand.resolve()
        except (json.JSONDecodeError, OSError):
            pass
    pdk_tech = pdk_dir / "backend" / "laylark" / "tech"
    if pdk_tech.is_dir():
        return pdk_tech.resolve()
    pdk_lyk = pdk_dir / "backend" / "laylark"
    if pdk_lyk.is_dir():
        return pdk_lyk.resolve()
    return None


def _needs_lang_switch(
    args: argparse.Namespace, lib_dir: Path, sim_cfg: dict[str, Any]
) -> bool:
    """Detect whether toa tpl assemble should pass --lang-switch for Spectre or mixed-dialect runs."""
    if getattr(args, "lang_switch", False):
        return True
    dialect = str(sim_cfg.get("dialect") or "").strip().lower()
    job_type = str(sim_cfg.get("job_type") or "").strip().lower()
    cmd_name = str(sim_cfg.get("command") or "").strip().lower()
    if dialect == "spectre" or "spectre" in job_type or "spectre" in cmd_name:
        return True

    tpl_yaml = lib_dir / str(args.tpl) / "tpl.yaml"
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
        if isinstance(tbn_name, str) and (lib_dir / tbn_name / "tbn.yaml").is_file():
            try:
                tbn_data = parse_simple_yaml((lib_dir / tbn_name / "tbn.yaml").read_text(encoding="utf-8"))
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
        if isinstance(dut_name, str) and (lib_dir / dut_name / "ckt.yaml").is_file():
            try:
                ckt_data = parse_simple_yaml((lib_dir / dut_name / "ckt.yaml").read_text(encoding="utf-8"))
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


def _load_device_map(map_path: Path) -> dict[str, dict[str, Any]]:
    raw = json.loads(map_path.read_text(encoding="utf-8"))
    entries = raw.get("mappings") if isinstance(raw, dict) else None
    if entries is None and isinstance(raw, dict):
        entries = raw.get("devices")
    if entries is None and isinstance(raw, dict):
        entries = {k: v for k, v in raw.items() if k != "schema"}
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
            }
        elif isinstance(spec, dict):
            lvs_dev = str(spec.get("lvs_device") or spec.get("to") or spec.get("device") or "").strip()
            if not lvs_dev:
                raise ValueError(f"device_map entry '{mk}' missing 'lvs_device'")
            norm = {
                "prefix": str(spec.get("prefix") or "M").strip(),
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
            }
        else:
            continue
        normalized[mk.lower()] = norm
    return normalized


def _apply_lvs_device_map(
    netlist_path: Path, map_path: Path, out_path: Path
) -> dict[str, Any]:
    """Translate subcircuit macro calls (X... <model>) into LVS primitives without mutating source."""
    mappings = _load_device_map(map_path)
    raw_lines = netlist_path.read_text(encoding="utf-8", errors="replace").splitlines()

    # Join SPICE/CDL '+' continuation lines into logical lines while preserving comments/directives
    logical_lines: list[str] = []
    for line in raw_lines:
        stripped = line.lstrip()
        if stripped.startswith("+") and logical_lines and not logical_lines[-1].lstrip().startswith("*"):
            logical_lines[-1] = logical_lines[-1].rstrip() + " " + stripped[1:].strip()
        else:
            logical_lines.append(line)

    # Track existing instance names per subckt scope to avoid naming collisions on rewrite
    out_lines: list[str] = []
    rewritten_total = 0
    by_model: dict[str, int] = {}
    used_names: set[str] = set()

    for line in logical_lines:
        stripped = line.strip()
        low = stripped.lower()
        if low.startswith(".subckt") or low.startswith(".ends"):
            used_names = set()
            out_lines.append(line)
            continue
        if not stripped or stripped.startswith("*") or stripped.startswith("."):
            out_lines.append(line)
            continue

        tokens = stripped.split()
        inst = tokens[0]
        if not inst.lower().startswith("x") or len(tokens) < 3:
            used_names.add(inst.lower())
            out_lines.append(line)
            continue

        # Parse terminals, model name, and key=val parameters (supports CDL '/' delimiter)
        rest = tokens[1:]
        pins: list[str] = []
        model_name: str | None = None
        param_tokens: list[str] = []
        if "/" in rest:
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

        spec = mappings.get(model_name.lower()) if model_name else None
        if not spec:
            used_names.add(inst.lower())
            out_lines.append(line)
            continue

        expected_terms = spec.get("terminals")
        if expected_terms is not None and len(pins) != int(expected_terms):
            raise ValueError(
                f"Device map mismatch for {inst} ({model_name}): expected {expected_terms} terminals, found {len(pins)}"
            )

        prefix = spec["prefix"]
        tail = inst[1:]
        if tail.lower().startswith(prefix.lower()) and len(tail) > len(prefix):
            preferred = prefix + tail[len(prefix) :]
        else:
            preferred = prefix + tail
        new_inst = preferred if preferred.lower() not in used_names else f"{prefix}{tail}"
        used_names.add(new_inst.lower())

        new_params: list[str] = []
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
                new_params.append(f"{rename_params[norm_k]}={raw_v}")
            else:
                new_params.append(f"{raw_k.lstrip('$')}={raw_v}")
        for ak, av in spec["append_params"].items():
            new_params.append(f"{ak}={av}")

        rebuilt = " ".join([new_inst, *pins, spec["lvs_device"], *new_params])
        out_lines.append(rebuilt)
        rewritten_total += 1
        assert model_name is not None
        by_model[model_name] = by_model.get(model_name, 0) + 1

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8", newline="\n")
    return {
        "device_map": str(map_path),
        "output": str(out_path),
        "rewritten_instances": rewritten_total,
        "by_model": by_model,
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
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """Submit a live seancer job (opt-in --submit) and classify into the 5-state contract."""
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
    sub_steps: list[dict[str, Any]] = [
        {"step": f"{step_prefix}_seancer_run", "returncode": res["returncode"], "cmd": cmd}
    ]
    if dry_run:
        return (
            "dry_run",
            {"status": "dry_run", "ok": True, "backend": "seancer", "job_kind": job_kind, "cmd": cmd},
            sub_steps,
        )

    payload = _parse_json_maybe(res["stdout"])
    task_obj = payload.get("task") if isinstance(payload, dict) and isinstance(payload.get("task"), dict) else {}
    res_obj = payload.get("result") if isinstance(payload, dict) and isinstance(payload.get("result"), dict) else {}
    handle = (
        (payload.get("handle") if isinstance(payload, dict) else None)
        or task_obj.get("handle")
    )
    state = (
        (payload.get("state") if isinstance(payload, dict) else None)
        or task_obj.get("state")
    )
    verdict = (
        (payload.get("verdict") if isinstance(payload, dict) else None)
        or res_obj.get("verdict")
    )
    summary_obj = (
        (payload.get("summary") if isinstance(payload, dict) else None)
        or res_obj.get("summary")
    )
    outputs_obj = (
        (payload.get("outputs") if isinstance(payload, dict) else None)
        or res_obj.get("outputs")
    )

    info: dict[str, Any] = {
        "backend": "seancer",
        "job_kind": job_kind,
        "handle": handle,
        "state": state,
        "verdict": verdict,
        "summary": summary_obj,
        "outputs": outputs_obj,
        "returncode": res["returncode"],
    }

    if res["returncode"] == 4:
        info["status"] = "handoff"
        info["ok"] = False
        info["note"] = "Remote seancer job is still queued/running; resume with `seancer wait <handle>`."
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
        if isinstance(f_payload, dict):
            if f_payload.get("summary") is not None:
                info["summary"] = f_payload.get("summary")
            if f_payload.get("outputs") is not None:
                info["outputs"] = f_payload.get("outputs")
        raw_tar = fetch_dir / "raw.tar.gz"
        if raw_tar.is_file():
            info["extracted_raw"] = _safe_extract_tar_gz(raw_tar, fetch_dir)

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


def cmd_sim(args: argparse.Namespace, root: Path, project: dict[str, Any], prefix: str | None) -> dict[str, Any]:
    toa_bin = find_tool("toa", args.toa, prefix)
    if not toa_bin:
        raise RuntimeError("toa binary not found; install plain-analog/tools or pass --toa / --prefix.")

    lib_dir = (root / (args.lib or (project.get("paths") or {}).get("toa_lib") or "toa-lib")).resolve()
    pdk_dir = resolve_pdk_dir(root, project, args.pdk_path, prefix)
    run_dir = make_run_dir(root, project, "sim", args.run_id)
    ws_path = write_workspace_list(run_dir, pdk_dir)
    sim_dir = run_dir / "assemble"

    assemble_cmd = [
        toa_bin,
        "-C",
        str(lib_dir),
        "-w",
        str(ws_path),
        "--offline",
        "tpl",
        "assemble",
        args.tpl,
        "-o",
        str(sim_dir),
        "--json",
    ]
    sim_cfg = (project.get("execution") or {}).get("simulator") or {}
    use_lang_switch = _needs_lang_switch(args, lib_dir, sim_cfg)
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
        return {
            "schema": "plain-analog-evidence-summary/1",
            "stage": "sim",
            "status": "failed",
            "verified": False,
            "ok": False,
            "run_dir": str(run_dir),
            "steps": steps,
            "error": asm["stdout"] or asm["stderr"],
        }

    backend = sim_cfg.get("backend", "ngspice")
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
        "run_dir": str(run_dir),
        "steps": steps,
        "metrics": None,
    }

    if args.dry_run:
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
        res = run_cmd(sim_cmd, cwd=sim_dir, dry_run=False)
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
        remote_pdk = str(sim_cfg.get("pdk") or (project.get("pdk") or {}).get("id") or "").strip()
        sets: list[tuple[str, str]] = []
        if top_netlist:
            sets.append(("entry", str(top_netlist)))
        if remote_pdk:
            sets.append(("pdk", remote_pdk))
        extra_params = sim_cfg.get("params") if isinstance(sim_cfg.get("params"), dict) else {}
        cond = run_spec.get("conditions") or {}
        models = cond.get("models") or []
        if models and isinstance(models[0], dict) and models[0].get("section") and "corner" not in extra_params:
            sets.append(("corner", str(models[0]["section"])))
        opts = cond.get("options") or {}
        if "temp" in opts and "temp" not in extra_params:
            sets.append(("temp", str(opts["temp"])))
        for k, v in extra_params.items():
            sets.append((str(k), str(v)))
        s_status, s_info, s_steps = _submit_seancer_job(
            seancer_bin=seancer_bin,
            job_kind=job_kind,
            inputs=[("netlist", str(sim_dir))],
            sets=sets,
            run_id=run_dir.name,
            cfg=sim_cfg,
            wait=args.wait,
            fetch_mode=args.fetch,
            fetch_dir=results_dir,
            cwd=run_dir,
            dry_run=False,
            step_prefix="sim",
        )
        steps.extend(s_steps)
        summary["remote"] = s_info
        summary["status"] = s_status
        summary["verified"] = s_status == "verified"
        summary["ok"] = s_status == "verified"
        if s_status == "failed" and s_info.get("error"):
            summary["error"] = str(s_info["error"])
    elif backend in ("seancer", "custom"):
        handoff_path = run_dir / f"{backend}-sim-handoff.json"
        handoff = {
            "backend": backend,
            "config": sim_cfg,
            "toa_run_json": str(run_json_path),
            "sim_dir": str(sim_dir),
            "top": top_netlist,
            "results_dir": str(results_dir),
        }
        handoff_path.write_text(json.dumps(handoff, indent=2) + "\n", encoding="utf-8")
        steps.append({"step": f"{backend}_handoff", "returncode": 0, "handoff": str(handoff_path)})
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
            an_cmd = [sys.executable, str(analysis_entry), str(results_dir), str(out_dir)]
            an_res = run_cmd(an_cmd, cwd=sim_dir, dry_run=False)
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

    (run_dir / "evidence-summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return summary


def cmd_layout(args: argparse.Namespace, root: Path, project: dict[str, Any], prefix: str | None) -> dict[str, Any]:
    toa_bin = find_tool("toa", args.toa, prefix)
    laylark_bin = find_tool("laylark", args.laylark, prefix)
    if not toa_bin:
        raise RuntimeError("toa binary not found; pass --toa / --prefix or install plain-analog/tools.")
    if not laylark_bin and not args.dry_run:
        raise RuntimeError("laylark binary not found; pass --laylark / --prefix or install plain-analog/tools.")

    lib_dir = (root / (args.lib or (project.get("paths") or {}).get("toa_lib") or "toa-lib")).resolve()
    pdk_dir = resolve_pdk_dir(root, project, args.pdk_path, prefix)
    run_dir = make_run_dir(root, project, "layout", args.run_id)
    ws_path = write_workspace_list(run_dir, pdk_dir)
    asm_dir = run_dir / "assemble"
    # Keep Laylark --out-dir strictly disjoint from assemble/ and eval-config.json
    build_dir = run_dir / "out"

    asm_cmd = [
        toa_bin,
        "-C",
        str(lib_dir),
        "-w",
        str(ws_path),
        "--offline",
        "lay",
        "assemble",
        args.lay,
        "--entry",
        args.entry,
        "-o",
        str(asm_dir),
        "--json",
    ]
    if args.ckt:
        asm_cmd.extend(["--netlist", f"sch={args.ckt}"])

    mounts = list(args.mount or [])
    lay_yaml = lib_dir / args.lay / "lay.yaml"
    if (
        pdk_dir
        and not any(m.startswith("pdk=") for m in mounts)
        and lay_yaml.is_file()
        and re.search(r"\bpdk\s*:\s*external\b", lay_yaml.read_text(encoding="utf-8"))
    ):
        pdk_lyk = resolve_laylark_pdk_root(pdk_dir)
        if pdk_lyk is not None:
            mounts.append(f"pdk={pdk_lyk}")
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
            "status": "failed",
            "verified": False,
            "ok": False,
            "run_dir": str(run_dir),
            "steps": steps,
            "error": asm["stdout"] or asm["stderr"],
        }

    eval_cfg = asm_dir / "eval-config.json"
    pdk_maturity = resolve_pdk_maturity(project, pdk_dir)
    if not args.dry_run:
        _apply_pdk_maturity_to_eval_config(eval_cfg, pdk_maturity)
    use_production = bool(args.production) or (pdk_maturity == "release")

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
    assert_cmd = [
        ll,
        "assert",
        str(build_dir / "layout.gds"),
        str(build_dir / "check-evidence.json"),
        "--check-level",
        "full",
        "--fail-on",
        "violation,unchecked",
        "--json",
    ]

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
            "light",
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

    summary = {
        "schema": "plain-analog-layout-summary/1",
        "stage": "layout",
        "status": "dry_run" if args.dry_run else ("verified" if ok else "failed"),
        "verified": (not args.dry_run) and ok,
        "ok": ok,
        "dry_run": args.dry_run,
        "pdk_maturity": pdk_maturity,
        "production": use_production,
        "run_dir": str(run_dir),
        "gds": str(build_dir / "layout.gds"),
        "assert_report": assert_summary,
        "steps": steps,
    }
    if layout_error:
        summary["error"] = layout_error
    (run_dir / "layout-summary.json").write_text(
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


def cmd_verify(args: argparse.Namespace, root: Path, project: dict[str, Any], prefix: str | None) -> dict[str, Any]:
    pdk_dir = resolve_pdk_dir(root, project, args.pdk_path, prefix)
    run_dir = make_run_dir(root, project, "verify", args.run_id)
    exe = project.get("execution") or {}
    steps: list[dict[str, Any]] = []
    check_statuses: list[str] = []
    drc_result: Any = None
    lvs_result: Any = None
    pex_result: Any = None

    gds_path = Path(args.gds).resolve()
    if not gds_path.is_file() and not args.dry_run:
        raise FileNotFoundError(f"GDS file not found: {gds_path}")

    py_runner = _find_klayout_runner(pdk_dir)
    failed = False
    need_drc = args.kind in ("drc", "both", "all")
    need_lvs = args.kind in ("lvs", "both", "all")
    need_pex = args.kind in ("pex", "all")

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
                failed = True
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
                    failed = True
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
                    failed = True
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
                    failed = True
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
            seancer_bin = find_tool(str(drc_cfg.get("command") or "seancer"), None, prefix)
            if not seancer_bin:
                raise RuntimeError("seancer binary not found on PATH or --prefix / PLAIN_ANALOG_HOME.")
            job_kind = str(drc_cfg.get("job_type") or "layout.calibre-drc@1")
            remote_pdk = str(drc_cfg.get("pdk") or (project.get("pdk") or {}).get("id") or "").strip()
            sets: list[tuple[str, str]] = []
            if remote_pdk:
                sets.append(("pdk", remote_pdk))
            if drc_cfg.get("rule"):
                sets.append(("rule", str(drc_cfg["rule"])))
            if args.top:
                sets.append(("top", args.top))
            for k, v in (drc_cfg.get("params") or {}).items():
                sets.append((str(k), str(v)))
            drc_submit_cfg = dict(drc_cfg)
            drc_submit_cfg.setdefault("mode", "batch")
            s_status, drc_result, s_steps = _submit_seancer_job(
                seancer_bin=seancer_bin,
                job_kind=job_kind,
                inputs=[("layout", str(gds_path))],
                sets=sets,
                run_id=f"{run_dir.name}-drc",
                cfg=drc_submit_cfg,
                wait=args.wait,
                fetch_mode=args.fetch,
                fetch_dir=run_dir / "drc-out",
                cwd=run_dir,
                dry_run=args.dry_run,
                step_prefix="drc",
            )
            steps.extend(s_steps)
            check_statuses.append(s_status)
            if s_status == "failed":
                failed = True
        else:
            handoff = run_dir / f"{backend}-drc-handoff.json"
            if not args.dry_run:
                handoff.write_text(
                    json.dumps({"backend": backend, "config": drc_cfg, "gds": str(gds_path)}, indent=2) + "\n",
                    encoding="utf-8",
                )
            drc_result = {
                "status": "dry_run" if args.dry_run else "handoff",
                "ok": False,
                "backend": backend,
                "handoff": str(handoff),
            }
            steps.append({"step": f"drc_{backend}_handoff", "returncode": 0, "handoff": str(handoff)})
            check_statuses.append("dry_run" if args.dry_run else "handoff")

    # Assemble shared reference schematic once when LVS and/or PEX is requested
    lvs_cfg = exe.get("lvs") or {}
    lvs_format = str(args.lvs_format or lvs_cfg.get("format") or "spice").strip().lower()
    if lvs_format not in ("spice", "cdl"):
        raise ValueError(f"Unsupported LVS netlist format: {lvs_format!r} (expected 'spice' or 'cdl').")
    lvs_ext = "cdl" if lvs_format == "cdl" else "sp"
    base_netlist_path: Path | None = None
    subckt_name: str | None = args.subckt

    if not failed and (need_lvs or need_pex):
        if args.ckt:
            toa_bin = find_tool("toa", args.toa, prefix)
            if not toa_bin:
                raise RuntimeError("toa binary required to assemble --ckt for LVS/PEX.")
            lib_dir = (root / (args.lib or (project.get("paths") or {}).get("toa_lib") or "toa-lib")).resolve()
            ckt_out = run_dir / "lvs-ckt"
            asm_cmd = [
                toa_bin,
                "-C",
                str(lib_dir),
                "--offline",
                "--no-workspace",
                "ckt",
                "assemble",
                args.ckt,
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

    if not failed and need_lvs:
        backend = lvs_cfg.get("backend", "pa-verify")
        device_map_path = resolve_device_map(root, pdk_dir, lvs_cfg, args.device_map)
        device_map_info: dict[str, Any] | None = None
        netlist_path: Path | None = base_netlist_path

        if not failed and device_map_path and netlist_path and not args.dry_run:
            mapped_out = run_dir / "lvs-ckt" / f"lvs_mapped.{lvs_ext}"
            device_map_info = _apply_lvs_device_map(netlist_path, device_map_path, mapped_out)
            netlist_path = mapped_out
            steps.append(
                {
                    "step": "lvs_device_map",
                    "returncode": 0,
                    "device_map": str(device_map_path),
                    "rewritten_instances": device_map_info["rewritten_instances"],
                }
            )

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
                seancer_bin = find_tool(str(lvs_cfg.get("command") or "seancer"), None, prefix)
                if not seancer_bin:
                    raise RuntimeError("seancer binary not found on PATH or --prefix / PLAIN_ANALOG_HOME.")
                if not netlist_path and not args.dry_run:
                    raise RuntimeError("LVS requires --ckt or --schematic.")
                job_kind = str(lvs_cfg.get("job_type") or "layout.calibre-lvs@1")
                remote_pdk = str(lvs_cfg.get("pdk") or (project.get("pdk") or {}).get("id") or "").strip()
                sets = []
                if remote_pdk:
                    sets.append(("pdk", remote_pdk))
                if lvs_cfg.get("rule"):
                    sets.append(("rule", str(lvs_cfg["rule"])))
                if args.top:
                    sets.append(("top", args.top))
                if subckt_name and subckt_name != args.top:
                    sets.append(("subckt", subckt_name))
                for k, v in (lvs_cfg.get("params") or {}).items():
                    sets.append((str(k), str(v)))
                lvs_submit_cfg = dict(lvs_cfg)
                lvs_submit_cfg.setdefault("mode", "batch")
                s_status, lvs_result, s_steps = _submit_seancer_job(
                    seancer_bin=seancer_bin,
                    job_kind=job_kind,
                    inputs=[
                        ("layout", str(gds_path)),
                        ("schematic", str(netlist_path or f"<assembled.{lvs_ext}>")),
                    ],
                    sets=sets,
                    run_id=f"{run_dir.name}-lvs",
                    cfg=lvs_submit_cfg,
                    wait=args.wait,
                    fetch_mode=args.fetch,
                    fetch_dir=run_dir / "lvs-out",
                    cwd=run_dir,
                    dry_run=args.dry_run,
                    step_prefix="lvs",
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
                if not args.dry_run:
                    handoff.write_text(
                        json.dumps(
                            {
                                "backend": backend,
                                "config": lvs_cfg,
                                "gds": str(gds_path),
                                "schematic": str(netlist_path) if netlist_path else None,
                                "lvs_format": lvs_format,
                                "device_map": device_map_info,
                                "top": args.top,
                                "subckt": subckt_name,
                            },
                            indent=2,
                        )
                        + "\n",
                        encoding="utf-8",
                    )
                lvs_result = {
                    "status": "dry_run" if args.dry_run else "handoff",
                    "ok": False,
                    "backend": backend,
                    "lvs_format": lvs_format,
                    "device_map": device_map_info,
                    "handoff": str(handoff),
                }
                steps.append({"step": f"lvs_{backend}_handoff", "returncode": 0, "handoff": str(handoff)})
                check_statuses.append("dry_run" if args.dry_run else "handoff")

    if not failed and need_pex:
        pex_cfg = exe.get("pex") or {}
        backend = pex_cfg.get("backend", "pa-verify")
        pex_mode = str(args.pex_mode or pex_cfg.get("mode") or "rc").strip().lower()
        if pex_mode not in ("c", "rc"):
            raise ValueError(f"Unsupported PEX mode: {pex_mode!r} (expected 'c' or 'rc').")
        pex_stem = args.top or subckt_name or gds_path.stem
        pex_out = (
            Path(args.pex_out).expanduser().resolve()
            if args.pex_out
            else (run_dir / "pex" / f"{pex_stem}_pex.sp").resolve()
        )
        pex_stack = Path(args.pex_stack).expanduser().resolve() if args.pex_stack else None

        if backend == "pa-verify":
            pa_ver_bin = find_tool(str(pex_cfg.get("command") or "pa-verify"), None, prefix)
            st, pex_result, step = _run_pa_verify_pex(
                pa_ver_bin=pa_ver_bin,
                pdk_dir=pdk_dir,
                gds_path=gds_path,
                out_path=pex_out,
                schematic_path=base_netlist_path,
                top=args.top or subckt_name,
                mode=pex_mode,
                no_coupling=bool(args.pex_no_coupling),
                stack_path=pex_stack,
                flags=list(pex_cfg.get("flags") or []),
                run_dir=run_dir,
                dry_run=args.dry_run,
            )
            steps.append(step)
            check_statuses.append(st)
            if st == "failed":
                failed = True
        elif backend == "seancer" and args.submit:
            seancer_bin = find_tool(str(pex_cfg.get("command") or "seancer"), None, prefix)
            if not seancer_bin:
                raise RuntimeError("seancer binary not found on PATH or --prefix / PLAIN_ANALOG_HOME.")
            if not base_netlist_path and not args.dry_run:
                raise RuntimeError("Remote seancer PEX requires --ckt or --schematic.")
            job_kind = str(pex_cfg.get("job_type") or "layout.calibre-pex@1")
            remote_pdk = str(pex_cfg.get("pdk") or (project.get("pdk") or {}).get("id") or "").strip()
            sets = []
            if remote_pdk:
                sets.append(("pdk", remote_pdk))
            if pex_cfg.get("rule"):
                sets.append(("rule", str(pex_cfg["rule"])))
            if args.top:
                sets.append(("top", args.top))
            for k, v in (pex_cfg.get("params") or {}).items():
                sets.append((str(k), str(v)))
            pex_submit_cfg = dict(pex_cfg)
            pex_submit_cfg.setdefault("mode", "batch")
            s_status, pex_result, s_steps = _submit_seancer_job(
                seancer_bin=seancer_bin,
                job_kind=job_kind,
                inputs=[
                    ("layout", str(gds_path)),
                    ("schematic", str(base_netlist_path or f"<assembled.{lvs_ext}>")),
                ],
                sets=sets,
                run_id=f"{run_dir.name}-pex",
                cfg=pex_submit_cfg,
                wait=args.wait,
                fetch_mode=args.fetch,
                fetch_dir=run_dir / "pex-out",
                cwd=run_dir,
                dry_run=args.dry_run,
                step_prefix="pex",
            )
            steps.extend(s_steps)
            check_statuses.append(s_status)
            if s_status == "failed":
                failed = True
        else:
            handoff = run_dir / f"{backend}-pex-handoff.json"
            if not args.dry_run:
                handoff.write_text(
                    json.dumps(
                        {
                            "backend": backend,
                            "config": pex_cfg,
                            "gds": str(gds_path),
                            "schematic": str(base_netlist_path) if base_netlist_path else None,
                            "top": args.top,
                            "subckt": subckt_name,
                            "mode": pex_mode,
                            "out": str(pex_out),
                        },
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
            pex_result = {
                "status": "dry_run" if args.dry_run else "handoff",
                "ok": False,
                "backend": backend,
                "handoff": str(handoff),
            }
            steps.append({"step": f"pex_{backend}_handoff", "returncode": 0, "handoff": str(handoff)})
            check_statuses.append("dry_run" if args.dry_run else "handoff")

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
        "verified": verified,
        "ok": ok,
        "dry_run": args.dry_run,
        "run_dir": str(run_dir),
        "drc": drc_result,
        "lvs": lvs_result,
        "pex": pex_result,
        "steps": steps,
    }
    (run_dir / "verify-summary.json").write_text(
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
    parser.add_argument("--pdk-path", default=None, help="Override PDK pack directory.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")

    sub = parser.add_subparsers(dest="subcmd", required=True)

    p_sim = sub.add_parser("sim", help="Assemble and run a TOA tpl simulation.")
    p_sim.add_argument("--tpl", required=True, help="TOA tpl object or draft name.")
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
    p_lay.add_argument("--render", action="store_true", help="Also render preview.png with laylark render.")
    p_lay.add_argument("--styles", default=None, help="Optional custom Laylark styles JSON for --render.")
    p_lay.add_argument(
        "--production",
        action="store_true",
        help="Force Laylark --production (rejects placeholder roots even if pdk.maturity is placeholder).",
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
    p_ver.add_argument("--gds", required=True, help="Path to built layout GDS.")
    p_ver.add_argument("--ckt", default=None, help="TOA ckt object for LVS schematic assembly.")
    p_ver.add_argument("--schematic", default=None, help="Direct SPICE netlist path for LVS (if not using --ckt).")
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
        choices=("c", "rc"),
        default=None,
        help="2.5D PEX extraction mode for pa-verify pex (default: execution.pex.mode or rc).",
    )
    p_ver.add_argument(
        "--pex-no-coupling",
        action="store_true",
        help="Extract grounded capacitance only (--no-coupling) in pa-verify pex.",
    )
    p_ver.add_argument(
        "--pex-stack",
        default=None,
        help="Optional explicit path to plain-analog-pex-stack/1 JSON file for pa-verify pex.",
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
        if out.get("error"):
            print(f"  [ERROR] {out['error']}")
    if status in ("verified", "dry_run"):
        return 0
    if status in ("handoff", "unchecked"):
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
