#!/usr/bin/env python3
"""Stdlib unit tests for scripts/check_project.py and scripts/run_flow.py."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
sys.path.insert(0, str(SCRIPTS_DIR))

import check_project  # noqa: E402
import run_flow  # noqa: E402


def _write_lf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.replace("\r\n", "\n"), encoding="utf-8", newline="\n")


def _make_minimal_repo(root: Path, *, toa_lib: str = "toa-lib", extra_project_yaml: str = "") -> None:
    _write_lf(root / ".gitattributes", "* -text\n")
    _write_lf(
        root / ".gitignore",
        "runs/\nworkspace.source.jsonl\ntoa-run.json\neval-config.json\n*.raw\n*.tar.gz\n",
    )
    for rel in (
        "AGENTS.md",
        "README.md",
        "LICENSE",
        "PROJECT_BRIEF.md",
        "docs/00-toolchain-and-setup.md",
        "docs/01-pdk-and-devices.md",
        "docs/02-multi-session-workflow.md",
        "docs/03-stage-gates-and-guardrails.md",
        "docs/04-review-and-reporting.md",
    ):
        _write_lf(root / rel, f"# {rel}\n")
    _write_lf(
        root / "project.yaml",
        "\n".join(
            [
                "schema: plain-analog-project/1",
                "name: unit-test-proj",
                "title: Unit Test Project",
                "toolchain:",
                "  toa: '0.3.1'",
                "pdk:",
                "  id: demo-pdk",
                "  maturity: placeholder",
                "  path: ''",
                "execution:",
                "  simulator: {backend: ngspice}",
                "  drc: {backend: pa-verify}",
                "  lvs: {backend: pa-verify}",
                "  pex: {backend: pa-verify}",
                "paths:",
                f"  toa_lib: {toa_lib}",
                "  runs: runs",
            ]
        )
        + ("\n" + extra_project_yaml.strip() + "\n" if extra_project_yaml.strip() else "\n"),
    )
    _write_lf(
        root / "STATE.yaml",
        "\n".join(
            [
                "schema: plain-analog-state/1",
                "current_gate: G0",
                "gates: {G0: pass, G1: pending, G2: pending, G3: pending, G4: pending, G5: pending}",
                "tracks: {}",
                "sealed_objects: {}",
                "triage_log: []",
                "open_risks: []",
            ]
        )
        + "\n",
    )
    _write_lf(
        root / "specs" / "targets.yaml",
        "schema: plain-analog-targets/1\nmetrics:\n  gain: {min: 20.0}\n",
    )


def _make_shim(bin_dir: Path, name: str, py_script: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        shim = bin_dir / f"{name}.cmd"
        shim.write_text(f'@echo off\r\n"{sys.executable}" -B "{py_script}" %*\r\n', encoding="utf-8")
    else:
        shim = bin_dir / name
        shim.write_text(f'#!/bin/sh\n"{sys.executable}" -B "{py_script}" "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
    return shim


class TestCheckProject(unittest.TestCase):
    def test_skill_handoff_exempt_but_secrets_enforced(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-skills-") as td:
            root = Path(td)
            _make_minimal_repo(root)
            _write_lf(root / ".agents/skills/toa/examples/workspace.source.jsonl", '{"toa": "source/2"}\n')
            _write_lf(root / ".claude/skills/laylark/examples/eval-config.json", "{}\n")
            _write_lf(root / ".codex/skills/toa/toa-run.json", "{}\n")

            res = check_project.check_repo(root, "__none__", "__none__", "__none__")
            self.assertTrue(res["ok"], res["errors"])
            self.assertEqual(res["checks"]["leak_scan"]["findings"], 0)

            # Secret inside .agents/skills/ must still be caught with zero tolerance
            fake_tok = "ghp_" + "A" * 24
            _write_lf(root / ".agents/skills/toa/leaked.txt", f"token={fake_tok}\n")
            res_sec = check_project.check_repo(root, None, None, None)
            self.assertFalse(res_sec["ok"])
            self.assertTrue(any("Potential secret (github_token)" in e for e in res_sec["errors"]))
            (root / ".agents/skills/toa/leaked.txt").unlink()

            # Handoff file outside skill dirs must still fail
            _write_lf(root / "workspace.source.jsonl", '{"toa": "source/2"}\n')
            res_ws = check_project.check_repo(root, None, None, None)
            self.assertFalse(res_ws["ok"])
            self.assertTrue(any("Local handoff file present in workspace" in e for e in res_ws["errors"]))

    def test_nested_toa_lib_discovery_and_resolution(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-nested-") as td:
            root = Path(td)
            _make_minimal_repo(root, toa_lib="lib")
            ckt_dir = root / "lib" / "subsys_a" / "ckt_draft-amp"
            lay_dir = root / "lib" / "subsys_b" / "nested" / "lay_draft-amp"
            _write_lf(ckt_dir / "toa.yaml", "toa: 1\ntype: ckt\ntitle: Amp\nlicense: MIT\n")
            _write_lf(ckt_dir / "ckt.yaml", "form: transistor\nfiles:\n  netlist: [amp.sp]\n")
            _write_lf(lay_dir / "toa.yaml", "toa: 1\ntype: lay\ntitle: Amp layout\nlicense: MIT\n")
            _write_lf(lay_dir / "lay.yaml", "uses: {pdk: external}\n")
            # Subdirectory inside a TOA object must NOT be treated as another TOA object
            _write_lf(lay_dir / "src" / "main.lyk", "# layout\n")

            _write_lf(
                root / "library.source.jsonl",
                "\n".join(
                    [
                        json.dumps({"toa": "source/2"}),
                        json.dumps({"object": "ckt_draft-amp", "sources": [{"local": "lib/subsys_a/ckt_draft-amp"}]}),
                    ]
                )
                + "\n",
            )

            res = check_project.check_repo(root, "__none__", "__none__", "__none__")
            self.assertTrue(res["ok"], res["errors"])
            self.assertEqual(res["checks"]["toa_hygiene"]["objects_checked"], 2)

            # library.source.jsonl local-source lookup
            self.assertEqual(
                run_flow._resolve_toa_object_dir(root, root / "lib", "ckt_draft-amp"),
                ckt_dir.resolve(),
            )
            # Recursive fallback scan under paths.toa_lib
            self.assertEqual(
                run_flow._resolve_toa_object_dir(root, root / "lib", "lay_draft-amp"),
                lay_dir.resolve(),
            )

    def test_format3_rnl_manifest_and_all_sealed_flag(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-rnl-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            _make_minimal_repo(root, toa_lib="lib")

            # Active draft in manifest, historical sealed outside manifest, and cross-object standalone file
            active_sp = root / "lib" / "subsys" / "ckt_draft-active" / "top.sp"
            _write_lf(active_sp.parent / "toa.yaml", "toa: 1\ntype: ckt\ntitle: Active\nlicense: MIT\n")
            _write_lf(
                active_sp,
                '* Active\n* @RNL(type="header") { @VERSION("0.4"); @USE-PACKAGE(name="rnl-std-all", version="0.4"); }\n',
            )
            sealed_hash = "ckt_" + "a" * 40
            sealed_sp = root / "lib" / "subsys" / sealed_hash / "old.sp"
            _write_lf(sealed_sp.parent / "toa.yaml", "toa: 1\ntype: ckt\ntitle: Old\nlicense: MIT\n")
            _write_lf(
                sealed_sp,
                '* Old\n* @RNL(type="header") { @VERSION("0.4"); @USE-PACKAGE(name="rnl-std-all", version="0.4"); }\n',
            )
            cross_sp = root / "lib" / "subsys" / "ckt_draft-parent" / "parent.sp"
            _write_lf(cross_sp.parent / "toa.yaml", "toa: 1\ntype: ckt\ntitle: Parent\nlicense: MIT\n")
            _write_lf(
                cross_sp,
                '* Parent\n* @RNL(type="header") { @VERSION("0.4"); @USE-PACKAGE(name="ifc_' + "b" * 40 + '", version="0.1"); }\n',
            )
            _write_lf(
                root / "library.rnl.json",
                json.dumps({"format": 3, "files": [{"path": "lib/subsys/ckt_draft-active/top.sp"}]}),
            )

            log_file = tmp / "rnl_calls.jsonl"
            mock_rnl_py = tmp / "mock_rnl.py"
            _write_lf(
                mock_rnl_py,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        f"with open({str(log_file)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(sys.argv[1:]) + '\\n')",
                        "print('0 errors, 0 violations, 0 warnings, 0 hints')",
                        "sys.exit(0)",
                    ]
                )
                + "\n",
            )
            rnl_shim = _make_shim(tmp / "bin", "rnl", mock_rnl_py)

            res_default = check_project.check_repo(root, "__none__", str(rnl_shim), "__none__", all_sealed_rnl=False)
            self.assertTrue(res_default["ok"], res_default["errors"])
            rnl_info = res_default["checks"]["rnl_check"]
            self.assertEqual(rnl_info["historical_sealed_skipped"], 1)
            self.assertEqual(rnl_info["cross_object_skipped"], 1)
            self.assertEqual([f["file"] for f in rnl_info["files"]], ["library.rnl.json"])
            self.assertEqual(rnl_info["files"][0]["mode"], "manifest")

            # Opt-in --all-sealed-rnl checks the historical sealed file too
            res_all = check_project.check_repo(root, "__none__", str(rnl_shim), "__none__", all_sealed_rnl=True)
            self.assertTrue(res_all["ok"], res_all["errors"])
            checked_files = [f["file"] for f in res_all["checks"]["rnl_check"]["files"]]
            self.assertIn("library.rnl.json", checked_files)
            self.assertIn(f"lib/subsys/{sealed_hash}/old.sp", checked_files)

    def test_leak_scan_allowed_system_roots_and_archived_paths(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-leak-") as td:
            root = Path(td)
            shared_root = "/" + "home/" + "shared_eda/"
            _make_minimal_repo(
                root,
                extra_project_yaml="\n".join(
                    [
                        "check:",
                        f"  allowed_system_roots: ['{shared_root}']",
                        "  archived_paths: ['models/archive/']",
                    ]
                ),
            )
            # Allowed generic POSIX and configured system roots pass cleanly
            _write_lf(root / "models/ok.txt", f"tool=/opt/eda/bin\nshared={shared_root}pdk\n")
            # Archived historical user path downgraded to non-blocking warning/note
            hist_user_path = "/" + "home/" + "historian/" + "run.log"
            _write_lf(root / "models/archive/old_card.md", f"legacy_log={hist_user_path}\n")

            res = check_project.check_repo(root, "__none__", "__none__", "__none__")
            self.assertTrue(res["ok"], res["errors"])
            self.assertEqual(res["checks"]["leak_scan"]["findings"], 0)
            self.assertEqual(res["checks"]["leak_scan"]["archived_path_notes"], 1)

            # Disallowed personal path outside archived_paths still fails
            bad_user_path = "/" + "home/" + "alice/" + "local.scs"
            _write_lf(root / "models/bad.txt", f"p={bad_user_path}\n")
            res_bad = check_project.check_repo(root, None, None, None)
            self.assertFalse(res_bad["ok"])
            self.assertTrue(any("Hardcoded user path (linux_home_path)" in e for e in res_bad["errors"]))
            (root / "models/bad.txt").unlink()

            # Secrets inside archived_paths remain zero-tolerance hard errors
            fake_aws = "AKIA" + "0123456789ABCDEF"
            _write_lf(root / "models/archive/secret.txt", f"key={fake_aws}\n")
            res_sec = check_project.check_repo(root, None, None, None)
            self.assertFalse(res_sec["ok"])
            self.assertTrue(any("Potential secret (aws_key)" in e for e in res_sec["errors"]))

    def test_cross_host_private_pdk_resolution_precedence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-pdkres-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            root.mkdir()
            p_cli = tmp / "p_cli"
            p_env = tmp / "priv_env" / "my-pdk"
            p_home = tmp / "fake_home" / ".plain-analog-private" / "pdks" / "my-pdk"
            p_yaml = tmp / "p_yaml"
            p_pref = tmp / "prefix" / "pdks" / "my-pdk"
            for d in (p_cli, p_env, p_home, p_yaml, p_pref):
                d.mkdir(parents=True)

            proj = {"pdk": {"id": "my-pdk", "path": str(p_yaml)}}

            with mock.patch.dict(os.environ, {"PLAIN_ANALOG_PRIVATE_PDK_HOME": str(tmp / "priv_env")}, clear=False):
                with mock.patch.object(Path, "home", return_value=tmp / "fake_home"):
                    # 1. Explicit CLI override wins
                    self.assertEqual(
                        check_project.resolve_pdk_dir(root, proj, str(p_cli), str(tmp / "prefix")),
                        p_cli.resolve(),
                    )
                    # 2. $PLAIN_ANALOG_PRIVATE_PDK_HOME/<id> beats ~/.plain-analog-private & pdk.path
                    self.assertEqual(
                        check_project.resolve_pdk_dir(root, proj, None, str(tmp / "prefix")),
                        p_env.resolve(),
                    )
                # 3. ~/.plain-analog-private/pdks/<id> beats pdk.path when env var absent
                with mock.patch.dict(os.environ, {"PLAIN_ANALOG_PRIVATE_PDK_HOME": ""}, clear=False):
                    with mock.patch.object(Path, "home", return_value=tmp / "fake_home"):
                        self.assertEqual(
                            check_project.resolve_pdk_dir(root, proj, None, str(tmp / "prefix")),
                            p_home.resolve(),
                        )
                # 4. project.yaml -> pdk.path beats <prefix>/pdks/<id> when private dirs absent
                with mock.patch.dict(os.environ, {"PLAIN_ANALOG_PRIVATE_PDK_HOME": ""}, clear=False):
                    with mock.patch.object(Path, "home", return_value=tmp / "empty_home"):
                        self.assertEqual(
                            check_project.resolve_pdk_dir(root, proj, None, str(tmp / "prefix")),
                            p_yaml.resolve(),
                        )
                        # 5. <prefix>/pdks/<id> used when pdk.path empty
                        proj_no_path = {"pdk": {"id": "my-pdk", "path": ""}}
                        self.assertEqual(
                            check_project.resolve_pdk_dir(root, proj_no_path, None, str(tmp / "prefix")),
                            p_pref.resolve(),
                        )

    def test_linked_git_worktree_pointer_file_skipped_in_leak_scan(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-wtgit-") as td:
            root = Path(td)
            _make_minimal_repo(root)
            # Linked git worktrees store a regular '.git' pointer file containing host paths
            win_prefix = "C:/" + "Users/"
            _write_lf(root / ".git", f"gitdir: {win_prefix}dev/repo/.git/worktrees/wt1\n")

            res = check_project.check_repo(root, "__none__", "__none__", "__none__")
            self.assertTrue(res["ok"], res["errors"])
            self.assertEqual(res["checks"]["leak_scan"]["findings"], 0)

    def test_toa_verify_capability_gated_rnl_path_and_mount(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-toacap-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            _make_minimal_repo(root, toa_lib="toa-lib")

            lay_dir = root / "toa-lib" / "lay_draft-amp"
            _write_lf(lay_dir / "toa.yaml", "toa: 1\ntype: lay\ntitle: Amp\nlicense: MIT\n")
            _write_lf(lay_dir / "lay.yaml", "kind: laylark\nuses:\n  pdk: external\n  native: external\n")

            pdk = tmp / "mock_pdk"
            _write_lf(
                pdk / "pdk.json",
                json.dumps(
                    {
                        "schema": "plain-analog-pdk/1",
                        "capabilities": {"layout": {"laylark_root": "backend/laylark/tech"}},
                    }
                )
                + "\n",
            )
            _write_lf(pdk / "frontend" / "symbols" / "symbols.rnl", '@PACKAGE(name="pdk-mock")\n')
            _write_lf(pdk / "stdcells" / "symbols.rnl", '@PACKAGE(name="pdk-mock-stdcells")\n')
            _write_lf(pdk / "backend" / "laylark" / "tech" / "tech.lyk", "# tech\n")
            _write_lf(pdk / "backend" / "laylark" / "native" / "native.lyk", "# native\n")

            # 1. Mock toa >= 0.3.3 advertising both --rnl-path and --mount in --help
            log_new = tmp / "toa_new_calls.jsonl"
            mock_toa_new = tmp / "mock_toa_new.py"
            _write_lf(
                mock_toa_new,
                "\n".join(
                    [
                        "import json, sys",
                        "args = sys.argv[1:]",
                        f"with open({str(log_new)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "if '--help' in args:",
                        "    print('toa verify TARGET... [--types [--mount SLOT=LAY|DIR]... [--rnl-path DIR]...]')",
                        "    sys.exit(0)",
                        "print(json.dumps({'kind': 'result', 'ok': True, 'errors': 0, 'warnings': 0, 'unchecked': []}))",
                    ]
                )
                + "\n",
            )
            toa_new_shim = _make_shim(tmp / "bin_new", "toa", mock_toa_new)

            res_new = check_project.check_repo(
                root, str(toa_new_shim), "__none__", "__none__", pdk_override=str(pdk)
            )
            self.assertTrue(res_new["ok"], res_new["errors"])
            tv_new = res_new["checks"]["toa_verify"]
            sym_dir = str((pdk / "frontend" / "symbols").resolve())
            std_dir = str((pdk / "stdcells").resolve())
            tech_dir = str((pdk / "backend" / "laylark" / "tech").resolve())
            nat_dir = str((pdk / "backend" / "laylark" / "native").resolve())
            self.assertEqual(tv_new["rnl_paths"], [sym_dir, std_dir])
            self.assertEqual(tv_new["mounts"], [f"pdk={tech_dir}", f"native={nat_dir}"])

            calls_new = [json.loads(ln) for ln in log_new.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(calls_new[0], ["--help"])
            verify_args_new = calls_new[1]
            self.assertIn("--rnl-path", verify_args_new)
            self.assertIn(sym_dir, verify_args_new)
            self.assertIn(std_dir, verify_args_new)
            self.assertIn("--mount", verify_args_new)
            self.assertIn(f"pdk={tech_dir}", verify_args_new)
            self.assertIn(f"native={nat_dir}", verify_args_new)

            # 2. Without native: external in lay.yaml, only pdk mount is passed (not native)
            _write_lf(lay_dir / "lay.yaml", "kind: laylark\nuses:\n  pdk: external\n")
            res_pdk_only = check_project.check_repo(
                root, str(toa_new_shim), "__none__", "__none__", pdk_override=str(pdk)
            )
            self.assertTrue(res_pdk_only["ok"], res_pdk_only["errors"])
            self.assertEqual(res_pdk_only["checks"]["toa_verify"]["mounts"], [f"pdk={tech_dir}"])

            # 3. Mock older toa (e.g. 0.3.1) WITHOUT --rnl-path or --mount in --help
            log_old = tmp / "toa_old_calls.jsonl"
            mock_toa_old = tmp / "mock_toa_old.py"
            _write_lf(
                mock_toa_old,
                "\n".join(
                    [
                        "import json, sys",
                        "args = sys.argv[1:]",
                        f"with open({str(log_old)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "if '--help' in args:",
                        "    print('toa verify TARGET... [--types] [--sha256]')",
                        "    sys.exit(0)",
                        "if '--rnl-path' in args or '--mount' in args:",
                        "    sys.stderr.write('unknown flag\\n')",
                        "    sys.exit(2)",
                        "print(json.dumps({'kind': 'result', 'ok': True, 'errors': 0, 'warnings': 0, 'unchecked': []}))",
                    ]
                )
                + "\n",
            )
            toa_old_shim = _make_shim(tmp / "bin_old", "toa", mock_toa_old)

            res_old = check_project.check_repo(
                root, str(toa_old_shim), "__none__", "__none__", pdk_override=str(pdk)
            )
            self.assertTrue(res_old["ok"], res_old["errors"])
            tv_old = res_old["checks"]["toa_verify"]
            self.assertEqual(tv_old["rnl_paths"], [])
            self.assertEqual(tv_old["mounts"], [])
            calls_old = [json.loads(ln) for ln in log_old.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(calls_old[0], ["--help"])
            self.assertNotIn("--rnl-path", calls_old[1])
            self.assertNotIn("--mount", calls_old[1])


class TestRunFlow(unittest.TestCase):
    def test_external_workspace_source_jsonl_spec51(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-ws-") as td:
            tmp = Path(td)
            repo = tmp / "repo"
            run_dir = repo / "runs" / "sim-01"
            pdk = tmp / "pdk"
            run_dir.mkdir(parents=True)
            _write_lf(repo / "library.source.jsonl", '{"toa": "source/2"}\n')
            _write_lf(pdk / "frontend" / "models" / "nested" / "models.lib", "* models\n")

            ws_path = run_flow.write_workspace_list(run_dir, pdk, root=repo, external=True)
            try:
                # Must be placed strictly outside repo directory tree (Spec 5.1)
                self.assertNotIn(repo.resolve(), ws_path.resolve().parents)
                raw_bytes = ws_path.read_bytes()
                self.assertNotIn(b"\r", raw_bytes)
                recs = [json.loads(ln) for ln in raw_bytes.decode("utf-8").splitlines()]
                self.assertEqual(recs[0], {"toa": "source/2"})
                self.assertEqual(
                    recs[1],
                    {"include": "library.source.jsonl", "sources": [{"local": repo.resolve().as_posix()}]},
                )
                file_recs = {r["file"]: r["path"] for r in recs if "file" in r}
                self.assertIn("models.lib", file_recs)
                self.assertTrue(file_recs["models.lib"].endswith("/frontend/models/nested/models.lib"))
            finally:
                if ws_path.exists():
                    ws_path.unlink()

    def test_seancer_bundle_staging_and_corner_normalization(self) -> None:
        # Generic corner normalizer
        self.assertEqual(run_flow._normalize_seancer_corner("tt_5"), "tt")
        self.assertEqual(run_flow._normalize_seancer_corner("ff_hv"), "ff")
        self.assertEqual(run_flow._normalize_seancer_corner("ss_mos_18"), "ss")
        self.assertEqual(run_flow._normalize_seancer_corner("sf_nom"), "sf")
        self.assertEqual(run_flow._normalize_seancer_corner("fs_core"), "fs")
        self.assertEqual(run_flow._normalize_seancer_corner("stat_mis_5"), "tt")
        self.assertEqual(run_flow._normalize_seancer_corner("custom_sec", {"custom_sec": "ss"}), "ss")

        with tempfile.TemporaryDirectory(prefix="pa-ut-bundle-") as td:
            tmp = Path(td)
            sim_dir = tmp / "assemble"
            pdk_model = tmp / "ext_pdk" / "frontend" / "models" / "allModels.scs"
            dut = sim_dir / "src" / "ckt-1234" / "dut.scs"
            tb = sim_dir / "src" / "tbn-5678" / "tb.scs"
            _write_lf(pdk_model, "// pdk model\n")
            _write_lf(dut, "subckt dut a b\nends dut\n")
            _write_lf(tb, "V0 a 0 vsource dc=1\n")
            _write_lf(
                sim_dir / "input.scs",
                "\n".join(
                    [
                        "simulator lang=spectre",
                        f'include "{pdk_model.resolve().as_posix()}" section=tt_5',
                        f'include "{dut.resolve().as_posix()}"',
                        f'include "{tb.resolve().as_posix()}"',
                    ]
                )
                + "\n",
            )
            run_spec = {
                "top": "input.scs",
                "files": [
                    {"path": "src/ckt-1234/dut.scs"},
                    {"path": "src/tbn-5678/tb.scs"},
                ],
                "conditions": {
                    "models": [{"file": "allModels.scs", "section": "tt_5", "path": pdk_model.resolve().as_posix()}]
                },
            }
            bundle_dir = tmp / "seancer_bundle"
            info = run_flow._stage_seancer_sim_bundle(sim_dir, run_spec, bundle_dir)
            self.assertEqual(len(info["commented_model_includes"]), 1)
            self.assertEqual(len(info["rewritten_includes"]), 2)
            staged_top = (bundle_dir / "input.scs").read_text(encoding="utf-8")
            self.assertIn("// [seancer-bundle] server-side PDK model omitted:", staged_top)
            self.assertIn('include "src/ckt-1234/dut.scs"', staged_top)
            self.assertIn('include "src/tbn-5678/tb.scs"', staged_top)
            self.assertNotIn(str(tmp).replace("\\", "/"), staged_top)
            self.assertTrue((bundle_dir / "src/ckt-1234/dut.scs").is_file())
            self.assertTrue((bundle_dir / "src/tbn-5678/tb.scs").is_file())

    def test_device_map_x_to_primitives_and_x_to_x_macro(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-dmap-") as td:
            tmp = Path(td)
            src_cdl = tmp / "orig.cdl"
            orig_text = "\n".join(
                [
                    "* Mixed primitive and X-macro LVS device-map test",
                    ".SUBCKT user_stage in out vdd vss",
                    "XM1 out in vss vss / nmos_macro $W=4u $L=0.5u",
                    "+ sa=0.5u sb=0.5u",
                    ".ENDS user_stage",
                    ".SUBCKT top in out vdd vss",
                    "XM1 n1 in vss vss / nmos_macro wr=8u lr=0.6u sa=0.4u",
                    "XR1 n1 out vss / res3_macro w=2u l=10u",
                    "XD1 out vss / dio_macro area=4p",
                    "XHV1 vdd out n1 vss / hv_mos_macro w=12u l=2u sa=0.6u",
                    "XU1 in out vdd vss / user_stage",
                    ".ENDS top",
                ]
            ) + "\n"
            _write_lf(src_cdl, orig_text)

            dmap = tmp / "device_map.json"
            _write_lf(
                dmap,
                json.dumps(
                    {
                        "schema": "plain-analog-lvs-device-map/1",
                        "mappings": {
                            "nmos_macro": {
                                "prefix": "M",
                                "lvs_device": "nmos_lvs",
                                "terminals": 4,
                                "drop_params": ["sa", "sb"],
                                "rename_params": {"wr": "w", "lr": "l"},
                            },
                            "res3_macro": {
                                "prefix": "R",
                                "lvs_device": "rpoly_lvs",
                                "terminals": 3,
                            },
                            "dio_macro": {
                                "prefix": "D",
                                "lvs_device": "ndio_lvs",
                                "terminals": 2,
                            },
                            "hv_mos_macro": {
                                "prefix": "X",
                                "lvs_device": "hv_mos_lvs_subckt",
                                "terminals": 4,
                                "drop_params": ["sa"],
                            },
                            # Must NOT clobber user-defined .SUBCKT user_stage in same netlist
                            "user_stage": {
                                "prefix": "X",
                                "lvs_device": "should_not_apply",
                            },
                        },
                    },
                    indent=2,
                )
                + "\n",
            )
            out_cdl = tmp / "mapped.cdl"
            res = run_flow._apply_lvs_device_map(src_cdl, dmap, out_cdl, lvs_format="cdl")
            self.assertEqual(res["rewritten_instances"], 5)
            # Original netlist must remain untouched
            self.assertEqual(src_cdl.read_text(encoding="utf-8"), orig_text)
            lines = out_cdl.read_text(encoding="utf-8").splitlines()
            self.assertIn("M1 out in vss vss nmos_lvs W=4u L=0.5u", lines)
            self.assertIn("M1 n1 in vss vss nmos_lvs w=8u l=0.6u", lines)
            self.assertIn("R1 n1 out vss rpoly_lvs w=2u l=10u", lines)
            self.assertIn("D1 out vss ndio_lvs area=4p", lines)
            # X -> X preserves X prefix and CDL '/' delimiter while renaming target and dropping sa
            self.assertIn("XHV1 vdd out n1 vss / hv_mos_lvs_subckt w=12u l=2u", lines)
            # User-defined subcircuit call preserved intact
            self.assertIn("XU1 in out vdd vss / user_stage", lines)

    def test_device_map_scaled_ratio_transform(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-ratio-") as td:
            tmp = Path(td)
            src_cdl = tmp / "res.cdl"
            _write_lf(
                src_cdl,
                "\n".join(
                    [
                        "* Numeric scaled_ratio transform tests",
                        ".SUBCKT top a b c d vss",
                        "XR1 a b vss / res_macro l=10u w=2u",
                        "XR2 b c vss / res_macro l=2.5e-6 w=500n r=999",
                        "XR3 c d vss / res_macro l=10u w=0u",
                        "XR4 d vss vss / res_macro l=10u",
                        "XC1 a vss / cap_macro area=2p",
                        "XR5 a c vss / res_overwrite l=10k w=2k r=1",
                        ".ENDS top",
                    ]
                )
                + "\n",
            )
            dmap = tmp / "device_map.json"
            _write_lf(
                dmap,
                json.dumps(
                    {
                        "schema": "plain-analog-lvs-device-map/1",
                        "mappings": {
                            "res_macro": {
                                "prefix": "R",
                                "lvs_device": "rpoly_lvs",
                                "terminals": 3,
                                "drop_params": ["l", "w"],
                                "param_transforms": [
                                    {
                                        "op": "scaled_ratio",
                                        "out": "r",
                                        "scale": 100.0,
                                        "num": "l",
                                        "den": "w",
                                    }
                                ],
                            },
                            "cap_macro": {
                                "prefix": "C",
                                "lvs_device": "mim_lvs",
                                "terminals": 2,
                                "param_transforms": [
                                    {
                                        "op": "scaled_ratio",
                                        "out": "c",
                                        "scale": 2.0,
                                        "num": "area",
                                        "unit": "p",
                                    }
                                ],
                            },
                            "res_overwrite": {
                                "prefix": "R",
                                "lvs_device": "rpoly_lvs",
                                "terminals": 3,
                                "param_transforms": [
                                    {
                                        "op": "scaled_ratio",
                                        "out": "r",
                                        "scale": 100.0,
                                        "num": "l",
                                        "den": "w",
                                        "overwrite": True,
                                    }
                                ],
                            },
                        },
                    },
                    indent=2,
                )
                + "\n",
            )
            out_cdl = tmp / "res_mapped.cdl"
            res = run_flow._apply_lvs_device_map(src_cdl, dmap, out_cdl, lvs_format="cdl")
            self.assertEqual(res["rewritten_instances"], 6)
            lines = out_cdl.read_text(encoding="utf-8").splitlines()
            # 100.0 * 10u / 2u = 500, computed even though l and w are dropped
            self.assertIn("R1 a b vss rpoly_lvs r=500", lines)
            # Existing r=999 preserved when overwrite=False (default)
            self.assertIn("R2 b c vss rpoly_lvs r=999", lines)
            # den == 0 and missing den safely skipped without ZeroDivisionError or fabricated value
            self.assertIn("R3 c d vss rpoly_lvs", lines)
            self.assertIn("R4 d vss vss rpoly_lvs", lines)
            # Optional den omitted: 2.0 * 2p formatted with explicit unit='p' -> 4p
            self.assertIn("C1 a vss mim_lvs area=2p c=4p", lines)
            # overwrite=True replaces existing r=1 with 100.0 * 10k / 2k = 500
            self.assertIn("R5 a c vss rpoly_lvs l=10k w=2k r=500", lines)

    def test_device_map_x_macro_source_stubs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-stubs-") as td:
            tmp = Path(td)
            src_cdl = tmp / "stubs.cdl"
            _write_lf(
                src_cdl,
                "\n".join(
                    [
                        "* Black-box .SUBCKT stub emission test",
                        ".SUBCKT predef_lvs_macro a b c",
                        "R0 a b 1k",
                        ".ENDS predef_lvs_macro",
                        ".SUBCKT top d g s b a c",
                        "XHV1 d g s b / hv_mos_src w=10u l=1u",
                        "XHV2 d g s b / hv_mos_src w=20u l=1u",
                        "XSW1 a c b / sw_macro w=4u",
                        "XPD1 a c b / predef_src",
                        ".ENDS top",
                        ".END",
                    ]
                )
                + "\n",
            )
            dmap = tmp / "device_map.json"
            _write_lf(
                dmap,
                json.dumps(
                    {
                        "schema": "plain-analog-lvs-device-map/1",
                        "source_stubs": {
                            "sw_lvs_macro": ["p1", "p2", "sub"],
                            "predef_lvs_macro": ["a", "b", "c"],
                            "unused_lvs_macro": ["x", "y"],
                        },
                        "mappings": {
                            "hv_mos_src": {
                                "prefix": "X",
                                "lvs_device": "hv_mos_lvs",
                                "terminals": 4,
                                "stub_pins": ["d", "g", "s", "b"],
                            },
                            "sw_macro": {
                                "prefix": "X",
                                "lvs_device": "sw_lvs_macro",
                                "terminals": 3,
                            },
                            "predef_src": {
                                "prefix": "X",
                                "lvs_device": "predef_lvs_macro",
                                "terminals": 3,
                            },
                        },
                    },
                    indent=2,
                )
                + "\n",
            )
            out_cdl = tmp / "stubs_mapped.cdl"
            res = run_flow._apply_lvs_device_map(src_cdl, dmap, out_cdl, lvs_format="cdl")
            self.assertEqual(res["appended_stubs"], ["hv_mos_lvs", "sw_lvs_macro"])
            text = out_cdl.read_text(encoding="utf-8")
            lines = text.splitlines()
            # Emitted once per unique referenced X macro, placed BEFORE trailing .END
            self.assertEqual(lines.count(".SUBCKT hv_mos_lvs d g s b"), 1)
            self.assertEqual(lines.count(".SUBCKT sw_lvs_macro p1 p2 sub"), 1)
            self.assertLess(lines.index(".SUBCKT hv_mos_lvs d g s b"), lines.index(".END"))
            self.assertLess(lines.index(".SUBCKT sw_lvs_macro p1 p2 sub"), lines.index(".END"))
            # Already-defined subckt is NOT duplicated; unreferenced stub is NOT emitted
            self.assertEqual(text.count("predef_lvs_macro"), 3)  # .SUBCKT, .ENDS, and mapped call XPD1
            self.assertNotIn("unused_lvs_macro", text)

    def test_device_map_spectre_parenthesized_instances(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-spec-") as td:
            tmp = Path(td)
            src_net = tmp / "spectre_like.cdl"
            orig_text = "\n".join(
                [
                    "// Spectre-style device instances inside LVS netlist",
                    ".SUBCKT top d g s b a out",
                    "M0 (d g s b) my_nmos w=1u l=0.5u sa=0.3u // main transistor",
                    "R1 (a out b) my_res \\",
                    "    w=2u l=10u",
                    "M2 (out g b b) unmapped_nmos w=2u l=0.5u",
                    "M3 (d g s b) hv_mos_model w=8u l=1u",
                    ".ENDS top",
                ]
            ) + "\n"
            _write_lf(src_net, orig_text)
            dmap = tmp / "device_map.json"
            _write_lf(
                dmap,
                json.dumps(
                    {
                        "schema": "plain-analog-lvs-device-map/1",
                        "mappings": {
                            "my_nmos": {
                                "prefix": "M",
                                "lvs_device": "nmos_lvs",
                                "terminals": 4,
                                "drop_params": ["sa"],
                            },
                            "my_res": {
                                "prefix": "R",
                                "lvs_device": "rpoly_lvs",
                                "terminals": 3,
                                "param_transforms": [
                                    {
                                        "op": "scaled_ratio",
                                        "out": "r",
                                        "scale": 100.0,
                                        "num": "l",
                                        "den": "w",
                                    }
                                ],
                            },
                            "hv_mos_model": {
                                "prefix": "X",
                                "lvs_device": "hv_mos_lvs",
                                "terminals": 4,
                                "stub_pins": ["d", "g", "s", "b"],
                            },
                        },
                    },
                    indent=2,
                )
                + "\n",
            )
            out_cdl = tmp / "spectre_mapped.cdl"
            res = run_flow._apply_lvs_device_map(src_net, dmap, out_cdl, lvs_format="cdl")
            # Original Spectre source file remains untouched
            self.assertEqual(src_net.read_text(encoding="utf-8"), orig_text)
            self.assertEqual(res["rewritten_instances"], 3)
            self.assertEqual(res["normalized_spectre_instances"], 4)
            self.assertEqual(res["appended_stubs"], ["hv_mos_lvs"])
            lines = out_cdl.read_text(encoding="utf-8").splitlines()
            self.assertIn("M0 d g s b nmos_lvs w=1u l=0.5u", lines)
            self.assertIn("R1 a out b rpoly_lvs w=2u l=10u r=500", lines)
            # Unmapped Spectre parenthesized call normalized cleanly to flat pin syntax
            self.assertIn("M2 out g b b unmapped_nmos w=2u l=0.5u", lines)
            # Spectre M-call mapped to X-macro gets X prefix, CDL '/', and black-box .SUBCKT stub
            self.assertIn("XM3 d g s b / hv_mos_lvs w=8u l=1u", lines)
            self.assertIn(".SUBCKT hv_mos_lvs d g s b", lines)

    def test_native_external_laylark_mount(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-native-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            pdk = tmp / "ext_pdk"
            (pdk / "backend" / "laylark" / "tech").mkdir(parents=True)
            (pdk / "backend" / "laylark" / "native").mkdir(parents=True)
            _make_minimal_repo(root, toa_lib="lib")
            lay_dir = root / "lib" / "subsys" / "lay_draft-nat"
            _write_lf(lay_dir / "toa.yaml", "toa: 1\ntype: lay\ntitle: Native\nlicense: MIT\n")
            _write_lf(lay_dir / "lay.yaml", "uses:\n  pdk: external\n  native: external\n")

            mock_toa_py = tmp / "mock_toa.py"
            _write_lf(mock_toa_py, "import json, sys\nprint(json.dumps({'kind': 'result', 'ok': True}))\n")
            toa_shim = _make_shim(tmp / "bin", "toa", mock_toa_py)

            p = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--pdk",
                    str(pdk),
                    "--toa",
                    str(toa_shim),
                    "--json",
                    "layout",
                    "--lay",
                    "lay_draft-nat",
                    "--dry-run",
                    "--run-id",
                    "ut-nat-dry",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            out = json.loads(p.stdout)
            asm_cmd = out["steps"][0]["cmd"]
            self.assertIn(f"pdk={(pdk / 'backend' / 'laylark' / 'tech').resolve()}", asm_cmd)
            self.assertIn(f"native={(pdk / 'backend' / 'laylark' / 'native').resolve()}", asm_cmd)

    def test_calibre_pex_extract_usage_guard_and_cleanup_raw(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-seancer-") as td:
            tmp = Path(td)
            pdk = tmp / "pdk"
            _write_lf(
                pdk / "verification" / "calibre.json",
                json.dumps({"schema": "private-calibre-seancer/1", "jobs": {"pex": {"default_extract": "rcc"}}}),
            )
            self.assertEqual(run_flow._resolve_calibre_pex_extract(pdk, {}, None), "rcc")
            self.assertEqual(run_flow._resolve_calibre_pex_extract(pdk, {"extract": "rc"}, None), "rc")
            self.assertEqual(run_flow._resolve_calibre_pex_extract(pdk, {"extract": "rc"}, "c"), "c")

            mock_seancer_py = tmp / "mock_seancer.py"
            cmd_log = tmp / "seancer_cmds.jsonl"
            _write_lf(
                mock_seancer_py,
                "\n".join(
                    [
                        "import json, os, sys, tarfile",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        f"with open({str(cmd_log)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "usage_mode = os.environ.get('MOCK_USAGE', 'ok')",
                        "if 'usage' in args:",
                        "    if usage_mode == 'unsupported':",
                        "        sys.exit(2)",
                        "    if usage_mode == 'blocked':",
                        "        print(json.dumps({'ok': True, 'unit': 'cpu-min', 'cap': 6000, 'balance': 0, 'can_submit': False, 'in_debt': True}))",
                        "        sys.exit(0)",
                        "    if usage_mode == 'low':",
                        "        print(json.dumps({'ok': True, 'unit': 'cpu-min', 'cap': 6000, 'balance': 50, 'can_submit': True, 'in_debt': False}))",
                        "        sys.exit(0)",
                        "    print(json.dumps({'ok': True, 'unit': 'cpu-min', 'cap': 6000, 'balance': 5000, 'can_submit': True, 'in_debt': False}))",
                        "    sys.exit(0)",
                        "if 'result' in args:",
                        "    out_dir = Path(args[args.index('-o') + 1])",
                        "    out_dir.mkdir(parents=True, exist_ok=True)",
                        "    raw_tmp = out_dir / 'sim.raw'",
                        "    raw_tmp.write_text('dummy', encoding='utf-8')",
                        "    with tarfile.open(out_dir / 'raw.tar.gz', 'w:gz') as tf:",
                        "        tf.add(raw_tmp, arcname='sim.raw')",
                        "    raw_tmp.unlink()",
                        "    print(json.dumps({'ok': True, 'handle': 'gw/tsk_1', 'summary': {'ok': True}}))",
                        "    sys.exit(0)",
                        "print(json.dumps({'ok': True, 'handle': 'gw/tsk_1', 'state': 'succeeded', 'verdict': 'pass'}))",
                        "sys.exit(0)",
                    ]
                )
                + "\n",
            )
            seancer_shim = _make_shim(tmp / "bin", "seancer", mock_seancer_py)

            # 1. Quota blocked (can_submit=False) prevents submission
            with mock.patch.dict(os.environ, {"MOCK_USAGE": "blocked"}, clear=False):
                st, info, _ = run_flow._submit_seancer_job(
                    seancer_bin=str(seancer_shim),
                    job_kind="layout.calibre-pex@1",
                    inputs=[],
                    sets=[("extract", "rcc")],
                    run_id="r-blk",
                    cfg={},
                    wait="10s",
                    fetch_mode="none",
                    fetch_dir=tmp / "out1",
                    cwd=tmp,
                    dry_run=False,
                    step_prefix="pex",
                )
                self.assertEqual(st, "failed")
                self.assertIn("can_submit=false", info["error"])

            # 2. Balance below --min-budget-cpu-min blocks cleanly
            with mock.patch.dict(os.environ, {"MOCK_USAGE": "low"}, clear=False):
                st, info, _ = run_flow._submit_seancer_job(
                    seancer_bin=str(seancer_shim),
                    job_kind="layout.calibre-pex@1",
                    inputs=[],
                    sets=[("extract", "rcc")],
                    run_id="r-low",
                    cfg={},
                    wait="10s",
                    fetch_mode="none",
                    fetch_dir=tmp / "out2",
                    cwd=tmp,
                    dry_run=False,
                    step_prefix="pex",
                    min_budget_cpu_min=100.0,
                )
                self.assertEqual(st, "failed")
                self.assertIn("below --min-budget-cpu-min", info["error"])

            # 3. Older client (usage rc=2) degrades gracefully and submits
            with mock.patch.dict(os.environ, {"MOCK_USAGE": "unsupported"}, clear=False):
                st, info, _ = run_flow._submit_seancer_job(
                    seancer_bin=str(seancer_shim),
                    job_kind="layout.calibre-pex@1",
                    inputs=[],
                    sets=[("extract", "rcc")],
                    run_id="r-old",
                    cfg={},
                    wait="10s",
                    fetch_mode="auto",
                    fetch_dir=tmp / "out3",
                    cwd=tmp,
                    dry_run=False,
                    step_prefix="pex",
                )
                self.assertEqual(st, "verified")
                self.assertTrue((tmp / "out3" / "raw.tar.gz").is_file())

            # 4. Verify verify --kind pex --submit forwards calibre.json default_extract=rcc
            root = tmp / "proj_pex"
            _make_minimal_repo(root)
            _write_lf(
                root / "project.yaml",
                "\n".join(
                    [
                        "schema: plain-analog-project/1",
                        "name: pex-sub",
                        "title: PEX Submit",
                        "toolchain: {}",
                        f"pdk: {{id: ext-demo, maturity: release, path: {pdk.as_posix()}}}",
                        "execution:",
                        f"  simulator: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: sim.spectre@1}}",
                        f"  drc: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.calibre-drc@1}}",
                        f"  lvs: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.calibre-lvs@1}}",
                        f"  pex: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.calibre-pex@1}}",
                        "paths: {runs: runs}",
                    ]
                )
                + "\n",
            )
            gds = tmp / "top.gds"
            gds.write_bytes(b"GDS")
            sch = tmp / "top.cdl"
            _write_lf(sch, ".SUBCKT top a b\n.ENDS\n")
            cmd_log.unlink(missing_ok=True)
            with mock.patch.dict(os.environ, {"MOCK_USAGE": "ok"}, clear=False):
                p_pex = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        str(SCRIPTS_DIR / "run_flow.py"),
                        "--root",
                        str(root),
                        "--json",
                        "verify",
                        "--kind",
                        "pex",
                        "--gds",
                        str(gds),
                        "--schematic",
                        str(sch),
                        "--top",
                        "top",
                        "--submit",
                        "--wait",
                        "10s",
                        "--run-id",
                        "ut-pex-rcc",
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(p_pex.returncode, 0, p_pex.stdout + p_pex.stderr)
                logged_cmds = [json.loads(ln) for ln in cmd_log.read_text(encoding="utf-8").splitlines()]
                run_cmds = [c for c in logged_cmds if "run" in c]
                self.assertTrue(run_cmds and "extract=rcc" in run_cmds[-1], logged_cmds)

            # 5. Verify sim --submit --allow-analyze --cleanup-raw removes raw.tar.gz after analysis
            analyze_py = tmp / "an.py"
            _write_lf(
                analyze_py,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "out_dir = Path(sys.argv[2])",
                        "out_dir.mkdir(parents=True, exist_ok=True)",
                        "(out_dir / 'metrics.json').write_text(json.dumps({'dc_gain_db': 42.0}), encoding='utf-8')",
                    ]
                )
                + "\n",
            )
            mock_toa_sim = tmp / "mock_toa_sim.py"
            _write_lf(
                mock_toa_sim,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        "out_dir = Path(args[args.index('-o') + 1])",
                        "out_dir.mkdir(parents=True, exist_ok=True)",
                        "(out_dir / 'input.scs').write_text('simulator lang=spectre\\n', encoding='utf-8')",
                        "run_json = {",
                        "  'top': 'input.scs', 'files': [],",
                        "  'simulator': {'results': 'results', 'format': 'psfascii'},",
                        f"  'analysis': {{'entry': {str(analyze_py)!r}}},",
                        "  'conditions': {'models': [{'file': 'm.scs', 'section': 'tt_5'}], 'options': {'temp': 27}}",
                        "}",
                        "(out_dir / 'toa-run.json').write_text(json.dumps(run_json), encoding='utf-8')",
                        "print(json.dumps({'kind': 'result', 'ok': True}))",
                    ]
                )
                + "\n",
            )
            toa_sim_shim = _make_shim(tmp / "bin", "toa", mock_toa_sim)
            cmd_log.unlink(missing_ok=True)
            with mock.patch.dict(os.environ, {"MOCK_USAGE": "ok"}, clear=False):
                p_sim = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        str(SCRIPTS_DIR / "run_flow.py"),
                        "--root",
                        str(root),
                        "--toa",
                        str(toa_sim_shim),
                        "--json",
                        "sim",
                        "--tpl",
                        "tpl_draft-demo",
                        "--submit",
                        "--wait",
                        "10s",
                        "--allow-analyze",
                        "--cleanup-raw",
                        "--run-id",
                        "ut-sim-clean",
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(p_sim.returncode, 0, p_sim.stdout + p_sim.stderr)
                sim_out = json.loads(p_sim.stdout)
                self.assertEqual(sim_out["status"], "verified")
                self.assertEqual(sim_out["metrics"], {"dc_gain_db": 42.0})
                self.assertEqual(sim_out.get("cleaned_raw_archives"), ["raw.tar.gz"])
                res_dir = Path(sim_out["run_dir"]) / "assemble" / "results"
                self.assertFalse((res_dir / "raw.tar.gz").exists())
                logged_cmds = [json.loads(ln) for ln in cmd_log.read_text(encoding="utf-8").splitlines()]
                sim_run_cmds = [c for c in logged_cmds if "run" in c]
                self.assertTrue(sim_run_cmds, logged_cmds)
                self.assertIn("corner=tt", sim_run_cmds[-1])
                self.assertIn("format=psfascii", sim_run_cmds[-1])
                self.assertIn("engine=aps", sim_run_cmds[-1])

    def test_seancer_pex_mode_batch_vs_pa_verify_mode(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-pexmode-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            root.mkdir()
            gds = tmp / "top.gds"
            gds.write_bytes(b"GDS")
            sch = tmp / "top.cdl"
            _write_lf(sch, ".SUBCKT top a b\n.ENDS\n")

            cmd_log = tmp / "seancer_pex_cmds.jsonl"
            mock_seancer_py = tmp / "mock_seancer_pex.py"
            _write_lf(
                mock_seancer_py,
                "\n".join(
                    [
                        "import json, sys",
                        "args = sys.argv[1:]",
                        f"with open({str(cmd_log)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "print(json.dumps({'ok': True, 'handle': 'h-pex', 'state': 'succeeded', 'verdict': 'pass'}))",
                    ]
                )
                + "\n",
            )
            seancer_shim = _make_shim(tmp / "bin", "seancer", mock_seancer_py)

            # 1. Seancer PEX with mode: batch and extract: rcc (handoff + live submit + --pex-mode rc override)
            _write_lf(
                root / "project.yaml",
                "\n".join(
                    [
                        "schema: plain-analog-project/1",
                        "name: pex-mode-test",
                        "title: PEX Mode Test",
                        "toolchain: {toa: '0.3.1', rnl: '0.7.0', laylark: '0.2'}",
                        "pdk: {id: mock-ext, maturity: release, path: ''}",
                        "execution:",
                        "  simulator: {backend: ngspice, command: ngspice}",
                        "  drc: {backend: pa-verify, command: pa-verify}",
                        "  lvs: {backend: pa-verify, command: pa-verify}",
                        f"  pex: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.calibre-pex@1, mode: batch, extract: rcc}}",
                        "paths: {runs: runs}",
                    ]
                )
                + "\n",
            )

            # Default handoff must not crash on execution.pex.mode=batch
            p_ho = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--json",
                    "verify",
                    "--kind",
                    "pex",
                    "--gds",
                    str(gds),
                    "--schematic",
                    str(sch),
                    "--top",
                    "top",
                    "--run-id",
                    "ut-pex-ho",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_ho.returncode, 2, p_ho.stdout + p_ho.stderr)
            ho_out = json.loads(p_ho.stdout)
            self.assertEqual(ho_out["status"], "handoff")
            self.assertEqual(ho_out["pex"]["mode"], "batch")
            self.assertEqual(ho_out["pex"]["extract"], "rcc")

            # Live --submit with --pex-mode rc overrides extract while keeping --mode batch
            p_sub = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--json",
                    "verify",
                    "--kind",
                    "pex",
                    "--gds",
                    str(gds),
                    "--schematic",
                    str(sch),
                    "--top",
                    "top",
                    "--pex-mode",
                    "rc",
                    "--submit",
                    "--skip-usage-check",
                    "--fetch",
                    "none",
                    "--run-id",
                    "ut-pex-sub",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_sub.returncode, 0, p_sub.stdout + p_sub.stderr)
            logged = [json.loads(ln) for ln in cmd_log.read_text(encoding="utf-8").splitlines()]
            self.assertIn("--mode", logged[-1])
            self.assertEqual(logged[-1][logged[-1].index("--mode") + 1], "batch")
            self.assertIn("extract=rc", logged[-1])

            # 2. pa-verify PEX allows c|rc and rejects rcc
            _write_lf(
                root / "project.yaml",
                "\n".join(
                    [
                        "schema: plain-analog-project/1",
                        "name: pex-mode-test",
                        "title: PEX Mode Test",
                        "toolchain: {toa: '0.3.1', rnl: '0.7.0', laylark: '0.2'}",
                        "pdk: {id: mock180, maturity: placeholder, path: ''}",
                        "execution:",
                        "  simulator: {backend: ngspice, command: ngspice}",
                        "  drc: {backend: pa-verify, command: pa-verify}",
                        "  lvs: {backend: pa-verify, command: pa-verify}",
                        "  pex: {backend: pa-verify, command: pa-verify, mode: rc}",
                        "paths: {runs: runs}",
                    ]
                )
                + "\n",
            )
            p_pv_ok = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--json",
                    "verify",
                    "--kind",
                    "pex",
                    "--gds",
                    str(gds),
                    "--dry-run",
                    "--run-id",
                    "ut-pv-rc",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_pv_ok.returncode, 0, p_pv_ok.stdout + p_pv_ok.stderr)
            pv_out = json.loads(p_pv_ok.stdout)
            self.assertEqual(pv_out["pex"]["mode"], "rc")

            p_pv_bad = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--json",
                    "verify",
                    "--kind",
                    "pex",
                    "--gds",
                    str(gds),
                    "--pex-mode",
                    "rcc",
                    "--dry-run",
                    "--run-id",
                    "ut-pv-rcc",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_pv_bad.returncode, 1, p_pv_bad.stdout + p_pv_bad.stderr)
            self.assertIn("Unsupported pa-verify PEX mode", p_pv_bad.stdout)

    def test_seancer_lvs_uses_schematic_top_not_subckt(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-lvs-top-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            root.mkdir()
            gds = tmp / "cell.gds"
            gds.write_bytes(b"GDS")
            sch = tmp / "cell.cdl"
            _write_lf(sch, ".SUBCKT sch_top a b\n.ENDS\n")

            cmd_log = tmp / "seancer_lvs_cmds.jsonl"
            mock_seancer_py = tmp / "mock_seancer_lvs.py"
            _write_lf(
                mock_seancer_py,
                "\n".join(
                    [
                        "import json, sys",
                        "args = sys.argv[1:]",
                        f"with open({str(cmd_log)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "print(json.dumps({'ok': True, 'handle': 'h-lvs', 'state': 'succeeded', 'verdict': 'pass'}))",
                    ]
                )
                + "\n",
            )
            seancer_shim = _make_shim(tmp / "bin", "seancer", mock_seancer_py)

            _write_lf(
                root / "project.yaml",
                "\n".join(
                    [
                        "schema: plain-analog-project/1",
                        "name: lvs-top-test",
                        "title: LVS Top Test",
                        "toolchain: {toa: '0.3.1', rnl: '0.7.0', laylark: '0.2'}",
                        "pdk: {id: mock-ext, maturity: release, path: ''}",
                        "execution:",
                        "  simulator: {backend: ngspice, command: ngspice}",
                        "  drc: {backend: seancer, command: seancer}",
                        f"  lvs: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.calibre-lvs@1, format: cdl}}",
                        "  pex: {backend: seancer, command: seancer}",
                        "paths: {runs: runs}",
                    ]
                )
                + "\n",
            )
            p_lvs = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--json",
                    "verify",
                    "--kind",
                    "lvs",
                    "--gds",
                    str(gds),
                    "--schematic",
                    str(sch),
                    "--top",
                    "lay_top",
                    "--subckt",
                    "sch_top",
                    "--submit",
                    "--skip-usage-check",
                    "--fetch",
                    "none",
                    "--run-id",
                    "ut-lvs-schtop",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_lvs.returncode, 0, p_lvs.stdout + p_lvs.stderr)
            logged = [json.loads(ln) for ln in cmd_log.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(logged)
            args_list = logged[-1]
            self.assertIn("top=lay_top", args_list)
            self.assertIn("schematic_top=sch_top", args_list)
            self.assertNotIn("subckt=sch_top", args_list)

    def test_sim_analyze_no_pycache_pollution(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-nopyc-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            root.mkdir()
            tbn_dir = root / "toa-lib" / ("tbn_" + "a" * 40)
            tbn_dir.mkdir(parents=True)
            _write_lf(tbn_dir / "helper_mod.py", "GAIN_DB = 55.0\n")
            analyze_py = tbn_dir / "analyze.py"
            _write_lf(
                analyze_py,
                "\n".join(
                    [
                        "import json, os, sys",
                        "from pathlib import Path",
                        "sys.path.insert(0, str(Path(__file__).resolve().parent))",
                        "import helper_mod",
                        "out_dir = Path(sys.argv[2])",
                        "out_dir.mkdir(parents=True, exist_ok=True)",
                        "payload = {",
                        "  'gain_db': helper_mod.GAIN_DB,",
                        "  'dont_write_bytecode': sys.dont_write_bytecode,",
                        "  'env_flag': os.environ.get('PYTHONDONTWRITEBYTECODE'),",
                        "}",
                        "(out_dir / 'metrics.json').write_text(json.dumps(payload), encoding='utf-8')",
                    ]
                )
                + "\n",
            )

            mock_toa_py = tmp / "mock_toa.py"
            _write_lf(
                mock_toa_py,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        "out_dir = Path(args[args.index('-o') + 1])",
                        "out_dir.mkdir(parents=True, exist_ok=True)",
                        "(out_dir / 'top.cir').write_text('* top\\n.end\\n', encoding='utf-8')",
                        "run_json = {",
                        "  'top': 'top.cir',",
                        "  'simulator': {'results': 'results'},",
                        f"  'analysis': {{'entry': {str(analyze_py)!r}}},",
                        "}",
                        "(out_dir / 'toa-run.json').write_text(json.dumps(run_json), encoding='utf-8')",
                        "print(json.dumps({'kind': 'result', 'ok': True}))",
                    ]
                )
                + "\n",
            )
            mock_ng_py = tmp / "mock_ngspice.py"
            _write_lf(mock_ng_py, "import sys\nsys.exit(0)\n")
            toa_shim = _make_shim(tmp / "bin", "toa", mock_toa_py)
            ng_shim = _make_shim(tmp / "bin", "ngspice", mock_ng_py)

            _write_lf(
                root / "project.yaml",
                "\n".join(
                    [
                        "schema: plain-analog-project/1",
                        "name: nopyc-test",
                        "title: No Pycache Test",
                        "toolchain: {toa: '0.3.1', rnl: '0.7.0', laylark: '0.2'}",
                        "pdk: {id: mock180, maturity: placeholder, path: ''}",
                        "execution:",
                        f"  simulator: {{backend: ngspice, command: {ng_shim.as_posix()}, flags: ['-b']}}",
                        "  drc: {backend: pa-verify, command: pa-verify}",
                        "  lvs: {backend: pa-verify, command: pa-verify}",
                        "  pex: {backend: pa-verify, command: pa-verify, mode: rc}",
                        "paths: {runs: runs}",
                    ]
                )
                + "\n",
            )
            env_clear = dict(os.environ)
            env_clear.pop("PYTHONDONTWRITEBYTECODE", None)
            p_sim = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--toa",
                    str(toa_shim),
                    "--json",
                    "sim",
                    "--tpl",
                    "tpl_draft-nopyc",
                    "--allow-analyze",
                    "--run-id",
                    "ut-nopyc",
                ],
                capture_output=True,
                text=True,
                env=env_clear,
            )
            self.assertEqual(p_sim.returncode, 0, p_sim.stdout + p_sim.stderr)
            out = json.loads(p_sim.stdout)
            self.assertEqual(out["status"], "verified")
            self.assertEqual(out["metrics"]["gain_db"], 55.0)
            self.assertTrue(out["metrics"]["dont_write_bytecode"])
            self.assertEqual(out["metrics"]["env_flag"], "1")
            an_step = next(s for s in out["steps"] if s["step"] == "analyze")
            self.assertEqual(an_step["cmd"][1], "-B")
            self.assertFalse((tbn_dir / "__pycache__").exists())

    def test_layout_max_check_work_passthrough(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-mcw-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            _make_minimal_repo(root, toa_lib="lib")
            _write_lf(
                root / "project.yaml",
                "\n".join(
                    [
                        "schema: plain-analog-project/1",
                        "name: mcw-test",
                        "title: Max Check Work Test",
                        "toolchain: {toa: '0.3.1', rnl: '0.7.0', laylark: '0.2'}",
                        "pdk: {id: mock180, maturity: placeholder, path: ''}",
                        "execution:",
                        "  layout: {max_check_work: 250000}",
                        "  simulator: {backend: ngspice, command: ngspice}",
                        "  drc: {backend: pa-verify, command: pa-verify}",
                        "  lvs: {backend: pa-verify, command: pa-verify}",
                        "  pex: {backend: pa-verify, command: pa-verify, mode: rc}",
                        "paths: {toa_lib: lib, runs: runs}",
                    ]
                )
                + "\n",
            )
            lay_dir = root / "lib" / "lay_draft-mcw"
            _write_lf(lay_dir / "toa.yaml", "toa: 1\ntype: lay\ntitle: MCW\nlicense: MIT\n")
            _write_lf(lay_dir / "lay.yaml", "kind: laylark\n")

            mock_toa_py = tmp / "mock_toa.py"
            _write_lf(mock_toa_py, "import json\nprint(json.dumps({'kind': 'result', 'ok': True}))\n")
            toa_shim = _make_shim(tmp / "bin", "toa", mock_toa_py)

            # 1. From project.yaml execution.layout.max_check_work
            p_cfg = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--toa",
                    str(toa_shim),
                    "--json",
                    "layout",
                    "--lay",
                    "lay_draft-mcw",
                    "--dry-run",
                    "--run-id",
                    "ut-mcw-cfg",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_cfg.returncode, 0, p_cfg.stdout + p_cfg.stderr)
            out_cfg = json.loads(p_cfg.stdout)
            steps_cfg = {s["step"]: s["cmd"] for s in out_cfg["steps"]}
            self.assertNotIn("--max-check-work", steps_cfg["laylark_check_deep"])
            self.assertEqual(
                steps_cfg["laylark_build_full"][steps_cfg["laylark_build_full"].index("--max-check-work") + 1],
                "250000",
            )
            self.assertEqual(
                steps_cfg["laylark_assert_replay"][steps_cfg["laylark_assert_replay"].index("--max-check-work") + 1],
                "250000",
            )

            # 2. CLI --max-check-work overrides project.yaml
            p_cli = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--toa",
                    str(toa_shim),
                    "--json",
                    "layout",
                    "--lay",
                    "lay_draft-mcw",
                    "--max-check-work",
                    "900000",
                    "--dry-run",
                    "--run-id",
                    "ut-mcw-cli",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_cli.returncode, 0, p_cli.stdout + p_cli.stderr)
            out_cli = json.loads(p_cli.stdout)
            steps_cli = {s["step"]: s["cmd"] for s in out_cli["steps"]}
            self.assertEqual(
                steps_cli["laylark_build_full"][steps_cli["laylark_build_full"].index("--max-check-work") + 1],
                "900000",
            )
            self.assertEqual(
                steps_cli["laylark_assert_replay"][steps_cli["laylark_assert_replay"].index("--max-check-work") + 1],
                "900000",
            )

    def test_canonical_pdk_slot_and_legacy_native_mount(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-pdkslot-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            _make_minimal_repo(root, toa_lib="lib")

            # PDK A: top-level laylark_root in pdk.json pointing to backend/laylark
            pdk_a = tmp / "pdk_a"
            (pdk_a / "backend" / "laylark").mkdir(parents=True)
            _write_lf(pdk_a / "pdk.json", json.dumps({"schema": "plain-analog-pdk/1", "laylark_root": "backend/laylark"}) + "\n")
            self.assertEqual(run_flow.resolve_laylark_pdk_root(pdk_a), (pdk_a / "backend" / "laylark").resolve())

            # PDK B: no pdk.json, .lyk files directly under backend/laylark alongside backend/laylark/native
            pdk_b = tmp / "pdk_b"
            _write_lf(pdk_b / "backend" / "laylark" / "tech.lyk", "# tech\n")
            (pdk_b / "backend" / "laylark" / "native").mkdir(parents=True)
            self.assertEqual(run_flow.resolve_laylark_pdk_root(pdk_b), (pdk_b / "backend" / "laylark").resolve())
            self.assertEqual(run_flow.resolve_laylark_native_root(pdk_b), (pdk_b / "backend" / "laylark" / "native").resolve())

            lay_dir = root / "lib" / "lay_draft-canon"
            _write_lf(lay_dir / "toa.yaml", "toa: 1\ntype: lay\ntitle: Canon\nlicense: MIT\n")
            _write_lf(lay_dir / "lay.yaml", "kind: laylark\nuses:\n  pdk: external\n")

            mock_toa_py = tmp / "mock_toa.py"
            _write_lf(mock_toa_py, "import json\nprint(json.dumps({'kind': 'result', 'ok': True}))\n")
            toa_shim = _make_shim(tmp / "bin", "toa", mock_toa_py)

            p = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--pdk",
                    str(pdk_a),
                    "--toa",
                    str(toa_shim),
                    "--json",
                    "layout",
                    "--lay",
                    "lay_draft-canon",
                    "--dry-run",
                    "--run-id",
                    "ut-canon-pdk",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            out = json.loads(p.stdout)
            asm_cmd = out["steps"][0]["cmd"]
            self.assertIn(f"pdk={(pdk_a / 'backend' / 'laylark').resolve()}", asm_cmd)
            self.assertFalse(any(tok.startswith("native=") for tok in asm_cmd))

    def test_ngspice_auto_sets_spice_scripts_from_prefix(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-spinit-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            root.mkdir()
            prefix_dir = tmp / "pa_prefix"
            scripts_dir = prefix_dir / "share" / "ngspice" / "scripts"
            scripts_dir.mkdir(parents=True)
            _write_lf(scripts_dir / "spinit", "* mock spinit\n")

            seen_log = tmp / "seen_spice_scripts.jsonl"
            mock_ng_py = tmp / "mock_ngspice.py"
            _write_lf(
                mock_ng_py,
                "\n".join(
                    [
                        "import json, os, sys",
                        f"with open({str(seen_log)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps({'SPICE_SCRIPTS': os.environ.get('SPICE_SCRIPTS')}) + '\\n')",
                        "sys.exit(0)",
                    ]
                )
                + "\n",
            )
            mock_toa_py = tmp / "mock_toa.py"
            _write_lf(
                mock_toa_py,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        "out_dir = Path(args[args.index('-o') + 1])",
                        "out_dir.mkdir(parents=True, exist_ok=True)",
                        "(out_dir / 'top.cir').write_text('* top\\n.end\\n', encoding='utf-8')",
                        "run_json = {'top': 'top.cir', 'simulator': {'results': 'results'}}",
                        "(out_dir / 'toa-run.json').write_text(json.dumps(run_json), encoding='utf-8')",
                        "print(json.dumps({'kind': 'result', 'ok': True}))",
                    ]
                )
                + "\n",
            )
            ng_shim = _make_shim(prefix_dir / "bin", "ngspice", mock_ng_py)
            toa_shim = _make_shim(prefix_dir / "bin", "toa", mock_toa_py)

            _write_lf(
                root / "project.yaml",
                "\n".join(
                    [
                        "schema: plain-analog-project/1",
                        "name: spinit-test",
                        "title: Spinit Test",
                        "toolchain: {toa: '0.3.1', rnl: '0.7.0', laylark: '0.2'}",
                        "pdk: {id: mock180, maturity: placeholder, path: ''}",
                        "execution:",
                        "  simulator: {backend: ngspice, command: ngspice, flags: ['-b']}",
                        "  drc: {backend: pa-verify, command: pa-verify}",
                        "  lvs: {backend: pa-verify, command: pa-verify}",
                        "  pex: {backend: pa-verify, command: pa-verify, mode: rc}",
                        "paths: {runs: runs}",
                    ]
                )
                + "\n",
            )

            # 1. Auto-populates SPICE_SCRIPTS from --prefix when unset (isolate from parent PLAIN_ANALOG_HOME)
            env_clean = dict(os.environ)
            for k in ("SPICE_SCRIPTS", "PLAIN_ANALOG_HOME", "PLAIN_ANALOG_PRIVATE_PDK_HOME"):
                env_clean.pop(k, None)
            p1 = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--prefix",
                    str(prefix_dir),
                    "--json",
                    "sim",
                    "--tpl",
                    "tpl_draft-sp1",
                    "--run-id",
                    "ut-spinit-1",
                ],
                capture_output=True,
                text=True,
                env=env_clean,
            )
            self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)

            # 2. Auto-populates SPICE_SCRIPTS via ngspice executable parent.parent when --prefix is omitted
            _write_lf(
                root / "project.yaml",
                "\n".join(
                    [
                        "schema: plain-analog-project/1",
                        "name: spinit-test",
                        "title: Spinit Test",
                        "toolchain: {toa: '0.3.1', rnl: '0.7.0', laylark: '0.2'}",
                        "pdk: {id: mock180, maturity: placeholder, path: ''}",
                        "execution:",
                        f"  simulator: {{backend: ngspice, command: {ng_shim.as_posix()}, flags: ['-b']}}",
                        "  drc: {backend: pa-verify, command: pa-verify}",
                        "  lvs: {backend: pa-verify, command: pa-verify}",
                        "  pex: {backend: pa-verify, command: pa-verify, mode: rc}",
                        "paths: {runs: runs}",
                    ]
                )
                + "\n",
            )
            p2 = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--toa",
                    str(toa_shim),
                    "--json",
                    "sim",
                    "--tpl",
                    "tpl_draft-sp2",
                    "--run-id",
                    "ut-spinit-2",
                ],
                capture_output=True,
                text=True,
                env=env_clean,
            )
            self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)

            # 3. Preserves explicit SPICE_SCRIPTS when already set in environment
            explicit_scripts = str((tmp / "custom_spice_scripts").resolve())
            env_explicit = dict(env_clean)
            env_explicit["SPICE_SCRIPTS"] = explicit_scripts
            p3 = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--prefix",
                    str(prefix_dir),
                    "--json",
                    "sim",
                    "--tpl",
                    "tpl_draft-sp3",
                    "--run-id",
                    "ut-spinit-3",
                ],
                capture_output=True,
                text=True,
                env=env_explicit,
            )
            self.assertEqual(p3.returncode, 0, p3.stdout + p3.stderr)

            records = [json.loads(ln)["SPICE_SCRIPTS"] for ln in seen_log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(records, [str(scripts_dir.resolve()), str(scripts_dir.resolve()), explicit_scripts])

    def test_ngspice_merges_prefix_and_pdk_spinit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-spmerge-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            root.mkdir()
            prefix_dir = tmp / "pa_prefix"
            (prefix_dir / "share" / "ngspice" / "scripts").mkdir(parents=True)
            cm_file = prefix_dir / "lib" / "ngspice" / "digital.cm"
            cm_file.parent.mkdir(parents=True)
            cm_file.write_bytes(b"CM")
            _write_lf(
                prefix_dir / "share" / "ngspice" / "scripts" / "spinit",
                "* prefix spinit\ncodemodel ../lib/ngspice/digital.cm\n",
            )

            pdk_dir = tmp / "open_pdk"
            pdk_spinit = pdk_dir / "frontend" / "models" / "libs.tech" / "combined" / "spinit"
            _write_lf(pdk_spinit, "* PDK spinit\nset ngbehavior=hsa\nset ng_nomodcheck\n")

            seen_log = tmp / "seen_spinit.jsonl"
            mock_ng_py = tmp / "mock_ngspice_merge.py"
            _write_lf(
                mock_ng_py,
                "\n".join(
                    [
                        "import json, os, sys",
                        "from pathlib import Path",
                        "sd = os.environ.get('SPICE_SCRIPTS')",
                        "content = (Path(sd) / 'spinit').read_text(encoding='utf-8') if sd and (Path(sd) / 'spinit').is_file() else None",
                        f"with open({str(seen_log)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps({'SPICE_SCRIPTS': sd, 'content': content}) + '\\n')",
                        "sys.exit(0)",
                    ]
                )
                + "\n",
            )
            mock_toa_py = tmp / "mock_toa_merge.py"
            _write_lf(
                mock_toa_py,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        "out_dir = Path(args[args.index('-o') + 1])",
                        "out_dir.mkdir(parents=True, exist_ok=True)",
                        "(out_dir / 'top.cir').write_text('* top\\n.end\\n', encoding='utf-8')",
                        "run_json = {'top': 'top.cir', 'simulator': {'results': 'results'}}",
                        "(out_dir / 'toa-run.json').write_text(json.dumps(run_json), encoding='utf-8')",
                        "print(json.dumps({'kind': 'result', 'ok': True}))",
                    ]
                )
                + "\n",
            )
            _make_shim(prefix_dir / "bin", "ngspice", mock_ng_py)
            _make_shim(prefix_dir / "bin", "toa", mock_toa_py)

            _write_lf(
                root / "project.yaml",
                "\n".join(
                    [
                        "schema: plain-analog-project/1",
                        "name: spmerge-test",
                        "title: Spinit Merge Test",
                        "toolchain: {toa: '0.3.1', rnl: '0.7.0', laylark: '0.2'}",
                        "pdk: {id: open-pdk, maturity: release, path: ''}",
                        "execution:",
                        "  simulator: {backend: ngspice, command: ngspice, flags: ['-b']}",
                        "  drc: {backend: pa-verify, command: pa-verify}",
                        "  lvs: {backend: pa-verify, command: pa-verify}",
                        "  pex: {backend: pa-verify, command: pa-verify, mode: rc}",
                        "paths: {runs: runs}",
                    ]
                )
                + "\n",
            )

            env_clean = dict(os.environ)
            for k in ("SPICE_SCRIPTS", "PLAIN_ANALOG_HOME", "PLAIN_ANALOG_PRIVATE_PDK_HOME"):
                env_clean.pop(k, None)
            p = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--prefix",
                    str(prefix_dir),
                    "--pdk",
                    str(pdk_dir),
                    "--json",
                    "sim",
                    "--tpl",
                    "tpl_draft-merge",
                    "--run-id",
                    "ut-spmerge-1",
                ],
                capture_output=True,
                text=True,
                env=env_clean,
            )
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            out = json.loads(p.stdout)
            rec = json.loads(seen_log.read_text(encoding="utf-8").splitlines()[0])
            expected_merged = (Path(out["run_dir"]) / "assemble" / ".ngspice_scripts").resolve()
            self.assertEqual(Path(rec["SPICE_SCRIPTS"]).resolve(), expected_merged)
            merged_txt = rec["content"]
            self.assertIn(f"codemodel {cm_file.resolve().as_posix()}", merged_txt)
            self.assertIn("set ngbehavior=hsa", merged_txt)
            # PDK overrides must appear after prefix lines
            self.assertLess(merged_txt.index("codemodel"), merged_txt.index("set ngbehavior=hsa"))

            # Activated env.ps1/env.sh case: SPICE_SCRIPTS already points to <prefix>/share/ngspice/scripts
            # Must STILL merge prefix + PDK spinit so PDK directives (set ngbehavior=hsa) are never dropped!
            env_activated = dict(env_clean)
            env_activated["PLAIN_ANALOG_HOME"] = str(prefix_dir)
            env_activated["SPICE_SCRIPTS"] = str((prefix_dir / "share" / "ngspice" / "scripts").resolve())
            p_act = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--pdk",
                    str(pdk_dir),
                    "--json",
                    "sim",
                    "--tpl",
                    "tpl_draft-merge-act",
                    "--run-id",
                    "ut-spmerge-activated",
                ],
                capture_output=True,
                text=True,
                env=env_activated,
            )
            self.assertEqual(p_act.returncode, 0, p_act.stdout + p_act.stderr)
            out_act = json.loads(p_act.stdout)
            rec_act = json.loads(seen_log.read_text(encoding="utf-8").splitlines()[1])
            expected_merged_act = (Path(out_act["run_dir"]) / "assemble" / ".ngspice_scripts").resolve()
            self.assertEqual(Path(rec_act["SPICE_SCRIPTS"]).resolve(), expected_merged_act)
            self.assertIn(f"codemodel {cm_file.resolve().as_posix()}", rec_act["content"])
            self.assertIn("set ngbehavior=hsa", rec_act["content"])

            # Custom non-prefix SPICE_SCRIPTS override must remain untouched even when PDK spinit exists
            custom_user_scripts = tmp / "user_custom_scripts"
            _write_lf(custom_user_scripts / "spinit", "* user custom spinit\n")
            env_custom = dict(env_clean)
            env_custom["PLAIN_ANALOG_HOME"] = str(prefix_dir)
            env_custom["SPICE_SCRIPTS"] = str(custom_user_scripts.resolve())
            p_cust = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--pdk",
                    str(pdk_dir),
                    "--json",
                    "sim",
                    "--tpl",
                    "tpl_draft-merge-cust",
                    "--run-id",
                    "ut-spmerge-custom",
                ],
                capture_output=True,
                text=True,
                env=env_custom,
            )
            self.assertEqual(p_cust.returncode, 0, p_cust.stdout + p_cust.stderr)
            rec_cust = json.loads(seen_log.read_text(encoding="utf-8").splitlines()[2])
            self.assertEqual(Path(rec_cust["SPICE_SCRIPTS"]).resolve(), custom_user_scripts.resolve())
            self.assertEqual(rec_cust["content"], "* user custom spinit\n")

            # Also verify pdk.json capabilities.models.spinit discovery when no prefix spinit exists
            pdk_custom = tmp / "pdk_custom_spinit"
            custom_sp = pdk_custom / "custom_ng" / "spinit"
            _write_lf(custom_sp, "set ngbehavior=hsa\n")
            _write_lf(
                pdk_custom / "pdk.json",
                json.dumps({"schema": "plain-analog-pdk/1", "capabilities": {"models": {"spinit": "custom_ng/spinit"}}})
                + "\n",
            )
            self.assertEqual(run_flow._resolve_pdk_spinit(pdk_custom), custom_sp.resolve())
            only_pdk = run_flow._prepare_ngspice_scripts_dir(str(tmp / "no_prefix_ng"), None, pdk_custom, tmp / "sim_x")
            self.assertEqual(only_pdk, custom_sp.parent.resolve())

    def test_verify_pex_device_map_tar_extract_and_continue_on_drc_fail(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-f017-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            root.mkdir()
            gds = tmp / "blk.gds"
            gds.write_bytes(b"GDS")
            sch = tmp / "blk.cdl"
            _write_lf(sch, ".SUBCKT blk d g s b\nXM1 d g s b / nmos_macro w=4u l=0.5u\n.ENDS blk\n")
            dmap = tmp / "device_map.json"
            _write_lf(
                dmap,
                json.dumps(
                    {
                        "schema": "plain-analog-lvs-device-map/1",
                        "mappings": {
                            "nmos_macro": {"prefix": "M", "lvs_device": "nmos_lvs", "terminals": 4}
                        },
                    }
                )
                + "\n",
            )

            cmd_log = tmp / "seancer_f017.jsonl"
            mock_seancer_py = tmp / "mock_seancer_f017.py"
            _write_lf(
                mock_seancer_py,
                "\n".join(
                    [
                        "import io, json, sys, tarfile",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        f"with open({str(cmd_log)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "if 'result' in args:",
                        "    out_dir = Path(args[args.index('-o') + 1])",
                        "    out_dir.mkdir(parents=True, exist_ok=True)",
                        "    handle = args[args.index('result') + 1]",
                        "    if handle == 'h-pex':",
                        "        with tarfile.open(out_dir / 'pex.tar.gz', 'w:gz') as tf:",
                        "            for name, body in (('blk.pex.netlist', b'.subckt blk d g s b\\n.ends\\n'), ('blk.pex.netlist.pxi', b'c1 d s 1f\\n')):",
                        "                ti = tarfile.TarInfo(name=name)",
                        "                ti.size = len(body)",
                        "                tf.addfile(ti, io.BytesIO(body))",
                        "    print(json.dumps({'ok': True, 'outputs': {'archive': 'pex.tar.gz'}}))",
                        "    sys.exit(0)",
                        "if 'layout.calibre-drc@1' in args:",
                        "    print(json.dumps({'ok': True, 'handle': 'h-drc', 'state': 'succeeded', 'verdict': 'fail'}))",
                        "    sys.exit(0)",
                        "if 'layout.calibre-lvs@1' in args:",
                        "    print(json.dumps({'ok': True, 'handle': 'h-lvs', 'state': 'succeeded', 'verdict': 'pass'}))",
                        "    sys.exit(0)",
                        "if 'layout.calibre-pex@1' in args:",
                        "    print(json.dumps({'ok': True, 'handle': 'h-pex', 'state': 'succeeded', 'verdict': 'pass'}))",
                        "    sys.exit(0)",
                        "print(json.dumps({'ok': True}))",
                    ]
                )
                + "\n",
            )
            seancer_shim = _make_shim(tmp / "bin", "seancer", mock_seancer_py)

            _write_lf(
                root / "project.yaml",
                "\n".join(
                    [
                        "schema: plain-analog-project/1",
                        "name: f017-test",
                        "title: F017 Test",
                        "toolchain: {toa: '0.3.1', rnl: '0.7.0', laylark: '0.2'}",
                        "pdk: {id: ext-pdk, maturity: release, path: ''}",
                        "execution:",
                        "  simulator: {backend: ngspice, command: ngspice}",
                        f"  drc: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.calibre-drc@1}}",
                        f"  lvs: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.calibre-lvs@1, format: cdl}}",
                        f"  pex: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.calibre-pex@1, mode: batch, extract: rcc}}",
                        "paths: {runs: runs}",
                    ]
                )
                + "\n",
            )

            # 1. --kind pex applies device_map.json and safely extracts pex.tar.gz
            p_pex = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--json",
                    "verify",
                    "--kind",
                    "pex",
                    "--gds",
                    str(gds),
                    "--schematic",
                    str(sch),
                    "--device-map",
                    str(dmap),
                    "--top",
                    "blk",
                    "--submit",
                    "--skip-usage-check",
                    "--run-id",
                    "ut-f017-pex",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_pex.returncode, 0, p_pex.stdout + p_pex.stderr)
            out_pex = json.loads(p_pex.stdout)
            self.assertEqual(out_pex["status"], "verified")
            self.assertEqual(out_pex["pex"]["device_map"]["rewritten_instances"], 1)
            self.assertEqual(sorted(out_pex["pex"]["extracted_pex"]), ["blk.pex.netlist", "blk.pex.netlist.pxi"])
            mapped_cdl = Path(out_pex["pex"]["device_map"]["output"])
            self.assertIn("M1 d g s b nmos_lvs w=4u l=0.5u", mapped_cdl.read_text(encoding="utf-8"))
            logged_pex = [json.loads(ln) for ln in cmd_log.read_text(encoding="utf-8").splitlines()]
            pex_run_cmd = next(c for c in logged_pex if "layout.calibre-pex@1" in c)
            self.assertIn(f"schematic={mapped_cdl}", pex_run_cmd)
            self.assertTrue((Path(out_pex["pex"]["extracted_pex_dir"]) / "blk.pex.netlist").is_file())

            # 2. Default --kind all stops after DRC failure (lvs and pex remain None)
            p_stop = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--json",
                    "verify",
                    "--kind",
                    "all",
                    "--gds",
                    str(gds),
                    "--schematic",
                    str(sch),
                    "--device-map",
                    str(dmap),
                    "--top",
                    "blk",
                    "--submit",
                    "--skip-usage-check",
                    "--run-id",
                    "ut-f017-stop",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_stop.returncode, 1, p_stop.stdout + p_stop.stderr)
            out_stop = json.loads(p_stop.stdout)
            self.assertEqual(out_stop["drc"]["status"], "failed")
            self.assertIsNone(out_stop["lvs"])
            self.assertIsNone(out_stop["pex"])

            # 3. --continue-on-drc-fail runs LVS + PEX with mapped CDL while preserving DRC failure overall
            p_cont = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--json",
                    "verify",
                    "--kind",
                    "all",
                    "--gds",
                    str(gds),
                    "--schematic",
                    str(sch),
                    "--device-map",
                    str(dmap),
                    "--top",
                    "blk",
                    "--submit",
                    "--skip-usage-check",
                    "--continue-on-drc-fail",
                    "--run-id",
                    "ut-f017-cont",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_cont.returncode, 1, p_cont.stdout + p_cont.stderr)
            out_cont = json.loads(p_cont.stdout)
            self.assertTrue(out_cont.get("continue_on_drc_fail"))
            self.assertEqual(out_cont["status"], "failed")
            self.assertFalse(out_cont["ok"])
            self.assertEqual(out_cont["drc"]["status"], "failed")
            self.assertEqual(out_cont["lvs"]["status"], "verified")
            self.assertEqual(out_cont["pex"]["status"], "verified")
            self.assertEqual(sorted(out_cont["pex"]["extracted_pex"]), ["blk.pex.netlist", "blk.pex.netlist.pxi"])

            # 4. Path traversal guard on pex.tar.gz
            bad_tar = tmp / "evil_pex.tar.gz"
            with tarfile.open(bad_tar, "w:gz") as tf:
                ti = tarfile.TarInfo(name="../escape.sp")
                body = b"bad"
                ti.size = len(body)
                tf.addfile(ti, io.BytesIO(body))
            with self.assertRaises(ValueError):
                run_flow._safe_extract_tar_gz(bad_tar, tmp / "extract_dest")

    def test_device_map_product_and_perimeter_transforms(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-prodperim-") as td:
            tmp = Path(td)
            src_cdl = tmp / "devs.cdl"
            _write_lf(
                src_cdl,
                "\n".join(
                    [
                        "* product and perimeter param_transforms tests",
                        ".SUBCKT top a b c d vss",
                        "XC1 a b / cap_si w=2u l=10u",
                        "XC2 b c / cap_um w=2 l=10",
                        "XD1 c vss / dio_inputs w=2 l=5 m=3",
                        "XC3 d vss / cap_keep w=2u l=10u A=99p P=88u",
                        "XC4 a vss / cap_missing w=2u",
                        ".ENDS top",
                    ]
                )
                + "\n",
            )
            dmap = tmp / "device_map.json"
            _write_lf(
                dmap,
                json.dumps(
                    {
                        "schema": "plain-analog-lvs-device-map/1",
                        "mappings": {
                            "cap_si": {
                                "prefix": "C",
                                "lvs_device": "mim_lvs",
                                "terminals": 2,
                                "drop_params": ["w", "l"],
                                "param_transforms": [
                                    {"op": "product", "out": "A", "a": "w", "b": "l", "scale": 1.0, "unit": "p"},
                                    {"op": "perimeter", "out": "P", "a": "w", "b": "l", "scale": 1.0, "unit": "u"},
                                ],
                            },
                            "cap_um": {
                                "prefix": "C",
                                "lvs_device": "mim_lvs",
                                "terminals": 2,
                                "param_transforms": [
                                    {"op": "product", "out": "A", "a": "w", "b": "l", "scale": 1e-12},
                                    {"op": "perimeter", "out": "P", "inputs": ["w", "l"], "scale": 1e-6},
                                ],
                            },
                            "dio_inputs": {
                                "prefix": "D",
                                "lvs_device": "ndio_lvs",
                                "terminals": 2,
                                "param_transforms": [
                                    {"op": "product", "out": "A", "inputs": ["w", "l", "m"], "scale": 1e-12},
                                    {"op": "perimeter", "out": "P", "a": "w", "b": "l", "scale": 1e-6},
                                ],
                            },
                            "cap_keep": {
                                "prefix": "C",
                                "lvs_device": "mim_lvs",
                                "terminals": 2,
                                "param_transforms": [
                                    {"op": "product", "out": "A", "a": "w", "b": "l", "scale": 1.0, "overwrite": False},
                                    {"op": "perimeter", "out": "P", "a": "w", "b": "l", "scale": 1.0, "unit": "u", "overwrite": True},
                                ],
                            },
                            "cap_missing": {
                                "prefix": "C",
                                "lvs_device": "mim_lvs",
                                "terminals": 2,
                                "param_transforms": [
                                    {"op": "product", "out": "A", "a": "w", "b": "l", "scale": 1.0},
                                    {"op": "perimeter", "out": "P", "a": "w", "b": "l", "scale": 1.0},
                                ],
                            },
                        },
                    },
                    indent=2,
                )
                + "\n",
            )
            out_cdl = tmp / "devs_mapped.cdl"
            res = run_flow._apply_lvs_device_map(src_cdl, dmap, out_cdl, lvs_format="cdl")
            self.assertEqual(res["rewritten_instances"], 5)
            lines = out_cdl.read_text(encoding="utf-8").splitlines()
            # 2u * 10u = 20p; 2*(2u+10u) = 24u (evaluated before drop_params)
            self.assertIn("C1 a b mim_lvs A=20p P=24u", lines)
            # Bare um values converted via scale=1e-12 (area m^2) and scale=1e-6 (perimeter m)
            self.assertIn("C2 b c mim_lvs w=2 l=10 A=2e-11 P=2.4e-05", lines)
            # N-operand product via inputs=[w, l, m]: 2 * 5 * 3 * 1e-12 = 3e-11; perimeter 2*(2+5)*1e-6 = 1.4e-05
            self.assertIn("D1 c vss ndio_lvs w=2 l=5 m=3 A=3e-11 P=1.4e-05", lines)
            # overwrite=False preserves A=99p, overwrite=True replaces P=88u with P=24u
            self.assertIn("C3 d vss mim_lvs w=2u l=10u A=99p P=24u", lines)
            # Missing operand 'l' safely skipped without error
            self.assertIn("C4 a vss mim_lvs w=2u", lines)


if __name__ == "__main__":
    unittest.main()
