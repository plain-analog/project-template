"""Analyze ngspice and Spectre nutascii OP + AC results for the 5T-OTA testbench."""

from __future__ import annotations

import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any

_HEADER_PREFIXES = (
    "title:",
    "date:",
    "plotname:",
    "flags:",
    "no. variables:",
    "no. points:",
    "command:",
    "option:",
    "variables:",
    "values:",
    "binary:",
)

_SKIP_SUFFIXES = {".json", ".log", ".txt", ".gz", ".tar", ".sp", ".scs", ".py", ".yaml", ".yml"}


def _tokenize_values_line(text: str) -> list[str]:
    """Split a nutascii Values line while keeping complex pairs together."""
    norm = re.sub(r"\(\s*([^\s,()]+)\s*,\s*([^\s,()]+)\s*\)", r"\1,\2", text)
    norm = re.sub(r",\s+", ",", norm)
    return norm.split()


def _peek_next_nonempty(lines: list[str], start: int) -> str | None:
    pos = start
    n = len(lines)
    while pos < n:
        stripped = lines[pos].strip()
        if stripped:
            return stripped
        pos += 1
    return None


def parse_nutascii(raw_path: Path) -> list[dict[str, Any]]:
    """Parse one or more plots from an ngspice or Spectre ASCII rawfile (nutascii).

    Handles:
      - Repeated Title: headers per plot (ngspice) or a single file-level Title:
        followed by Plotname: blocks (Spectre).
      - Inline variable 0 on the Variables: line (Spectre) or variables on
        subsequent lines (ngspice).
      - Inline point 0 / single-line dcOp values on or after Values:, as well as
        ngspice multi-line point blocks and space-separated complex pairs.
    """
    lines = raw_path.read_text(encoding="utf-8", errors="replace").splitlines()
    plots: list[dict[str, Any]] = []
    idx = 0
    n = len(lines)
    current_title = ""

    while idx < n:
        raw_head = lines[idx].strip()
        low_head = raw_head.lower()
        if not (low_head.startswith("title:") or low_head.startswith("plotname:")):
            idx += 1
            continue

        plot: dict[str, Any] = {
            "title": current_title,
            "plotname": "",
            "flags": "",
            "n_vars": 0,
            "n_points": 0,
            "vars": [],
            "data": {},
        }

        while idx < n:
            line = lines[idx].strip()
            low = line.lower()
            idx += 1
            if not line:
                continue
            if low.startswith("title:"):
                if plot["plotname"] or plot["vars"]:
                    idx -= 1
                    break
                current_title = line.split(":", 1)[1].strip()
                plot["title"] = current_title
            elif low.startswith("plotname:"):
                if plot["plotname"] or plot["vars"]:
                    idx -= 1
                    break
                plot["plotname"] = line.split(":", 1)[1].strip()
            elif low.startswith("flags:"):
                plot["flags"] = line.split(":", 1)[1].strip().lower()
            elif low.startswith("no. variables:"):
                plot["n_vars"] = int(line.split(":", 1)[1].strip())
            elif low.startswith("no. points:"):
                plot["n_points"] = int(line.split(":", 1)[1].strip())
            elif low.startswith("variables:"):
                rest = line.split(":", 1)[1].strip()
                var_lines: list[str] = []
                if rest:
                    var_lines.append(rest)
                target_vars = plot["n_vars"]
                while idx < n and (target_vars == 0 or len(var_lines) < target_vars):
                    cand = lines[idx].strip()
                    cand_low = cand.lower()
                    if not cand:
                        idx += 1
                        continue
                    if cand_low.startswith(_HEADER_PREFIXES):
                        break
                    var_lines.append(cand)
                    idx += 1
                for vline in var_lines:
                    parts = vline.split()
                    if len(parts) >= 2:
                        plot["vars"].append(parts[1].lower())
                if plot["n_vars"] == 0:
                    plot["n_vars"] = len(plot["vars"])
            elif low.startswith("values:"):
                is_complex = "complex" in plot["flags"]
                n_vars = plot["n_vars"] or len(plot["vars"])
                n_pts = plot["n_points"]
                cols: list[list[Any]] = [[] for _ in range(n_vars)]
                inline_rest = line.split(":", 1)[1].strip()

                for pt_idx in range(n_pts):
                    if pt_idx == 0 and inline_rest:
                        first = inline_rest
                        inline_rest = ""
                    else:
                        first = ""
                        while idx < n:
                            cand = lines[idx].strip()
                            if not cand:
                                idx += 1
                                continue
                            if cand.lower().startswith(_HEADER_PREFIXES):
                                first = ""
                                break
                            first = cand
                            idx += 1
                            break
                    if not first:
                        break

                    tokens = _tokenize_values_line(first)
                    if not tokens:
                        break

                    if tokens[0] == str(pt_idx):
                        next_ne = _peek_next_nonempty(lines, idx)
                        is_indexless_single = (
                            n_pts == 1
                            and len(tokens) == n_vars
                            and (next_ne is None or next_ne.lower().startswith(_HEADER_PREFIXES))
                        )
                        vals = list(tokens) if is_indexless_single else list(tokens[1:])
                    else:
                        vals = list(tokens)

                    while len(vals) < n_vars and idx < n:
                        cand = lines[idx].strip()
                        if not cand:
                            idx += 1
                            continue
                        if cand.lower().startswith(_HEADER_PREFIXES):
                            break
                        vals.extend(_tokenize_values_line(cand))
                        idx += 1

                    if len(vals) < n_vars:
                        break

                    for vi, raw_val in enumerate(vals[:n_vars]):
                        if is_complex and "," in raw_val:
                            re_s, im_s = raw_val.split(",", 1)
                            cols[vi].append(complex(float(re_s), float(im_s)))
                        else:
                            cols[vi].append(float(raw_val.split(",")[0]))

                plot["data"] = {name: cols[i] for i, name in enumerate(plot["vars"])}
                plots.append(plot)
                break
    return plots


def _first_series(data: dict[str, list[Any]], keys: tuple[str, ...]) -> list[Any] | None:
    for key in keys:
        series = data.get(key)
        if series:
            return series
    return None


def _is_op_plot(plot: dict[str, Any]) -> bool:
    pname = plot["plotname"].strip().lower()
    return (
        "operating point" in pname
        or pname in ("op", "dcop", "dc")
        or "dcop" in pname
        or "dc op" in pname
        or pname.endswith("-op")
    )


def _is_ac_plot(plot: dict[str, Any]) -> bool:
    pname = plot["plotname"].strip().lower()
    return (
        pname == "ac"
        or pname.startswith("ac ")
        or pname.startswith("ac-")
        or pname.startswith("ac_")
        or " ac" in pname
        or "-ac" in pname
    )


def compute_metrics(plots: list[dict[str, Any]]) -> tuple[dict[str, float], dict[str, Any]]:
    vout_dc = float("nan")
    idd_a = float("nan")
    dc_gain_db = float("nan")
    ugbw_hz = float("nan")
    phase_margin_deg = float("nan")

    for plot in plots:
        data = plot["data"]
        if _is_op_plot(plot):
            vout_series = _first_series(data, ("v(out)", "out"))
            if vout_series:
                val = vout_series[0]
                vout_dc = float(val.real if isinstance(val, complex) else val)
            idd_series = _first_series(
                data,
                ("i(vdd)", "vdd#branch", "vdd:p", "vdd:i", "vdd:1", "@vdd[i]"),
            )
            if idd_series:
                val = idd_series[0]
                idd_a = abs(float(val.real if isinstance(val, complex) else val))
        elif _is_ac_plot(plot):
            freq_series = _first_series(data, ("frequency", "freq", "hertz"))
            if freq_series is None and data:
                freq_series = next(iter(data.values()))
            vout = _first_series(data, ("v(out)", "out"))
            if not freq_series or not vout:
                continue
            freqs = [abs(x.real if isinstance(x, complex) else float(x)) for x in freq_series]
            if not freqs:
                continue
            mags_db = [20.0 * math.log10(max(abs(v), 1e-30)) for v in vout]
            phases_deg = [
                math.degrees(math.atan2(v.imag, v.real)) if isinstance(v, complex) else 0.0
                for v in vout
            ]
            unwrapped = [phases_deg[0]]
            for p in phases_deg[1:]:
                diff = p - unwrapped[-1]
                while diff > 180.0:
                    diff -= 360.0
                while diff < -180.0:
                    diff += 360.0
                unwrapped.append(unwrapped[-1] + diff)

            dc_gain_db = mags_db[0]
            for i in range(len(freqs) - 1):
                g0, g1 = mags_db[i], mags_db[i + 1]
                if g0 >= 0.0 and g1 < 0.0:
                    frac = (0.0 - g0) / (g1 - g0)
                    f0, f1 = max(freqs[i], 1e-30), max(freqs[i + 1], 1e-30)
                    ugbw_hz = 10.0 ** (math.log10(f0) + frac * (math.log10(f1) - math.log10(f0)))
                    phase_at_ugbw = unwrapped[i] + frac * (unwrapped[i + 1] - unwrapped[i])
                    phase_margin_deg = 180.0 + phase_at_ugbw
                    break

    metrics = {
        "dc_gain_db": round(dc_gain_db, 4) if math.isfinite(dc_gain_db) else dc_gain_db,
        "ugbw_hz": round(ugbw_hz, 2) if math.isfinite(ugbw_hz) else ugbw_hz,
        "phase_margin_deg": round(phase_margin_deg, 3) if math.isfinite(phase_margin_deg) else phase_margin_deg,
        "idd_a": idd_a,
        "vout_dc_v": round(vout_dc, 6) if math.isfinite(vout_dc) else vout_dc,
    }
    detail = {"plots_parsed": [p["plotname"] for p in plots], "metrics": metrics}
    return metrics, detail


def _discover_rawfiles(results_dir: Path) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for pat in ("*.raw", "*.nut*", "*.ac", "*.dc", "*.op"):
        for cand in sorted(results_dir.glob(pat)):
            if cand.is_dir():
                for sub in sorted(cand.rglob("*")):
                    if sub.is_file() and sub.suffix.lower() not in _SKIP_SUFFIXES:
                        res = sub.resolve()
                        if res not in seen:
                            seen.add(res)
                            found.append(sub)
            elif cand.is_file() and cand.suffix.lower() not in _SKIP_SUFFIXES:
                res = cand.resolve()
                if res not in seen:
                    seen.add(res)
                    found.append(cand)
    return found


def main() -> int:
    if len(sys.argv) < 3:
        print("Usage: analyze.py <results_dir> <output_dir>", file=sys.stderr)
        return 2
    results_dir = Path(sys.argv[1])
    output_dir = Path(sys.argv[2])
    raw_candidates = _discover_rawfiles(results_dir)
    if not raw_candidates:
        print(f"No nutascii rawfile found in {results_dir}", file=sys.stderr)
        return 1

    plots: list[dict[str, Any]] = []
    for raw_file in raw_candidates:
        plots.extend(parse_nutascii(raw_file))
    metrics, detail = compute_metrics(plots)

    ev_dir = output_dir / "evidence"
    os.makedirs(ev_dir, exist_ok=True)
    (output_dir / "metrics.json").write_text(json.dumps(metrics, indent=2) + "\n", encoding="utf-8")
    (ev_dir / "ac_summary.json").write_text(json.dumps(detail, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
