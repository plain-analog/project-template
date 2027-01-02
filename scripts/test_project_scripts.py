#!/usr/bin/env python3
"""Stdlib unit tests for scripts/check_project.py and scripts/run_flow.py."""

from __future__ import annotations

import io
import json
import os
import re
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

    def test_execution_layout_validation_and_stub_pack_detection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-stub-chk-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            _make_minimal_repo(root)
            # Re-write project.yaml cleanly with execution.layout inside execution block
            _write_lf(
                root / "project.yaml",
                "\n".join(
                    [
                        "schema: plain-analog-project/1",
                        "name: stub-chk",
                        "title: Stub Check",
                        "toolchain: {toa: '0.3.3', rnl: '0.7.0', laylark: '0.2'}",
                        "pdk: {id: stub-pdk, maturity: release, path: ''}",
                        "execution:",
                        "  layout: {backend: seancer, command: seancer, job_type: layout.laylark-build@1}",
                        "  simulator: {backend: seancer, command: seancer, job_type: sim.spectre@1}",
                        "  drc: {backend: seancer, command: seancer, job_type: layout.calibre-drc@1}",
                        "  lvs: {backend: seancer, command: seancer, job_type: layout.calibre-lvs@1}",
                        "  pex: {backend: seancer, command: seancer, job_type: layout.calibre-pex@1}",
                        "paths: {toa_lib: toa-lib}",
                    ]
                )
                + "\n",
            )
            lay_dir = root / "toa-lib" / "lay_draft-s1"
            _write_lf(lay_dir / "toa.yaml", "toa: 1\nname: s1\n")
            _write_lf(lay_dir / "lay.yaml", "kind: laylark\nuses:\n  pdk: external\n")

            stub_pdk = tmp / "stub-pdk"
            _write_lf(
                stub_pdk / "pdk.json",
                json.dumps(
                    {
                        "schema": "plain-analog-pdk/1",
                        "id": "stub-pdk",
                        "pack_kind": "stub",
                        "maturity": "placeholder",
                        "capabilities": {
                            "layout": {
                                "laylark_root": "backend/laylark/stub",
                                "laylark_entry": "tech.lyk",
                                "laylark_class": "StubTech",
                                "stub_api_sha256": "0" * 64,
                            }
                        },
                    }
                )
                + "\n",
            )
            _write_lf(stub_pdk / "devices.csv", "cell,model,terminals\nnch,nch_model,4\n")
            _write_lf(stub_pdk / "frontend" / "symbols" / "stub.rnl", '* @PACKAGE(name="pdk-stub")\n')
            _write_lf(stub_pdk / "stdcells" / "symbols.rnl", '* @PACKAGE(name="pdk-stub-std")\n')
            _write_lf(stub_pdk / "backend" / "laylark" / "stub" / "tech.lyk", "# stub tech\n")

            log_toa = tmp / "toa_stub_calls.jsonl"
            mock_toa = tmp / "mock_toa_stub.py"
            _write_lf(
                mock_toa,
                "\n".join(
                    [
                        "import json, sys",
                        "args = sys.argv[1:]",
                        f"with open({str(log_toa)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "if '--help' in args:",
                        "    print('toa verify TARGET... [--types [--mount SLOT=LAY|DIR]... [--rnl-path DIR]...]')",
                        "    sys.exit(0)",
                        "print(json.dumps({'kind': 'result', 'ok': True, 'errors': 0, 'warnings': 0, 'unchecked': []}))",
                    ]
                )
                + "\n",
            )
            toa_shim = _make_shim(tmp / "bin", "toa", mock_toa)

            res = check_project.check_repo(
                root, str(toa_shim), "__none__", "__none__", pdk_override=str(stub_pdk)
            )
            self.assertTrue(res["ok"], res["errors"])
            self.assertEqual(res["checks"]["project_yaml"]["pdk_pack_kind"], "stub")
            tv = res["checks"]["toa_verify"]
            self.assertEqual(tv["pdk_pack_kind"], "stub")
            stub_root = str((stub_pdk / "backend" / "laylark" / "stub").resolve())
            sym_root = str((stub_pdk / "frontend" / "symbols").resolve())
            std_root = str((stub_pdk / "stdcells").resolve())
            self.assertEqual(tv["mounts"], [f"pdk={stub_root}"])
            self.assertEqual(tv["rnl_paths"], [sym_root, std_root])
            calls = [json.loads(ln) for ln in log_toa.read_text(encoding="utf-8").splitlines()]
            self.assertIn(f"pdk={stub_root}", calls[1])
            self.assertIn(sym_root, calls[1])
            self.assertIn(std_root, calls[1])

            # Reject invalid execution.layout.backend
            _write_lf(
                root / "project.yaml",
                (root / "project.yaml").read_text(encoding="utf-8").replace("backend: seancer", "backend: bogus", 1),
            )
            bad = check_project.check_repo(
                root, "__none__", "__none__", "__none__", pdk_override=str(stub_pdk)
            )
            self.assertFalse(bad["ok"])
            self.assertTrue(any("execution.layout.backend" in e for e in bad["errors"]))

    def test_rnl_and_symbol_coverage_warnings_skips_and_strict_mode(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-rnlcov-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            _make_minimal_repo(root)

            # 1. ifc missing symbol.rnl
            ifc_miss = root / "toa-lib" / "ifc_draft-nosym"
            _write_lf(ifc_miss / "toa.yaml", "toa: 1\ntype: ifc\ntitle: NoSym\n")
            _write_lf(ifc_miss / "ifc.yaml", "module: nosym\npins:\n- {name: in, kind: analog}\n")

            # 2. ifc WITH symbol.rnl
            ifc_ok = root / "toa-lib" / "ifc_draft-withsym"
            _write_lf(ifc_ok / "toa.yaml", "toa: 1\ntype: ifc\ntitle: WithSym\n")
            _write_lf(ifc_ok / "ifc.yaml", "module: withsym\npins:\n- {name: in, kind: analog}\n")
            _write_lf(ifc_ok / "symbol.rnl", '@RNL(type="header") { @VERSION("0.4"); @PACKAGE(name="withsym", version="0.1"); }\n')

            # 3. ckt (form: transistor) missing @RNL -> must warn / error in strict
            ckt_tr_miss = root / "toa-lib" / "ckt_draft-tr-miss"
            _write_lf(ckt_tr_miss / "toa.yaml", "toa: 1\ntype: ckt\ntitle: TrMiss\n")
            _write_lf(
                ckt_tr_miss / "ckt.yaml",
                "ifc: ifc_draft-withsym\nsubckt: amp\nform: transistor\nfiles:\n  netlist: [amp.sp]\n",
            )
            _write_lf(ckt_tr_miss / "amp.sp", "* amp without rnl\n.subckt amp in\n.ends\n")

            # 4. ckt (form: extracted) and ckt (form: va) without @RNL -> MUST be skipped cleanly
            ckt_ext = root / "toa-lib" / "ckt_draft-pex"
            _write_lf(ckt_ext / "toa.yaml", "toa: 1\ntype: ckt\ntitle: Extracted\n")
            _write_lf(
                ckt_ext / "ckt.yaml",
                "ifc: ifc_draft-withsym\nsubckt: amp\nform: extracted\nfiles:\n  netlist: [amp_pex.sp]\n",
            )
            _write_lf(ckt_ext / "amp_pex.sp", "* parasitic netlist without rnl\n.subckt amp in\n.ends\n")

            ckt_va = root / "toa-lib" / "ckt_draft-va"
            _write_lf(ckt_va / "toa.yaml", "toa: 1\ntype: ckt\ntitle: BehavioralVA\n")
            _write_lf(
                ckt_va / "ckt.yaml",
                "ifc: ifc_draft-withsym\nsubckt: amp\nform: va\nfiles:\n  netlist: [amp.va]\n",
            )
            _write_lf(ckt_va / "amp.va", "module amp(in); endmodule\n")

            # 5. tbn missing @RNL -> must warn / error in strict
            tbn_miss = root / "toa-lib" / "tbn_draft-tb-miss"
            _write_lf(tbn_miss / "toa.yaml", "toa: 1\ntype: tbn\ntitle: TbMiss\n")
            _write_lf(
                tbn_miss / "tbn.yaml",
                "ifc: ifc_draft-withsym\nsocket: amp\nfiles:\n  netlist: [tb.sp]\n",
            )
            _write_lf(tbn_miss / "tb.sp", "* plain tb without rnl\nX0 in amp\n.end\n")

            # 6. tbn WITH @RNL -> must NOT trigger missing warning AND must NOT be sent to standalone rnl check
            tbn_ok = root / "toa-lib" / "tbn_draft-tb-ok"
            _write_lf(tbn_ok / "toa.yaml", "toa: 1\ntype: tbn\ntitle: TbOk\n")
            _write_lf(
                tbn_ok / "tbn.yaml",
                "ifc: ifc_draft-withsym\nsocket: amp\nfiles:\n  netlist: [tb_ok.sp]\n",
            )
            _write_lf(
                tbn_ok / "tb_ok.sp",
                '* tb with rnl\n* @RNL(type="header") { @VERSION("0.4"); @USE-PACKAGE(name="rnl-std-all", version="0.4"); }\nX0 in amp\n.end\n',
            )

            rnl_calls = tmp / "rnl_cov_calls.jsonl"
            mock_rnl = tmp / "mock_rnl_cov.py"
            _write_lf(
                mock_rnl,
                "\n".join(
                    [
                        "import json, sys",
                        f"with open({str(rnl_calls)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(sys.argv[1:]) + '\\n')",
                        "print('0 errors, 0 violations, 0 warnings, 0 hints')",
                    ]
                )
                + "\n",
            )
            rnl_shim = _make_shim(tmp / "bin", "rnl", mock_rnl)

            # Default mode: warnings only, ok=True; extracted & va skipped; tbn_ok not sent to standalone rnl check
            res_default = check_project.check_repo(root, "__none__", str(rnl_shim), "__none__")
            self.assertTrue(res_default["ok"], res_default["errors"])
            cov = res_default["checks"]["rnl_coverage"]
            self.assertFalse(cov["ok"])
            self.assertFalse(cov["strict"])
            self.assertEqual(cov["ifc_checked"], 2)
            self.assertEqual(cov["ckt_transistor_checked"], 1)
            self.assertEqual(cov["ckt_non_transistor_skipped"], 2)
            self.assertEqual(cov["tbn_checked"], 2)
            self.assertEqual(len(cov["missing"]), 3)
            self.assertTrue(any("ifc_draft-nosym" in w and "symbol.rnl" in w for w in res_default["warnings"]))
            self.assertTrue(any("ckt_draft-tr-miss/amp.sp" in w for w in res_default["warnings"]))
            self.assertTrue(any("tbn_draft-tb-miss/tb.sp" in w for w in res_default["warnings"]))
            self.assertFalse(any("ckt_draft-pex" in w or "ckt_draft-va" in w for w in res_default["warnings"]))
            self.assertFalse(any("tbn_draft-tb-ok" in w for w in res_default["warnings"]))
            # Verify tbn_draft-tb-ok/tb_ok.sp was NOT sent to standalone rnl check
            self.assertFalse(rnl_calls.exists(), "tbn netlist must not be sent to standalone rnl check")

            # Strict mode (--strict-rnl): promotes the exact 3 findings to errors (ok=False)
            res_strict = check_project.check_repo(root, "__none__", str(rnl_shim), "__none__", strict_rnl=True)
            self.assertFalse(res_strict["ok"])
            self.assertEqual(res_strict["warnings"], [])
            self.assertEqual(len(res_strict["errors"]), 3)
            self.assertTrue(res_strict["checks"]["rnl_coverage"]["strict"])

            # Format 3 dict-style library.rnl.json inside toa-lib with multiple entries checks every entry
            _write_lf(
                root / "toa-lib" / "library.rnl.json",
                json.dumps(
                    {
                        "format": 3,
                        "kind": "library",
                        "entries": ["ckt_draft-tr-miss/amp.sp", "tbn_draft-tb-ok/tb_ok.sp"],
                        "files": {
                            "ckt_draft-tr-miss/amp.sp": {"src": "ckt_draft-tr-miss/amp.sp", "format": "spice"},
                            "tbn_draft-tb-ok/tb_ok.sp": {"src": "tbn_draft-tb-ok/tb_ok.sp", "format": "spice"},
                        },
                    }
                )
                + "\n",
            )
            res_mf = check_project.check_repo(root, "__none__", str(rnl_shim), "__none__")
            self.assertTrue(res_mf["ok"], res_mf["errors"])
            calls = [json.loads(ln) for ln in rnl_calls.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(calls), 2)
            self.assertIn("ckt_draft-tr-miss/amp.sp", calls[0])
            self.assertIn("tbn_draft-tb-ok/tb_ok.sp", calls[1])

    def test_concrete_pdk_toa_binding_workspace_and_self_contained_skip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-pdktoa-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            _make_minimal_repo(root, toa_lib="toa-lib")

            pdk_hash = "lay_" + "d" * 40
            pdks_root = tmp / "pdks"
            pdk_dir = pdks_root / "demo-pdk"
            _write_lf(
                pdk_dir / "pdk.json",
                json.dumps(
                    {
                        "schema": "plain-analog-pdk/1",
                        "id": "demo-pdk",
                        "maturity": "placeholder",
                        "toa": {
                            "laylark_tech": pdk_hash,
                            "object_path": f"toa/{pdk_hash}",
                            "library_root": "toa",
                            "label": "demo-pdk-tech",
                        },
                    }
                )
                + "\n",
            )
            _write_lf(pdk_dir / "toa" / pdk_hash / "toa.yaml", "toa: 1\ntype: lay\ntitle: demo-pdk-tech\nlicense: MIT\n")
            _write_lf(pdk_dir / "toa" / pdk_hash / "lay.yaml", "kind: laylark\nlanguage: laylark_0_2\n")
            parent_list = pdks_root / "library.source.jsonl"
            _write_lf(
                parent_list,
                "\n".join(
                    [
                        json.dumps({"toa": "source/2"}),
                        json.dumps({"object": pdk_hash, "sources": [{"local": f"demo-pdk/toa/{pdk_hash}"}], "latest": True}),
                    ]
                )
                + "\n",
            )
            pdk_toa_list = pdk_dir / "toa" / "library.source.jsonl"
            _write_lf(
                pdk_toa_list,
                "\n".join(
                    [
                        json.dumps({"toa": "source/2"}),
                        json.dumps({"object": pdk_hash, "sources": [{"local": pdk_hash}], "latest": True}),
                    ]
                )
                + "\n",
            )
            _write_lf(pdk_dir / "backend" / "laylark" / "tech" / "tech.lyk", "# tech\n")

            lay_dir = root / "toa-lib" / "lay_draft-ota"
            _write_lf(
                lay_dir / "toa.yaml",
                f"toa: 1\ntype: lay\ntitle: OTA\nlicense: MIT\ndependencies:\n  toa:\n  - {pdk_hash}\n",
            )
            _write_lf(
                lay_dir / "lay.yaml",
                "\n".join(
                    [
                        "kind: laylark",
                        "language: laylark_0_2",
                        "uses:",
                        f"  pdk: {pdk_hash}",
                        "techmap:",
                        f"  Tech: {{abstract: false, source: {{object: {pdk_hash}, path: tech.lyk}}, bases: [BaseTech]}}",
                    ]
                )
                + "\n",
            )

            log_toa = tmp / "toa_pdktoa_calls.jsonl"
            mock_toa = tmp / "mock_toa_pdktoa.py"
            _write_lf(
                mock_toa,
                "\n".join(
                    [
                        "import json, sys",
                        "args = sys.argv[1:]",
                        f"with open({str(log_toa)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "if '--help' in args:",
                        "    print('toa verify TARGET... [--types [--mount SLOT=LAY|DIR]... [--rnl-path DIR]...]')",
                        "    sys.exit(0)",
                        "print(json.dumps({'kind': 'result', 'ok': True, 'errors': 0, 'warnings': 0, 'unchecked': []}))",
                    ]
                )
                + "\n",
            )
            toa_shim = _make_shim(tmp / "bin", "toa", mock_toa)

            # 1. Priority 1 (pdks v0.3.0): parent <pdks_root>/library.source.jsonl wins over nested <pdk>/toa/library.source.jsonl; NO --mount
            res_root = check_project.check_repo(
                root, str(toa_shim), "__none__", "__none__", pdk_override=str(pdk_dir)
            )
            self.assertTrue(res_root["ok"], res_root["errors"])
            tv_root = res_root["checks"]["toa_verify"]
            self.assertEqual(tv_root["mounts"], [])
            self.assertEqual(tv_root["workspaces"], [str(parent_list.resolve())])
            calls = [json.loads(ln) for ln in log_toa.read_text(encoding="utf-8").splitlines()]
            verify_root = calls[-1]
            self.assertIn("-w", verify_root)
            self.assertIn(str(parent_list.resolve()), verify_root)
            self.assertNotIn("--mount", verify_root)

            # 2. Priority 2 (legacy fallback): falls back to <pdk>/toa/library.source.jsonl when parent list is absent
            parent_list.unlink()
            res_leg = check_project.check_repo(
                root, str(toa_shim), "__none__", "__none__", pdk_override=str(pdk_dir)
            )
            self.assertTrue(res_leg["ok"], res_leg["errors"])
            self.assertEqual(res_leg["checks"]["toa_verify"]["workspaces"], [str(pdk_toa_list.resolve())])

            # 3. Priority 3 (standalone unpacked PDK): neither parent nor nested library.source.jsonl exists;
            #    falls back to -w <pdk>/toa directory resolved from pdk.json -> toa.{laylark_tech, object_path}
            pdk_toa_list.unlink()
            res_lone = check_project.check_repo(
                root, str(toa_shim), "__none__", "__none__", pdk_override=str(pdk_dir)
            )
            self.assertTrue(res_lone["ok"], res_lone["errors"])
            self.assertEqual(res_lone["checks"]["toa_verify"]["workspaces"], [str((pdk_dir / "toa").resolve())])
            self.assertEqual(res_lone["checks"]["toa_verify"]["mounts"], [])

            # 4. Self-contained library (bundles pdk_hash inside toa-lib): passes neither -w nor --mount
            _write_lf(root / "toa-lib" / pdk_hash / "toa.yaml", "toa: 1\ntype: lay\ntitle: demo-tech\nlicense: MIT\n")
            _write_lf(root / "toa-lib" / pdk_hash / "lay.yaml", "kind: laylark\nlanguage: laylark_0_2\n")
            res_self = check_project.check_repo(
                root, str(toa_shim), "__none__", "__none__", pdk_override=str(pdk_dir)
            )
            self.assertTrue(res_self["ok"], res_self["errors"])
            self.assertEqual(res_self["checks"]["toa_verify"]["workspaces"], [])
            self.assertEqual(res_self["checks"]["toa_verify"]["mounts"], [])
            calls_after = [json.loads(ln) for ln in log_toa.read_text(encoding="utf-8").splitlines()]
            self.assertNotIn("-w", calls_after[-1])
            self.assertNotIn("--mount", calls_after[-1])

    def test_repo_ota_5t_mock_strict_rnl_zero_errors_warnings(self) -> None:
        res = check_project.check_repo(REPO_ROOT, "__none__", "__none__", "__none__", strict_rnl=True)
        self.assertTrue(res["ok"], res["errors"])
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["warnings"], [])
        cov = res["checks"]["rnl_coverage"]
        self.assertTrue(cov["ok"])
        self.assertTrue(cov["strict"])
        self.assertEqual(cov["missing"], [])
        self.assertGreaterEqual(res["checks"]["toa_hygiene"]["objects_checked"], 9)

        ex_dir = REPO_ROOT / "examples" / "ota-5t-mock"
        ex_ga = ex_dir / ".gitattributes"
        self.assertTrue(ex_ga.is_file())
        self.assertEqual(ex_ga.read_bytes(), b"* -text\n")

        lib_src = ex_dir / "library.source.jsonl"
        self.assertTrue(lib_src.is_file())
        raw = lib_src.read_bytes()
        self.assertNotIn(b"\r", raw)
        recs = [json.loads(ln) for ln in raw.decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(recs[0], {"toa": "source/2"})
        objs = {r["object"]: r for r in recs[1:]}
        self.assertEqual(len(objs), 9)
        for required_obj in (
            "lay_d9a871c2c6b700746f41b89b8e07bf884bcaf3aa",
            "ckt_eed5b14121559a5059219a5aeacc9a4e2024c7f1",
            "lay_d80fcb77a85caa1f5519cebb726ee48bb996a495",
            "tpl_dbb9d4304c272893c24b467c6947d8bb9bdf6479",
            "evd_68469b73f9aba6e0505677f80d10ed9a0212f700",
        ):
            self.assertIn(required_obj, objs)
            self.assertTrue(objs[required_obj].get("latest"))
            local_path = objs[required_obj]["sources"][0]["local"]
            self.assertEqual(local_path, required_obj)
            self.assertNotIn("\\", local_path)

        # All 9 sidecar *.source.jsonl files must be published (no residual local sources, LF-only)
        sidecars = sorted(p for p in ex_dir.glob("*.source.jsonl") if p.name != "library.source.jsonl")
        self.assertEqual(len(sidecars), 9)
        for sc in sidecars:
            sc_bytes = sc.read_bytes()
            self.assertNotIn(b"\r", sc_bytes, f"CR byte in {sc.name}")
            for ln in sc_bytes.decode("utf-8").splitlines():
                if not ln.strip():
                    continue
                rec = json.loads(ln)
                for src in rec.get("sources") or []:
                    self.assertNotIn("local", src, f"Residual local source in {sc.name}: {rec}")
                    self.assertIn("git", src, f"Expected git source in {sc.name}: {rec}")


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

    def test_signoff_two_root_provenance_and_negative_cases(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-signoff2-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            root.mkdir()

            lay_id = "lay_" + "a" * 40
            ckt_a = "ckt_" + "1" * 40
            ifc_a = "ifc_" + "2" * 40
            ckt_b = "ckt_" + "3" * 40
            ifc_b = "ifc_" + "4" * 40
            ifc_other = "ifc_" + "9" * 40

            # Sealed layout declaring two source cells whose emitted GDS cell names differ from function names
            lay_dir = root / "toa-lib" / lay_id
            _write_lf(lay_dir / "toa.yaml", "toa: 1\ntype: lay\ntitle: DualRoot\nlicense: MIT\n")
            _write_lf(lay_dir / "src" / "main.lyk", "# two-root layout source\n")
            lay_yaml_valid = "\n".join(
                [
                    "kind: laylark",
                    "language: laylark_0_2",
                    "cells:",
                    f"  main.lyk:build_alpha: {{tech: Tech, ifc: {ifc_a}, ckt: {ckt_a}}}",
                    f"  main.lyk:build_beta: {{tech: Tech, ifc: {ifc_b}, ckt: {ckt_b}}}",
                ]
            ) + "\n"
            _write_lf(lay_dir / "lay.yaml", lay_yaml_valid)

            # Two sealed circuits (alpha_core, beta_core)
            ckt_a_dir = root / "toa-lib" / ckt_a
            _write_lf(ckt_a_dir / "toa.yaml", "toa: 1\ntype: ckt\ntitle: Alpha\nlicense: MIT\n")
            _write_lf(ckt_a_dir / "ckt.yaml", f"ifc: {ifc_a}\nsubckt: alpha_core\nform: transistor\nfiles:\n  netlist: [alpha.sp]\n")
            _write_lf(ckt_a_dir / "alpha.sp", ".SUBCKT alpha_core a b\nXM1 a b 0 0 / nmos_macro w=2u l=0.5u\n.ENDS alpha_core\n")

            ckt_b_dir = root / "toa-lib" / ckt_b
            _write_lf(ckt_b_dir / "toa.yaml", "toa: 1\ntype: ckt\ntitle: Beta\nlicense: MIT\n")
            _write_lf(ckt_b_dir / "ckt.yaml", f"ifc: {ifc_b}\nsubckt: beta_core\nform: transistor\nfiles:\n  netlist: [beta.sp]\n")
            _write_lf(ckt_b_dir / "beta.sp", ".SUBCKT beta_core x y\nXM1 x y 0 0 / nmos_macro w=4u l=0.5u\n.ENDS beta_core\n")

            dmap = root / "verification" / "lvs" / "device_map.json"
            _write_lf(
                dmap,
                json.dumps(
                    {
                        "schema": "plain-analog-lvs-device-map/1",
                        "mappings": {
                            "nmos_macro": {"prefix": "M", "lvs_device": "nmos_lvs", "terminals": 4}
                        },
                    },
                    indent=2,
                )
                + "\n",
            )

            # Build realistic two-root Laylark output + offline replay + toa lay assemble run dir
            lay_run_root = tmp / "lay_run"
            asm_dir = lay_run_root / "assemble"
            build_dir = lay_run_root / "out"
            asm_dir.mkdir(parents=True)
            build_dir.mkdir(parents=True)
            gds = build_dir / "layout.gds"
            gds.write_bytes(b"MOCK-DUAL-ROOT-GDS-BYTES-V1")
            gds_md5 = run_flow._file_md5(gds)
            gds_sha = run_flow._file_sha256(gds)

            _write_lf(asm_dir / "eval-config.json", json.dumps({"schema": "laylark.eval_config", "schema_version": "0.2"}) + "\n")
            lay_run_json = {
                "toa": "run/1",
                "kind": "layout",
                "draft": False,
                "target": lay_id,
                "written": [
                    {"path": "eval-config.json", "sha256": run_flow._file_sha256(asm_dir / "eval-config.json")}
                ],
                "input_coverage": [
                    {"root": lay_id, "rel": "main.lyk", "status": "sealed", "sha256": run_flow._file_sha256(lay_dir / "src" / "main.lyk")}
                ],
            }
            _write_lf(asm_dir / "toa-run.json", json.dumps(lay_run_json, indent=2) + "\n")

            def _make_manifest_and_evidence(
                *,
                gens: list[dict[str, object]] | None = None,
                override_gds_md5: str | None = None,
            ) -> None:
                eff_md5 = override_gds_md5 or gds_md5
                gen_alpha = {
                    "gen_id": "gen:0",
                    "final_strname": {"utf8": "ALPHA_GDS_TOP"},
                    "cell_source": {"root": lay_id, "file": "main.lyk", "cell": "build_alpha"},
                }
                gen_beta = {
                    "gen_id": "gen:1",
                    "final_strname": {"utf8": "BETA_GDS_TOP"},
                    "cell_source": {"root": lay_id, "file": "main.lyk", "cell": "build_beta"},
                }
                eff_gens = gens if gens is not None else [gen_alpha, gen_beta]
                out_roots = [
                    {"logical_root_id": "root:0", "gen_id": "gen:0", "final_strname": {"utf8": "ALPHA_GDS_TOP"}},
                    {"logical_root_id": "root:1", "gen_id": "gen:1", "final_strname": {"utf8": "BETA_GDS_TOP"}},
                ]
                sm_doc = {
                    "schema": "laylark.structure_manifest",
                    "schema_version": "0.2",
                    "gds_md5": eff_md5,
                    "gds_sha256": gds_sha if override_gds_md5 is None else "0" * 64,
                    "output_roots": out_roots,
                    "logical_roots": out_roots,
                    "generations": eff_gens,
                    "masters": [
                        {"final_strname": {"utf8": "ALPHA_GDS_TOP"}, "logical_generations": [gen_alpha]},
                        {"final_strname": {"utf8": "BETA_GDS_TOP"}, "logical_generations": [gen_beta]},
                    ],
                }
                ce_doc = {
                    "schema": "laylark.check_evidence",
                    "schema_version": "0.2",
                    "gds_md5": eff_md5,
                    "logical_roots": out_roots,
                    "generations": [{"gen_id": "gen:0"}, {"gen_id": "gen:1"}],
                }
                _write_lf(build_dir / "structure-manifest.json", json.dumps(sm_doc, indent=2) + "\n")
                _write_lf(build_dir / "check-evidence.json", json.dumps(ce_doc, indent=2) + "\n")
                ce_md5 = run_flow._file_md5(build_dir / "check-evidence.json")
                sm_md5 = run_flow._file_md5(build_dir / "structure-manifest.json")
                rep_doc = {
                    "schema": "laylark.check_report",
                    "schema_version": "0.2",
                    "check_level": "full",
                    "completed": True,
                    "tops": [
                        {
                            "completed": True,
                            "check_top": {"logical_root_id": "root:0", "final_strname": {"utf8": "ALPHA_GDS_TOP"}},
                            "inputs_md5": {"gds": eff_md5, "check_evidence": ce_md5},
                            "summary": {
                                "skipped_subcell_assertions": 0,
                                "state_counts": {"satisfied": 4, "violation": 0, "unchecked": 0, "waived": 0},
                            },
                        },
                        {
                            "completed": True,
                            "check_top": {"logical_root_id": "root:1", "final_strname": {"utf8": "BETA_GDS_TOP"}},
                            "inputs_md5": {"gds": eff_md5, "check_evidence": ce_md5},
                            "summary": {
                                "skipped_subcell_assertions": 0,
                                "state_counts": {"satisfied": 6, "violation": 0, "unchecked": 0, "waived": 0},
                            },
                        },
                    ],
                }
                _write_lf(build_dir / "check-report.json", json.dumps(rep_doc, indent=2) + "\n")
                _write_lf(lay_run_root / "replay-report.json", json.dumps(rep_doc, indent=2) + "\n")
                _write_lf(
                    build_dir / "eval-report.json",
                    json.dumps(
                        {
                            "schema": "laylark.eval_report",
                            "completed": True,
                            "outputs": {
                                "gds_md5": eff_md5,
                                "check_evidence_md5": ce_md5,
                                "structure_manifest_md5": sm_md5,
                            },
                        },
                        indent=2,
                    )
                    + "\n",
                )

            _make_manifest_and_evidence()

            # Mock toa ckt assemble writing valid toa-run.json with real SHA-256 written digests
            mock_toa_py = tmp / "mock_toa_signoff.py"
            _write_lf(
                mock_toa_py,
                "\n".join(
                    [
                        "import hashlib, json, os, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        "out_dir = Path(args[args.index('-o') + 1])",
                        "out_dir.mkdir(parents=True, exist_ok=True)",
                        "ckt_dir = Path(args[args.index('assemble') + 1])",
                        "ckt_id = ckt_dir.name",
                        "sp_files = sorted(ckt_dir.glob('*.sp'))",
                        "src_sp = sp_files[0]",
                        "subckt = 'alpha_core' if 'alpha' in src_sp.name else 'beta_core'",
                        "ifc_id = ('ifc_' + '2'*40) if subckt == 'alpha_core' else ('ifc_' + '4'*40)",
                        "body = src_sp.read_text(encoding='utf-8')",
                        "top_cdl = out_dir / 'input.cdl'",
                        "top_cdl.write_text(body, encoding='utf-8', newline='\\n')",
                        "sha = hashlib.sha256(top_cdl.read_bytes()).hexdigest()",
                        "if os.environ.get('MOCK_BAD_CKT_HASH') == '1':",
                        "    sha = '0' * 64",
                        "run_json = {",
                        "  'toa': 'run/1', 'kind': 'circuit', 'inputs': {'ckt': ckt_id}, 'subckt': subckt,",
                        "  'top': 'input.cdl', 'objects': [{'name': ckt_id, 'object': ckt_id}, {'name': ifc_id, 'object': ifc_id}],",
                        "  'written': [{'path': 'input.cdl', 'sha256': sha}],",
                        "}",
                        "(out_dir / 'toa-run.json').write_text(json.dumps(run_json, indent=2) + '\\n', encoding='utf-8')",
                        "print(json.dumps({'kind': 'result', 'ok': True}))",
                    ]
                )
                + "\n",
            )
            toa_shim = _make_shim(tmp / "bin", "toa", mock_toa_py)

            seancer_log = tmp / "seancer_signoff.jsonl"
            mock_seancer_py = tmp / "mock_seancer_signoff.py"
            _write_lf(
                mock_seancer_py,
                "\n".join(
                    [
                        "import json, sys",
                        "args = sys.argv[1:]",
                        f"with open({str(seancer_log)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "print(json.dumps({'ok': True, 'handle': 'h-signoff', 'state': 'succeeded', 'verdict': 'pass'}))",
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
                        "name: signoff-test",
                        "title: Signoff Test",
                        "toolchain: {toa: '0.3.3', rnl: '0.7.0', laylark: '0.2'}",
                        "pdk: {id: ext-pdk, maturity: release, path: ''}",
                        "execution:",
                        "  simulator: {backend: ngspice, command: ngspice}",
                        f"  drc: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.calibre-drc@1}}",
                        f"  lvs: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.calibre-lvs@1, format: cdl}}",
                        f"  pex: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.calibre-pex@1, mode: batch, extract: rcc}}",
                        "paths: {toa_lib: toa-lib, runs: runs}",
                    ]
                )
                + "\n",
            )

            def _run_signoff(
                top_name: str,
                ckt_ref: str,
                run_id: str,
                *,
                kind: str = "lvs",
                submit: bool = True,
                extra_args: list[str] | None = None,
                env_extra: dict[str, str] | None = None,
            ) -> subprocess.CompletedProcess[str]:
                cmd = [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--toa",
                    str(toa_shim),
                    "--json",
                    "verify",
                    "--signoff",
                    "--kind",
                    kind,
                    "--lay",
                    lay_id,
                    "--ckt",
                    ckt_ref,
                    "--gds",
                    str(gds),
                    "--top",
                    top_name,
                    "--build-dir",
                    str(build_dir),
                    "--run-id",
                    run_id,
                ]
                if submit:
                    cmd.extend(["--submit", "--skip-usage-check", "--fetch", "none"])
                if extra_args:
                    cmd.extend(extra_args)
                env = dict(os.environ)
                if env_extra:
                    env.update(env_extra)
                return subprocess.run(cmd, capture_output=True, text=True, env=env)

            # 1. Valid pairing A (emitted GDS name ALPHA_GDS_TOP != function build_alpha) -> PASS + shared CDL in LVS & PEX
            p_ok_a = _run_signoff("ALPHA_GDS_TOP", ckt_a, "so-ok-a", kind="all", submit=False)
            self.assertEqual(p_ok_a.returncode, 2, p_ok_a.stdout + p_ok_a.stderr)
            out_a = json.loads(p_ok_a.stdout)
            self.assertEqual(out_a["status"], "handoff")
            self.assertEqual(out_a["handoff_status"], "created")
            self.assertEqual(out_a["job_status"], "not_run")
            self.assertEqual(out_a["lvs_verdict"], "not_run")
            self.assertEqual(out_a["provenance"]["reference_origin"], "sealed_circuit_signoff")
            self.assertEqual(out_a["provenance"]["source_cell"], "main.lyk:build_alpha")
            self.assertEqual(out_a["provenance"]["interface"], ifc_a)
            self.assertEqual(out_a["provenance"]["gds_sha256"], gds_sha)
            self.assertIsNotNone(out_a["provenance"]["cdl_sha256"])
            # LVS and PEX handoffs share the exact same single derived mapped CDL bytes
            lvs_ho = json.loads(Path(out_a["lvs"]["handoff"]).read_text(encoding="utf-8"))
            pex_ho = json.loads(Path(out_a["pex"]["handoff"]).read_text(encoding="utf-8"))
            self.assertEqual(lvs_ho["schematic"], pex_ho["schematic"])
            self.assertEqual(lvs_ho["cdl_sha256"], pex_ho["cdl_sha256"])
            self.assertEqual(lvs_ho["cdl_sha256"], out_a["provenance"]["cdl_sha256"])

            # Valid pairing A with live submit -> verified + handoff_status=submitted, job_status=succeeded, lvs_verdict=match
            p_sub_a = _run_signoff("ALPHA_GDS_TOP", ckt_a, "so-sub-a", kind="lvs", submit=True)
            self.assertEqual(p_sub_a.returncode, 0, p_sub_a.stdout + p_sub_a.stderr)
            sub_a = json.loads(p_sub_a.stdout)
            self.assertEqual(sub_a["handoff_status"], "submitted")
            self.assertEqual(sub_a["job_status"], "succeeded")
            self.assertEqual(sub_a["lvs_verdict"], "match")

            # 2. Valid pairing B (emitted GDS name BETA_GDS_TOP != function build_beta) -> PASS
            p_ok_b = _run_signoff("BETA_GDS_TOP", ckt_b, "so-ok-b", kind="lvs", submit=True)
            self.assertEqual(p_ok_b.returncode, 0, p_ok_b.stdout + p_ok_b.stderr)
            out_b = json.loads(p_ok_b.stdout)
            self.assertEqual(out_b["provenance"]["source_cell"], "main.lyk:build_beta")
            self.assertEqual(out_b["provenance"]["interface"], ifc_b)
            self.assertEqual(out_b["lvs_verdict"], "match")

            # 3. Crossed pairings (ALPHA_GDS_TOP + ckt_b, and BETA_GDS_TOP + ckt_a) -> BOTH REJECTED before seancer runs
            prior_calls = len(seancer_log.read_text(encoding="utf-8").splitlines())
            p_cross_1 = _run_signoff("ALPHA_GDS_TOP", ckt_b, "so-cross-1")
            p_cross_2 = _run_signoff("BETA_GDS_TOP", ckt_a, "so-cross-2")
            self.assertEqual(p_cross_1.returncode, 1)
            self.assertIn("circuit mismatch", p_cross_1.stdout.lower())
            self.assertEqual(p_cross_2.returncode, 1)
            self.assertIn("circuit mismatch", p_cross_2.stdout.lower())
            self.assertEqual(len(seancer_log.read_text(encoding="utf-8").splitlines()), prior_calls)

            # 4. Missing gen_id rejected
            _make_manifest_and_evidence(
                gens=[
                    {"final_strname": {"utf8": "ALPHA_GDS_TOP"}, "cell_source": {"root": lay_id, "file": "main.lyk", "cell": "build_alpha"}},
                    {"gen_id": "gen:1", "final_strname": {"utf8": "BETA_GDS_TOP"}, "cell_source": {"root": lay_id, "file": "main.lyk", "cell": "build_beta"}},
                ]
            )
            p_miss_gen = _run_signoff("ALPHA_GDS_TOP", ckt_a, "so-miss-gen")
            self.assertEqual(p_miss_gen.returncode, 1)
            self.assertIn("missing 'gen_id'", p_miss_gen.stdout)

            # 5. Duplicate gen_id rejected
            _make_manifest_and_evidence(
                gens=[
                    {"gen_id": "gen:0", "final_strname": {"utf8": "ALPHA_GDS_TOP"}, "cell_source": {"root": lay_id, "file": "main.lyk", "cell": "build_alpha"}},
                    {"gen_id": "gen:0", "final_strname": {"utf8": "BETA_GDS_TOP"}, "cell_source": {"root": lay_id, "file": "main.lyk", "cell": "build_beta"}},
                ]
            )
            p_dup_gen = _run_signoff("ALPHA_GDS_TOP", ckt_a, "so-dup-gen")
            self.assertEqual(p_dup_gen.returncode, 1)
            self.assertIn("duplicate gen_id", p_dup_gen.stdout.lower())

            # Restore valid manifest
            _make_manifest_and_evidence()

            # 6. Unrelated interface in lay.yaml rejected
            _write_lf(
                lay_dir / "lay.yaml",
                lay_yaml_valid.replace(ifc_a, ifc_other),
            )
            p_bad_ifc = _run_signoff("ALPHA_GDS_TOP", ckt_a, "so-bad-ifc")
            self.assertEqual(p_bad_ifc.returncode, 1)
            self.assertIn("interface mismatch", p_bad_ifc.stdout.lower())
            _write_lf(lay_dir / "lay.yaml", lay_yaml_valid)

            # 7. Mismatched GDS hash rejected
            gds.write_bytes(b"TAMPERED-GDS-BYTES")
            p_bad_gds = _run_signoff("ALPHA_GDS_TOP", ckt_a, "so-bad-gds")
            self.assertEqual(p_bad_gds.returncode, 1)
            self.assertIn("gds", p_bad_gds.stdout.lower())
            gds.write_bytes(b"MOCK-DUAL-ROOT-GDS-BYTES-V1")

            # 8. Mismatched layout assembly hash rejected
            _write_lf(asm_dir / "eval-config.json", '{"tampered": true}\n')
            p_bad_lay_asm = _run_signoff("ALPHA_GDS_TOP", ckt_a, "so-bad-lay-asm")
            self.assertEqual(p_bad_lay_asm.returncode, 1)
            self.assertIn("assembly hash mismatch", p_bad_lay_asm.stdout.lower())
            _write_lf(asm_dir / "eval-config.json", json.dumps({"schema": "laylark.eval_config", "schema_version": "0.2"}) + "\n")

            # 9. Mismatched circuit assembly written hash rejected
            p_bad_ckt_asm = _run_signoff("ALPHA_GDS_TOP", ckt_a, "so-bad-ckt-asm", env_extra={"MOCK_BAD_CKT_HASH": "1"})
            self.assertEqual(p_bad_ckt_asm.returncode, 1)
            self.assertIn("circuit assembly digest mismatch", p_bad_ckt_asm.stdout.lower())

            # 10. Reusing check-report.json as --replay-evidence rejected
            p_same_rep = _run_signoff(
                "ALPHA_GDS_TOP",
                ckt_a,
                "so-same-rep",
                extra_args=["--replay-evidence", str(build_dir / "check-report.json")],
            )
            self.assertEqual(p_same_rep.returncode, 1)
            self.assertIn("distinct offline", p_same_rep.stdout.lower())

    def test_signoff_swapped_capacitor_plates_exposes_mismatch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-capswap-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            root.mkdir()
            pdk_dir = tmp / "pdk_asym"
            pdk_dir.mkdir()

            lay_id = "lay_" + "c" * 40
            ckt_id = "ckt_" + "d" * 40
            ifc_id = "ifc_" + "e" * 40

            lay_dir = root / "toa-lib" / lay_id
            _write_lf(lay_dir / "toa.yaml", "toa: 1\ntype: lay\ntitle: CapStage\nlicense: MIT\n")
            _write_lf(
                lay_dir / "lay.yaml",
                f"kind: laylark\nlanguage: laylark_0_2\ncells:\n  cap.lyk:cap_stage_gen: {{tech: Tech, ifc: {ifc_id}, ckt: {ckt_id}}}\n",
            )

            # Frozen sealed circuit: top plate = vin, bottom plate = vout
            ckt_dir = root / "toa-lib" / ckt_id
            _write_lf(ckt_dir / "toa.yaml", "toa: 1\ntype: ckt\ntitle: CapStage\nlicense: MIT\n")
            _write_lf(ckt_dir / "ckt.yaml", f"ifc: {ifc_id}\nsubckt: cap_stage\nform: transistor\nfiles:\n  netlist: [cap_stage.sp]\n")
            _write_lf(
                ckt_dir / "cap_stage.sp",
                ".SUBCKT cap_stage vin vout\nXC1 vin vout / asym_cap_macro w=4u l=4u\n.ENDS cap_stage\n",
            )

            dmap = root / "verification" / "lvs" / "device_map.json"
            _write_lf(
                dmap,
                json.dumps(
                    {
                        "schema": "plain-analog-lvs-device-map/1",
                        "mappings": {
                            "asym_cap_macro": {"prefix": "C", "lvs_device": "asym_cap_lvs", "terminals": 2}
                        },
                    },
                    indent=2,
                )
                + "\n",
            )

            # Hand-written manual CDL that repeats the layout's swapped capacitor plates (vout vin)
            manual_swapped_cdl = tmp / "manual_swapped.cdl"
            _write_lf(
                manual_swapped_cdl,
                ".SUBCKT cap_stage vin vout\nXC1 vout vin / asym_cap_macro w=4u l=4u\n.ENDS cap_stage\n",
            )

            # Checked layout build + replay for GDS whose physical capacitor has SWAPPED plates (vout, vin)
            build_dir = tmp / "cap_build" / "out"
            build_dir.mkdir(parents=True)
            gds = build_dir / "layout.gds"
            gds.write_bytes(b"CAP-SWAPPED-PLATES:C1:vout:vin")
            gds_md5 = run_flow._file_md5(gds)
            gds_sha = run_flow._file_sha256(gds)

            gen_cap = {
                "gen_id": "gen:0",
                "final_strname": {"utf8": "CAP_STAGE_LAYOUT"},
                "cell_source": {"root": lay_id, "file": "cap.lyk", "cell": "cap_stage_gen"},
            }
            out_root = {"logical_root_id": "root:0", "gen_id": "gen:0", "final_strname": {"utf8": "CAP_STAGE_LAYOUT"}}
            _write_lf(
                build_dir / "structure-manifest.json",
                json.dumps(
                    {
                        "schema": "laylark.structure_manifest",
                        "gds_md5": gds_md5,
                        "gds_sha256": gds_sha,
                        "output_roots": [out_root],
                        "logical_roots": [out_root],
                        "generations": [gen_cap],
                        "masters": [{"final_strname": {"utf8": "CAP_STAGE_LAYOUT"}, "logical_generations": [gen_cap]}],
                    },
                    indent=2,
                )
                + "\n",
            )
            _write_lf(
                build_dir / "check-evidence.json",
                json.dumps(
                    {
                        "schema": "laylark.check_evidence",
                        "gds_md5": gds_md5,
                        "logical_roots": [out_root],
                        "generations": [{"gen_id": "gen:0"}],
                    },
                    indent=2,
                )
                + "\n",
            )
            ce_md5 = run_flow._file_md5(build_dir / "check-evidence.json")
            chk_rep = {
                "schema": "laylark.check_report",
                "check_level": "full",
                "completed": True,
                "tops": [
                    {
                        "completed": True,
                        "check_top": {"logical_root_id": "root:0", "final_strname": {"utf8": "CAP_STAGE_LAYOUT"}},
                        "inputs_md5": {"gds": gds_md5, "check_evidence": ce_md5},
                        "summary": {"skipped_subcell_assertions": 0, "state_counts": {"satisfied": 2, "violation": 0, "unchecked": 0, "waived": 0}},
                    }
                ],
            }
            _write_lf(build_dir / "check-report.json", json.dumps(chk_rep, indent=2) + "\n")
            _write_lf(build_dir.parent / "replay-report.json", json.dumps(chk_rep, indent=2) + "\n")

            # Mock toa ckt assemble
            mock_toa_py = tmp / "mock_toa_cap.py"
            _write_lf(
                mock_toa_py,
                "\n".join(
                    [
                        "import hashlib, json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        "out_dir = Path(args[args.index('-o') + 1])",
                        "out_dir.mkdir(parents=True, exist_ok=True)",
                        "ckt_dir = Path(args[args.index('assemble') + 1])",
                        "body = (ckt_dir / 'cap_stage.sp').read_text(encoding='utf-8')",
                        "top_cdl = out_dir / 'input.cdl'",
                        "top_cdl.write_text(body, encoding='utf-8', newline='\\n')",
                        "sha = hashlib.sha256(top_cdl.read_bytes()).hexdigest()",
                        "run_json = {",
                        f"  'toa': 'run/1', 'kind': 'circuit', 'inputs': {{'ckt': {ckt_id!r}}}, 'subckt': 'cap_stage',",
                        f"  'top': 'input.cdl', 'objects': [{{'name': {ckt_id!r}, 'object': {ckt_id!r}}}, {{'name': {ifc_id!r}, 'object': {ifc_id!r}}}],",
                        "  'written': [{'path': 'input.cdl', 'sha256': sha}],",
                        "}",
                        "(out_dir / 'toa-run.json').write_text(json.dumps(run_json, indent=2) + '\\n', encoding='utf-8')",
                        "print(json.dumps({'kind': 'result', 'ok': True}))",
                    ]
                )
                + "\n",
            )
            toa_shim = _make_shim(tmp / "bin", "toa", mock_toa_py)

            # Mock pa-verify LVS engine that checks exact ordered capacitor plate pins (top, bot) vs GDS
            lvs_calls_log = tmp / "lvs_calls.jsonl"
            mock_paverify_py = tmp / "mock_paverify_cap.py"
            _write_lf(
                mock_paverify_py,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        f"with open({str(lvs_calls_log)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "gds_txt = Path(args[args.index('--gds') + 1]).read_text(encoding='utf-8')",
                        "sch_txt = Path(args[args.index('--schematic') + 1]).read_text(encoding='utf-8')",
                        "# Layout GDS physically has C1 top=vout, bot=vin",
                        "lay_order = tuple(gds_txt.strip().split(':')[2:4])",
                        "sch_order = None",
                        "for ln in sch_txt.splitlines():",
                        "    toks = ln.strip().split()",
                        "    if toks and toks[0].upper().startswith('C') and 'asym_cap_lvs' in toks:",
                        "        sch_order = (toks[1], toks[2])",
                        "matched = (sch_order == lay_order)",
                        "print(json.dumps({'ok': matched, 'verdict': 'match' if matched else 'mismatch', 'layout_plates': list(lay_order), 'schematic_plates': list(sch_order) if sch_order else None}))",
                        "sys.exit(0 if matched else 1)",
                    ]
                )
                + "\n",
            )
            paverify_shim = _make_shim(tmp / "bin", "pa-verify", mock_paverify_py)

            _write_lf(
                root / "project.yaml",
                "\n".join(
                    [
                        "schema: plain-analog-project/1",
                        "name: cap-swap-test",
                        "title: Cap Swap Test",
                        "toolchain: {toa: '0.3.3', rnl: '0.7.0', laylark: '0.2'}",
                        f"pdk: {{id: asym-pdk, maturity: release, path: {pdk_dir.as_posix()}}}",
                        "execution:",
                        "  simulator: {backend: ngspice, command: ngspice}",
                        f"  drc: {{backend: pa-verify, command: {paverify_shim.as_posix()}}}",
                        f"  lvs: {{backend: pa-verify, command: {paverify_shim.as_posix()}, format: cdl}}",
                        f"  pex: {{backend: pa-verify, command: {paverify_shim.as_posix()}, mode: rc}}",
                        "paths: {toa_lib: toa-lib, runs: runs}",
                    ]
                )
                + "\n",
            )

            # 1. Exploratory direct --schematic (swapped manual CDL) runs, passes falsely, AND is explicitly tagged exploratory
            p_exp = subprocess.run(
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
                    str(manual_swapped_cdl),
                    "--top",
                    "CAP_STAGE_LAYOUT",
                    "--run-id",
                    "cap-exp-swapped",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_exp.returncode, 0, p_exp.stdout + p_exp.stderr)
            out_exp = json.loads(p_exp.stdout)
            self.assertEqual(out_exp["provenance"]["reference_origin"], "direct_schematic_exploratory")
            self.assertEqual(out_exp["lvs_verdict"], "match")

            # 2. --signoff immediately rejects the manual reference BEFORE running LVS
            prior_lvs_calls = len(lvs_calls_log.read_text(encoding="utf-8").splitlines())
            p_rej = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--toa",
                    str(toa_shim),
                    "--json",
                    "verify",
                    "--signoff",
                    "--kind",
                    "lvs",
                    "--lay",
                    lay_id,
                    "--ckt",
                    ckt_id,
                    "--gds",
                    str(gds),
                    "--schematic",
                    str(manual_swapped_cdl),
                    "--top",
                    "CAP_STAGE_LAYOUT",
                    "--run-id",
                    "cap-so-reject-manual",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_rej.returncode, 1)
            self.assertIn("rejects direct --schematic", p_rej.stdout.lower())
            self.assertEqual(len(lvs_calls_log.read_text(encoding="utf-8").splitlines()), prior_lvs_calls)

            # 3. --signoff against frozen sealed ckt derives mapped CDL (vin, vout) and EXPOSES the plate swap mismatch!
            p_so = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--toa",
                    str(toa_shim),
                    "--json",
                    "verify",
                    "--signoff",
                    "--kind",
                    "lvs",
                    "--lay",
                    lay_id,
                    "--ckt",
                    ckt_id,
                    "--gds",
                    str(gds),
                    "--top",
                    "CAP_STAGE_LAYOUT",
                    "--build-dir",
                    str(build_dir),
                    "--run-id",
                    "cap-so-mismatch",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_so.returncode, 1, p_so.stdout + p_so.stderr)
            out_so = json.loads(p_so.stdout)
            self.assertEqual(out_so["status"], "failed")
            self.assertFalse(out_so["ok"])
            self.assertEqual(out_so["handoff_status"], "local")
            self.assertEqual(out_so["job_status"], "succeeded")
            self.assertEqual(out_so["lvs_verdict"], "mismatch")
            self.assertEqual(out_so["provenance"]["reference_origin"], "sealed_circuit_signoff")
            self.assertEqual(out_so["lvs"]["layout_plates"], ["vout", "vin"])
            self.assertEqual(out_so["lvs"]["schematic_plates"], ["vin", "vout"])

    def test_stub_pdk_forces_placeholder_maturity_locally(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-stub-mat-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            lay_dir = root / "toa-lib" / "lay_draft-stubmat"
            _write_lf(lay_dir / "toa.yaml", "toa: 1\nname: stubmat\n")
            _write_lf(lay_dir / "lay.yaml", "kind: laylark\nuses:\n  pdk: external\n")
            _write_lf(lay_dir / "src" / "main.lyk", "# stub layout\n")

            stub_pdk = tmp / "stub-pdk"
            _write_lf(
                stub_pdk / "pdk.json",
                json.dumps(
                    {
                        "schema": "plain-analog-pdk/1",
                        "id": "stub-pdk",
                        "pack_kind": "stub",
                        "maturity": "placeholder",
                        "capabilities": {"layout": {"laylark_root": "backend/laylark/stub"}},
                    }
                )
                + "\n",
            )
            _write_lf(stub_pdk / "backend" / "laylark" / "stub" / "tech.lyk", "# stub tech\n")

            ll_log = tmp / "laylark_calls.jsonl"
            mock_toa = tmp / "mock_toa_lay.py"
            _write_lf(
                mock_toa,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        "out_dir = Path(args[args.index('-o') + 1])",
                        "out_dir.mkdir(parents=True, exist_ok=True)",
                        "pdk_path = ''",
                        "for idx, tok in enumerate(args):",
                        "    if tok == '--mount' and idx + 1 < len(args) and args[idx + 1].startswith('pdk='):",
                        "        pdk_path = args[idx + 1].split('=', 1)[1]",
                        "cfg = {",
                        "    'entry_root': 'lay_draft-stubmat',",
                        "    'roots': {",
                        "        'lay_draft-stubmat': {'path': str(out_dir / 'src'), 'mounts': {'pdk': 'pdk'}},",
                        "        'pdk': {'path': pdk_path},",
                        "    },",
                        "}",
                        "(out_dir / 'eval-config.json').write_text(json.dumps(cfg, indent=2) + '\\n', encoding='utf-8')",
                        "print(json.dumps({'kind': 'result', 'ok': True}))",
                    ]
                )
                + "\n",
            )
            mock_ll = tmp / "mock_laylark_stub.py"
            _write_lf(
                mock_ll,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        "cfg_data = None",
                        "if '--config' in args:",
                        "    cfg_p = Path(args[args.index('--config') + 1])",
                        "    cfg_data = json.loads(cfg_p.read_text(encoding='utf-8'))",
                        f"with open({str(ll_log)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps({'args': args, 'cfg': cfg_data}) + '\\n')",
                        "if args and args[0] == 'build':",
                        "    out_d = Path(args[args.index('--out-dir') + 1])",
                        "    out_d.mkdir(parents=True, exist_ok=True)",
                        "    (out_d / 'layout.gds').write_bytes(b'GDS')",
                        "    (out_d / 'check-evidence.json').write_text('{}', encoding='utf-8')",
                        "elif args and args[0] == 'assert':",
                        "    rep = {'report': {'completed': True, 'tops': []}}",
                        "    if '--out' in args:",
                        "        Path(args[args.index('--out') + 1]).write_text(json.dumps(rep), encoding='utf-8')",
                        "    print(json.dumps(rep))",
                        "    sys.exit(0)",
                        "print(json.dumps({'ok': True}))",
                    ]
                )
                + "\n",
            )
            toa_shim = _make_shim(tmp / "bin", "toa", mock_toa)
            ll_shim = _make_shim(tmp / "bin", "laylark", mock_ll)

            # project.yaml explicitly declares pdk.maturity: release, AND we pass --production!
            _write_lf(
                root / "project.yaml",
                "\n".join(
                    [
                        "schema: plain-analog-project/1",
                        "name: stub-mat-test",
                        "title: Stub Maturity Test",
                        "toolchain: {toa: '0.3.3', rnl: '0.7.0', laylark: '0.2'}",
                        f"pdk: {{id: stub-pdk, maturity: release, path: {stub_pdk.as_posix()}}}",
                        "execution:",
                        "  simulator: {backend: ngspice, command: ngspice}",
                        "  drc: {backend: pa-verify, command: pa-verify}",
                        "  lvs: {backend: pa-verify, command: pa-verify}",
                        "  pex: {backend: pa-verify, command: pa-verify, mode: rc}",
                        "paths: {toa_lib: toa-lib, runs: runs}",
                    ]
                )
                + "\n",
            )

            env_clean = dict(os.environ)
            for k in ("PLAIN_ANALOG_HOME", "PLAIN_ANALOG_PRIVATE_PDK_HOME"):
                env_clean.pop(k, None)
            p = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--toa",
                    str(toa_shim),
                    "--laylark",
                    str(ll_shim),
                    "--json",
                    "layout",
                    "--lay",
                    "lay_draft-stubmat",
                    "--production",
                    "--run-id",
                    "ut-stub-mat-1",
                ],
                capture_output=True,
                text=True,
                env=env_clean,
            )
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            out = json.loads(p.stdout)
            self.assertEqual(out["status"], "verified")
            self.assertEqual(out["pdk_pack_kind"], "stub")
            self.assertEqual(out["local_pdk_maturity"], "placeholder")
            self.assertFalse(out["production"])
            run_dir = Path(out["run_dir"])
            self.assertTrue((run_dir / "summary.json").is_file())
            self.assertTrue((run_dir / "layout-summary.json").is_file())
            # Original eval-config.json must stay untouched while eval-config.placeholder.json sets maturity=placeholder
            orig_cfg = json.loads((run_dir / "assemble" / "eval-config.json").read_text(encoding="utf-8"))
            self.assertNotIn("maturity", orig_cfg["roots"]["pdk"])
            ph_cfg = json.loads((run_dir / "assemble" / "eval-config.placeholder.json").read_text(encoding="utf-8"))
            self.assertEqual(ph_cfg["roots"]["pdk"]["maturity"], "placeholder")
            calls = [json.loads(ln) for ln in ll_log.read_text(encoding="utf-8").splitlines()]
            check_call = next(c for c in calls if c["args"][0] == "check")
            build_call = next(c for c in calls if c["args"][0] == "build")
            self.assertNotIn("--production", check_call["args"])
            self.assertNotIn("--production", build_call["args"])
            self.assertEqual(check_call["cfg"]["roots"]["pdk"]["maturity"], "placeholder")

    def test_sim_stub_pdk_scratch_model_and_pex_ref_chaining(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-stub-sim-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            tpl_dir = root / "toa-lib" / "tpl_draft-stubsim"
            _write_lf(
                tpl_dir / "toa.yaml",
                "toa: 1\nname: stubsim\ndependencies:\n  file:\n    - {file: stub_models.lib}\n",
            )
            _write_lf(
                tpl_dir / "tpl.yaml",
                "\n".join(
                    [
                        "configs:",
                        "  tt:",
                        "    tbn: tbn_draft-a",
                        "    dut: ckt_draft-a",
                        "    models:",
                        "      - {file: stub_models.lib, section: tt_nom}",
                    ]
                )
                + "\n",
            )

            # Stub PDK pack with NO frontend/models/
            stub_pdk = tmp / "stub-pdk"
            _write_lf(
                stub_pdk / "pdk.json",
                json.dumps(
                    {
                        "schema": "plain-analog-pdk/1",
                        "id": "stub-pdk",
                        "pack_kind": "stub",
                        "maturity": "placeholder",
                    }
                )
                + "\n",
            )

            # Prior verify run containing server_only pex_ref
            prior_pex_run = root / "runs" / "prior-pex"
            prior_pex_run.mkdir(parents=True)
            expected_pex_ref = "srv1:layout.calibre-pex@1/task-pex-77/pex.tar.gz"
            _write_lf(
                prior_pex_run / "summary.json",
                json.dumps(
                    {
                        "schema": "plain-analog-verify-summary/1",
                        "status": "verified",
                        "pex_ref": expected_pex_ref,
                        "pex_server_only": True,
                    }
                )
                + "\n",
            )

            ws_seen_log = tmp / "ws_seen.json"
            seancer_log = tmp / "seancer_sim_calls.jsonl"
            mock_toa = tmp / "mock_toa_stubsim.py"
            _write_lf(
                mock_toa,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        "ws_path = Path(args[args.index('-w') + 1])",
                        "out_dir = Path(args[args.index('-o') + 1])",
                        "out_dir.mkdir(parents=True, exist_ok=True)",
                        "recs = [json.loads(ln) for ln in ws_path.read_text(encoding='utf-8').splitlines() if ln.strip()]",
                        "model_rec = next((r for r in recs if r.get('file') == 'stub_models.lib'), None)",
                        "if not model_rec or not Path(model_rec['path']).is_file():",
                        "    sys.stderr.write('E_RUN_MODEL: missing stub_models.lib\\n')",
                        "    sys.exit(1)",
                        "mp = Path(model_rec['path'])",
                        f"Path({str(ws_seen_log)!r}).write_text(json.dumps({{'path': str(mp), 'size': mp.stat().st_size}}), encoding='utf-8')",
                        "(out_dir / 'src').mkdir(parents=True, exist_ok=True)",
                        "(out_dir / 'src' / 'dut.scs').write_text('subckt ota_top (in out)\\nends ota_top\\n', encoding='utf-8')",
                        "(out_dir / 'input.scs').write_text(",
                        "    'simulator lang=spectre\\n'",
                        "    + f'include \"{mp.as_posix()}\" section=tt_nom\\n'",
                        "    + 'include \"src/dut.scs\"\\n'",
                        "    + 'dcOp dc\\n',",
                        "    encoding='utf-8',",
                        ")",
                        "run_spec = {",
                        "    'top': 'input.scs',",
                        "    'simulator': {'results': 'results', 'format': 'psfascii'},",
                        "    'conditions': {'models': [{'file': 'stub_models.lib', 'path': mp.as_posix(), 'section': 'tt_nom'}], 'options': {'temp': 27}},",
                        "    'files': [{'path': 'src/dut.scs'}],",
                        "}",
                        "(out_dir / 'toa-run.json').write_text(json.dumps(run_spec, indent=2), encoding='utf-8')",
                        "print(json.dumps({'kind': 'result', 'ok': True}))",
                    ]
                )
                + "\n",
            )
            mock_seancer = tmp / "mock_seancer_stubsim.py"
            _write_lf(
                mock_seancer,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        f"with open({str(seancer_log)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "if 'result' in args:",
                        "    print(json.dumps({'ok': True, 'outputs': {}}))",
                        "    sys.exit(0)",
                        "print(json.dumps({'ok': True, 'handle': 'h-sim-1', 'state': 'succeeded', 'verdict': 'pass'}))",
                    ]
                )
                + "\n",
            )
            toa_shim = _make_shim(tmp / "bin", "toa", mock_toa)
            seancer_shim = _make_shim(tmp / "bin", "seancer", mock_seancer)

            _write_lf(
                root / "project.yaml",
                "\n".join(
                    [
                        "schema: plain-analog-project/1",
                        "name: stub-sim-test",
                        "title: Stub Sim Test",
                        "toolchain: {toa: '0.3.3', rnl: '0.7.0', laylark: '0.2'}",
                        f"pdk: {{id: stub-pdk, maturity: release, path: {stub_pdk.as_posix()}}}",
                        "execution:",
                        f"  simulator: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: sim.spectre@1}}",
                        "  drc: {backend: seancer, command: seancer}",
                        "  lvs: {backend: seancer, command: seancer}",
                        "  pex: {backend: seancer, command: seancer}",
                        "paths: {toa_lib: toa-lib, runs: runs}",
                    ]
                )
                + "\n",
            )

            env_clean = dict(os.environ)
            for k in ("PLAIN_ANALOG_HOME", "PLAIN_ANALOG_PRIVATE_PDK_HOME"):
                env_clean.pop(k, None)
            p = subprocess.run(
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
                    "tpl_draft-stubsim",
                    "--pex-run",
                    str(prior_pex_run),
                    "--pex-top",
                    "ota_top",
                    "--pex-include",
                    "auto",
                    "--submit",
                    "--skip-usage-check",
                    "--run-id",
                    "ut-stub-sim-1",
                ],
                capture_output=True,
                text=True,
                env=env_clean,
            )
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            out = json.loads(p.stdout)
            self.assertEqual(out["status"], "verified")
            self.assertEqual(out["pdk_pack_kind"], "stub")
            self.assertEqual(out["pex_ref"], expected_pex_ref)
            # Zero-byte scratch placeholder satisfied toa tpl assemble
            ws_seen = json.loads(ws_seen_log.read_text(encoding="utf-8"))
            self.assertEqual(ws_seen["size"], 0)
            # Warning recommending models: [] emitted cleanly
            self.assertTrue(out.get("warnings"))
            self.assertTrue(any("models: []" in w for w in out["warnings"]))
            # Staged seancer bundle stripped the scratch model include cleanly
            staged_top = (Path(out["run_dir"]) / "seancer_bundle" / "input.scs").read_text(encoding="utf-8")
            self.assertIn("server-side PDK model omitted: stub_models.lib", staged_top)
            self.assertNotIn("plain-analog-stub-models", staged_top)
            # Seancer received pex_archive ref + pex_top + pex_include + normalized corner
            scalls = [json.loads(ln) for ln in seancer_log.read_text(encoding="utf-8").splitlines()]
            run_call = next(c for c in scalls if "sim.spectre@1" in c)
            self.assertIn(f"pex_archive={expected_pex_ref}", run_call)
            self.assertIn("pex_top=ota_top", run_call)
            self.assertIn("pex_include=auto", run_call)
            self.assertIn("corner=tt", run_call)

    def test_layout_seancer_path_free_bundle_and_server_only_ref(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-lay-rem-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            lay_dir = root / "toa-lib" / "lay_draft-rem1"
            _write_lf(lay_dir / "toa.yaml", "toa: 1\nname: rem1\n")
            _write_lf(lay_dir / "lay.yaml", "kind: laylark\nuses:\n  pdk: external\n")
            _write_lf(lay_dir / "src" / "main.lyk", 'load("@pdk/tech.lyk", "StubTech")\n# entry main\n')
            _write_lf(lay_dir / "src" / "helpers" / "sub.lyk", "# helper module\n")

            ckt_dir = root / "toa-lib" / "ckt_draft-rem1"
            _write_lf(ckt_dir / "toa.yaml", "toa: 1\nname: rem1\n")
            _write_lf(ckt_dir / "ckt.yaml", "subckt: ota_top\n")

            stub_pdk = tmp / "stub-pdk"
            _write_lf(
                stub_pdk / "pdk.json",
                json.dumps(
                    {
                        "schema": "plain-analog-pdk/1",
                        "id": "stub-pdk",
                        "pack_kind": "stub",
                        "maturity": "placeholder",
                        "capabilities": {"layout": {"laylark_root": "backend/laylark/stub"}},
                    }
                )
                + "\n",
            )
            _write_lf(stub_pdk / "backend" / "laylark" / "stub" / "tech.lyk", "# stub tech\n")

            ll_log = tmp / "ll_rem_calls.jsonl"
            seancer_log = tmp / "seancer_lay_calls.jsonl"
            mock_toa = tmp / "mock_toa_rem.py"
            _write_lf(
                mock_toa,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        "out_dir = Path(args[args.index('-o') + 1])",
                        "out_dir.mkdir(parents=True, exist_ok=True)",
                        "pdk_path = ''",
                        "for idx, tok in enumerate(args):",
                        "    if tok == '--mount' and idx + 1 < len(args) and args[idx + 1].startswith('pdk='):",
                        "        pdk_path = args[idx + 1].split('=', 1)[1]",
                        "(out_dir / 'netlists').mkdir(parents=True, exist_ok=True)",
                        "sch_file = out_dir / 'netlists' / 'sch.sp'",
                        "sch_file.write_text('.subckt ota_top in out\\n.ends ota_top\\n', encoding='utf-8')",
                        "cfg = {",
                        "    'entry_root': 'lay_draft-rem1',",
                        "    'roots': {",
                        f"        'lay_draft-rem1': {{'path': {(lay_dir / 'src').resolve().as_posix()!r}, 'mounts': {{'pdk': 'pdk'}}}},",
                        "        'pdk': {'path': pdk_path},",
                        "    },",
                        "    'netlist_map': {'sch': sch_file.resolve().as_posix()},",
                        "}",
                        "(out_dir / 'eval-config.json').write_text(json.dumps(cfg, indent=2) + '\\n', encoding='utf-8')",
                        "print(json.dumps({'kind': 'result', 'ok': True}))",
                    ]
                )
                + "\n",
            )
            mock_ll = tmp / "mock_ll_rem.py"
            _write_lf(
                mock_ll,
                "\n".join(
                    [
                        "import json, sys",
                        "args = sys.argv[1:]",
                        f"with open({str(ll_log)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "print(json.dumps({'ok': True}))",
                    ]
                )
                + "\n",
            )
            expected_lay_ref = "srv1:layout.laylark-build@1/task-lay-101/layout.gds"
            expected_gds_sha = "a" * 64
            mock_seancer = tmp / "mock_seancer_lay.py"
            _write_lf(
                mock_seancer,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        f"with open({str(seancer_log)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "if 'result' in args:",
                        "    out_d = Path(args[args.index('-o') + 1])",
                        "    out_d.mkdir(parents=True, exist_ok=True)",
                        "    bs = out_d / 'build-summary.json'",
                        "    bs.write_text(json.dumps({'top_cell': 'OTA_TOP', 'violations': 0, 'unchecked': 0}), encoding='utf-8')",
                        "    png = out_d / 'preview.png'",
                        "    png.write_bytes(b'\\x89PNG\\r\\n\\x1a\\n')",
                        "    outs = {",
                        f"        'layout': {{'ref': {expected_lay_ref!r}, 'name': 'layout.gds', 'size_bytes': 4096, 'sha256': {expected_gds_sha!r}, 'server_only': True, 'skipped': True}},",
                        "        'build_summary': {'ref': 'srv1:build-summary', 'name': 'build-summary.json', 'server_only': False, 'local': str(bs)},",
                        "        'preview_png': {'ref': 'srv1:preview', 'name': 'preview.png', 'server_only': False, 'local': str(png)},",
                        "    }",
                        "    print(json.dumps({'ok': True, 'outputs': outs}))",
                        "    sys.exit(0)",
                        "print(json.dumps({'ok': True, 'handle': 'h-lay-101', 'state': 'succeeded', 'verdict': 'pass'}))",
                    ]
                )
                + "\n",
            )
            toa_shim = _make_shim(tmp / "bin", "toa", mock_toa)
            ll_shim = _make_shim(tmp / "bin", "laylark", mock_ll)
            seancer_shim = _make_shim(tmp / "bin", "seancer", mock_seancer)

            _write_lf(
                root / "project.yaml",
                "\n".join(
                    [
                        "schema: plain-analog-project/1",
                        "name: lay-rem-test",
                        "title: Remote Layout Test",
                        "toolchain: {toa: '0.3.3', rnl: '0.7.0', laylark: '0.2'}",
                        f"pdk: {{id: stub-pdk, maturity: release, path: {stub_pdk.as_posix()}}}",
                        "execution:",
                        f"  layout: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.laylark-build@1}}",
                        "  simulator: {backend: seancer, command: seancer}",
                        "  drc: {backend: seancer, command: seancer}",
                        "  lvs: {backend: seancer, command: seancer}",
                        "  pex: {backend: seancer, command: seancer}",
                        "paths: {toa_lib: toa-lib, runs: runs}",
                    ]
                )
                + "\n",
            )

            env_clean = dict(os.environ)
            for k in ("PLAIN_ANALOG_HOME", "PLAIN_ANALOG_PRIVATE_PDK_HOME"):
                env_clean.pop(k, None)

            # 1. Safe handoff without --submit exits 2 and runs local stub check without --production
            p_ho = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--toa",
                    str(toa_shim),
                    "--laylark",
                    str(ll_shim),
                    "--json",
                    "layout",
                    "--lay",
                    "lay_draft-rem1",
                    "--ckt",
                    "ckt_draft-rem1",
                    "--run-id",
                    "ut-lay-handoff",
                ],
                capture_output=True,
                text=True,
                env=env_clean,
            )
            self.assertEqual(p_ho.returncode, 2, p_ho.stdout + p_ho.stderr)
            out_ho = json.loads(p_ho.stdout)
            self.assertEqual(out_ho["status"], "handoff")
            self.assertEqual(out_ho["local_pdk_maturity"], "placeholder")
            self.assertFalse(out_ho["local_production"])
            self.assertTrue(out_ho["production"])

            # 2. Live --submit runs layout.laylark-build@1 with path-free relative bundle and captures server_only ref
            p_sub = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--toa",
                    str(toa_shim),
                    "--laylark",
                    str(ll_shim),
                    "--json",
                    "layout",
                    "--lay",
                    "lay_draft-rem1",
                    "--ckt",
                    "ckt_draft-rem1",
                    "--top-cell",
                    "OTA_TOP",
                    "--max-check-work",
                    "250000",
                    "--max-occurrences",
                    "5000",
                    "--render",
                    "--submit",
                    "--skip-usage-check",
                    "--run-id",
                    "ut-lay-submit",
                ],
                capture_output=True,
                text=True,
                env=env_clean,
            )
            self.assertEqual(p_sub.returncode, 0, p_sub.stdout + p_sub.stderr)
            out_sub = json.loads(p_sub.stdout)
            self.assertEqual(out_sub["status"], "verified")
            self.assertEqual(out_sub["layout_ref"], expected_lay_ref)
            self.assertTrue(out_sub["layout_server_only"])
            self.assertEqual(out_sub["gds_sha256"], expected_gds_sha)
            self.assertEqual(out_sub["build_summary"]["top_cell"], "OTA_TOP")
            self.assertTrue(Path(out_sub["preview_png"]).is_file())
            # summary.json persisted with full metadata
            persisted = json.loads((Path(out_sub["run_dir"]) / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(persisted["layout_ref"], expected_lay_ref)
            self.assertEqual(persisted["gds_sha256"], expected_gds_sha)

            # Verify local laylark check never received --production
            ll_calls = [json.loads(ln) for ln in ll_log.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(all("--production" not in c for c in ll_calls))

            # Verify staged bundle has zero host absolute paths anywhere
            bundle_dir = Path(out_sub["bundle_dir"])
            self.assertTrue((bundle_dir / "main.lyk").is_file())
            self.assertTrue((bundle_dir / "helpers" / "sub.lyk").is_file())
            self.assertTrue((bundle_dir / "lay.yaml").is_file())
            self.assertTrue((bundle_dir / "eval-config.json").is_file())
            abs_re = re.compile(r"[A-Za-z]:[/\\]|/(?:Users|home|tmp|var)/")
            for f in bundle_dir.rglob("*"):
                if f.is_file():
                    txt = f.read_text(encoding="utf-8")
                    self.assertNotIn(str(tmp), txt, f"Host temp path leaked in {f}")
                    self.assertNotIn(tmp.as_posix(), txt, f"Host POSIX path leaked in {f}")
                    self.assertIsNone(abs_re.search(txt), f"Absolute path leaked in {f}: {txt}")

            # Verify seancer CLI flags
            scalls = [json.loads(ln) for ln in seancer_log.read_text(encoding="utf-8").splitlines()]
            run_call = next(c for c in scalls if "layout.laylark-build@1" in c)
            self.assertIn("--mode", run_call)
            self.assertIn("batch", run_call)
            self.assertIn(f"source={bundle_dir}", run_call)
            self.assertTrue(any(tok.startswith("schematic=") for tok in run_call))
            for expected_kv in (
                "pdk=stub-pdk",
                "entry=main.lyk",
                "entry_name=main",
                "top_cell=OTA_TOP",
                "check_level=full",
                "max_check_work=250000",
                "max_occurrences=5000",
                "production=true",
                "render=true",
                "render_theme=light",
                "render_annotate=true",
                "netlist_name=sch",
            ):
                self.assertIn(expected_kv, run_call)

    def test_verify_layout_ref_chaining_no_server_device_map_and_protected_pex(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-ver-ref-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            root.mkdir()
            sch = tmp / "ota.cdl"
            _write_lf(sch, ".SUBCKT ota_top in out vdd vss\nXM1 out in vss vss / nch_macro w=4u l=0.5u\n.ENDS ota_top\n")

            # Stub PDK pack with NO verification/lvs/device_map.json
            stub_pdk = tmp / "stub-pdk"
            _write_lf(
                stub_pdk / "pdk.json",
                json.dumps({"schema": "plain-analog-pdk/1", "id": "stub-pdk", "pack_kind": "stub", "maturity": "placeholder"})
                + "\n",
            )

            # Prior remote layout run with server_only layout_ref (and NO local GDS on disk)
            prior_lay_run = root / "runs" / "lay-rem-01"
            prior_lay_run.mkdir(parents=True)
            expected_lay_ref = "srv1:layout.laylark-build@1/task-lay-202/layout.gds"
            expected_gds_sha = "b" * 64
            _write_lf(
                prior_lay_run / "summary.json",
                json.dumps(
                    {
                        "schema": "plain-analog-layout-summary/1",
                        "status": "verified",
                        "layout_ref": expected_lay_ref,
                        "layout_server_only": True,
                        "gds_sha256": expected_gds_sha,
                    }
                )
                + "\n",
            )

            expected_pex_ref = "srv1:layout.calibre-pex@1/task-pex-303/pex.tar.gz"
            expected_pex_sha = "c" * 64
            seancer_log = tmp / "seancer_ver_ref.jsonl"
            mock_seancer = tmp / "mock_seancer_ver_ref.py"
            _write_lf(
                mock_seancer,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        f"with open({str(seancer_log)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "if 'result' in args:",
                        "    out_d = Path(args[args.index('-o') + 1])",
                        "    out_d.mkdir(parents=True, exist_ok=True)",
                        "    handle = args[args.index('result') + 1]",
                        "    if handle == 'h-pex':",
                        "        ps = out_d / 'pex-summary.json'",
                        "        ps.write_text(json.dumps({'nets': 12, 'capacitors': 44, 'resistors': 18}), encoding='utf-8')",
                        "        # Protected PEX: pex_archive is server_only=True and NO pex.tar.gz is written locally",
                        "        outs = {",
                        f"            'pex_archive': {{'ref': {expected_pex_ref!r}, 'name': 'pex.tar.gz', 'size_bytes': 8192, 'sha256': {expected_pex_sha!r}, 'server_only': True, 'skipped': True}},",
                        "            'pex_summary': {'ref': 'srv1:pex-summary', 'name': 'pex-summary.json', 'server_only': False, 'local': str(ps)},",
                        "        }",
                        "        print(json.dumps({'ok': True, 'outputs': outs}))",
                        "        sys.exit(0)",
                        "    print(json.dumps({'ok': True, 'outputs': {}}))",
                        "    sys.exit(0)",
                        "if 'layout.calibre-drc@1' in args:",
                        "    print(json.dumps({'ok': True, 'handle': 'h-drc', 'state': 'succeeded', 'verdict': 'pass'}))",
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
            seancer_shim = _make_shim(tmp / "bin", "seancer", mock_seancer)

            _write_lf(
                root / "project.yaml",
                "\n".join(
                    [
                        "schema: plain-analog-project/1",
                        "name: ver-ref-test",
                        "title: Verify Ref Test",
                        "toolchain: {toa: '0.3.3', rnl: '0.7.0', laylark: '0.2'}",
                        f"pdk: {{id: stub-pdk, maturity: release, path: {stub_pdk.as_posix()}}}",
                        "execution:",
                        "  simulator: {backend: seancer, command: seancer}",
                        f"  drc: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.calibre-drc@1}}",
                        f"  lvs: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.calibre-lvs@1, format: cdl}}",
                        f"  pex: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.calibre-pex@1, mode: batch, extract: rcc}}",
                        "paths: {runs: runs}",
                    ]
                )
                + "\n",
            )

            env_clean = dict(os.environ)
            for k in ("PLAIN_ANALOG_HOME", "PLAIN_ANALOG_PRIVATE_PDK_HOME"):
                env_clean.pop(k, None)

            # 1. --lay-run auto-discovers layout_ref (no --gds), forwards --no-server-device-map, captures server_only pex_ref
            p = subprocess.run(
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
                    "--lay-run",
                    str(prior_lay_run),
                    "--schematic",
                    str(sch),
                    "--top",
                    "ota_top",
                    "--no-server-device-map",
                    "--submit",
                    "--skip-usage-check",
                    "--run-id",
                    "ut-ver-ref-1",
                ],
                capture_output=True,
                text=True,
                env=env_clean,
            )
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            out = json.loads(p.stdout)
            self.assertEqual(out["status"], "verified")
            self.assertEqual(out["layout_ref"], expected_lay_ref)
            self.assertEqual(out["provenance"]["layout_ref"], expected_lay_ref)
            self.assertIsNone(out["provenance"]["gds"])
            self.assertEqual(out["provenance"]["gds_sha256"], expected_gds_sha)
            self.assertIsNone(out["provenance"]["device_map"])
            self.assertEqual(out["provenance"]["pdk_pack_kind"], "stub")
            self.assertTrue(out["provenance"]["no_server_device_map"])
            # Protected PEX captured without local pex.tar.gz extraction
            self.assertEqual(out["pex_ref"], expected_pex_ref)
            self.assertTrue(out["pex_server_only"])
            self.assertEqual(out["pex_archive_sha256"], expected_pex_sha)
            self.assertEqual(out["pex_summary"]["capacitors"], 44)
            self.assertNotIn("extracted_pex", out["pex"])
            # Both summary.json and verify-summary.json persisted cleanly
            run_dir = Path(out["run_dir"])
            sum_doc = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(sum_doc["pex_ref"], expected_pex_ref)
            self.assertEqual(sum_doc["pex_summary"]["resistors"], 18)

            scalls = [json.loads(ln) for ln in seancer_log.read_text(encoding="utf-8").splitlines()]
            drc_call = next(c for c in scalls if "layout.calibre-drc@1" in c)
            lvs_call = next(c for c in scalls if "layout.calibre-lvs@1" in c)
            pex_call = next(c for c in scalls if "layout.calibre-pex@1" in c)
            self.assertIn(f"layout={expected_lay_ref}", drc_call)
            self.assertIn(f"layout={expected_lay_ref}", lvs_call)
            self.assertIn(f"layout={expected_lay_ref}", pex_call)
            self.assertIn("device_map=false", lvs_call)
            self.assertIn("device_map=false", pex_call)

            # 2. Explicit --layout-ref works directly without --lay-run (DRC only)
            p_direct = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--json",
                    "verify",
                    "--kind",
                    "drc",
                    "--layout-ref",
                    expected_lay_ref,
                    "--top",
                    "ota_top",
                    "--submit",
                    "--skip-usage-check",
                    "--run-id",
                    "ut-ver-ref-direct",
                ],
                capture_output=True,
                text=True,
                env=env_clean,
            )
            self.assertEqual(p_direct.returncode, 0, p_direct.stdout + p_direct.stderr)
            self.assertEqual(json.loads(p_direct.stdout)["layout_ref"], expected_lay_ref)

    def test_concrete_pdk_workspace_source2_includes_and_mountless_layout_placeholder(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-conc-lay-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            _make_minimal_repo(root, toa_lib="toa-lib")

            pdk_hash = "lay_" + "c" * 40
            pdks_root = tmp / "pdks"
            pdk_dir = pdks_root / "demo-pdk"
            _write_lf(
                pdk_dir / "pdk.json",
                json.dumps(
                    {
                        "schema": "plain-analog-pdk/1",
                        "id": "demo-pdk",
                        "maturity": "placeholder",
                        "toa": {
                            "laylark_tech": pdk_hash,
                            "object_path": f"toa/{pdk_hash}",
                            "library_root": "toa",
                            "label": "demo-pdk-tech",
                        },
                    }
                )
                + "\n",
            )
            _write_lf(pdk_dir / "toa" / pdk_hash / "toa.yaml", "toa: 1\ntype: lay\ntitle: demo-pdk-tech\nlicense: MIT\n")
            _write_lf(pdk_dir / "toa" / pdk_hash / "lay.yaml", "kind: laylark\nlanguage: laylark_0_2\n")
            parent_list = pdks_root / "library.source.jsonl"
            _write_lf(
                parent_list,
                "\n".join(
                    [
                        json.dumps({"toa": "source/2"}),
                        json.dumps({"object": pdk_hash, "sources": [{"local": f"demo-pdk/toa/{pdk_hash}"}], "latest": True}),
                    ]
                )
                + "\n",
            )
            pdk_toa_list = pdk_dir / "toa" / "library.source.jsonl"
            _write_lf(
                pdk_toa_list,
                "\n".join(
                    [
                        json.dumps({"toa": "source/2"}),
                        json.dumps({"object": pdk_hash, "sources": [{"local": pdk_hash}], "latest": True}),
                    ]
                )
                + "\n",
            )
            _write_lf(pdk_dir / "frontend" / "models" / "models.lib", "* models\n")
            _write_lf(root / "toa-lib" / "library.source.jsonl", json.dumps({"toa": "source/2"}) + "\n")

            # 1. Priority 1 (pdks v0.3.0): project-root workspace.source.jsonl prefers parent <pdks_root>/library.source.jsonl
            root_ws = run_flow.write_workspace_list(root, pdk_dir, root=root, external=False)
            self.assertEqual(root_ws, root / "workspace.source.jsonl")
            ws_bytes = root_ws.read_bytes()
            self.assertNotIn(b"\r", ws_bytes)
            self.assertNotIn(b"\\", ws_bytes)
            ws_recs = [json.loads(ln) for ln in ws_bytes.decode("utf-8").splitlines()]
            self.assertEqual(ws_recs[0], {"toa": "source/2"})
            self.assertEqual(
                ws_recs[1],
                {"include": "library.source.jsonl", "sources": [{"local": pdks_root.resolve().as_posix()}]},
            )
            self.assertEqual(
                ws_recs[2],
                {"include": "library.source.jsonl", "sources": [{"local": "toa-lib"}]},
            )
            root_ws.unlink()

            # 2. Priority 2 (legacy fallback): falls back to nested <pdk>/toa/library.source.jsonl when parent list is absent
            parent_list.unlink()
            root_ws_leg = run_flow.write_workspace_list(root, pdk_dir, root=root, external=False)
            ws_leg_recs = [json.loads(ln) for ln in root_ws_leg.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(
                ws_leg_recs[1],
                {"include": "library.source.jsonl", "sources": [{"local": (pdk_dir / "toa").resolve().as_posix()}]},
            )
            root_ws_leg.unlink()

            # 3. Priority 3 (standalone unpacked single-PDK): neither parent nor nested library.source.jsonl exists;
            #    writes a Spec 5.1 single-object record pointing to <pdk_posix>/toa/lay_<hash> (no 'latest' key)
            pdk_toa_list.unlink()
            root_ws_lone = run_flow.write_workspace_list(root, pdk_dir, root=root, external=False)
            ws_lone_bytes = root_ws_lone.read_bytes()
            self.assertNotIn(b"\\", ws_lone_bytes)
            ws_lone_recs = [json.loads(ln) for ln in ws_lone_bytes.decode("utf-8").splitlines()]
            self.assertEqual(
                ws_lone_recs[1],
                {
                    "object": pdk_hash,
                    "sources": [{"local": (pdk_dir / "toa" / pdk_hash).resolve().as_posix()}],
                },
            )
            self.assertNotIn("latest", ws_lone_recs[1])
            root_ws_lone.unlink()

            # Restore pdks v0.3.0 parent list only (no nested toa/library.source.jsonl) for layout run test
            _write_lf(
                parent_list,
                "\n".join(
                    [
                        json.dumps({"toa": "source/2"}),
                        json.dumps({"object": pdk_hash, "sources": [{"local": f"demo-pdk/toa/{pdk_hash}"}], "latest": True}),
                    ]
                )
                + "\n",
            )

            # 3. run_flow.py layout with concrete uses: {pdk: lay_<hash>} skips --mount, passes -w with PDK include,
            #    and injects maturity='placeholder' onto roots[lay_<hash>] in eval-config.placeholder.json
            lay_dir = root / "toa-lib" / "lay_draft-conc"
            _write_lf(
                lay_dir / "toa.yaml",
                f"toa: 1\ntype: lay\ntitle: Concrete\nlicense: MIT\ndependencies:\n  toa:\n  - {pdk_hash}\n",
            )
            _write_lf(
                lay_dir / "lay.yaml",
                "\n".join(
                    [
                        "kind: laylark",
                        "language: laylark_0_2",
                        "uses:",
                        f"  pdk: {pdk_hash}",
                    ]
                )
                + "\n",
            )
            _write_lf(lay_dir / "src" / "main.lyk", 'load("@pdk/tech.lyk", "Tech")\n')

            toa_seen_ws = tmp / "toa_seen_ws.json"
            ll_log = tmp / "ll_conc_calls.jsonl"
            mock_toa = tmp / "mock_toa_conc.py"
            _write_lf(
                mock_toa,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        "ws = Path(args[args.index('-w') + 1])",
                        f"Path({str(toa_seen_ws)!r}).write_text(json.dumps({{'args': args, 'ws_lines': ws.read_text(encoding='utf-8').splitlines()}}), encoding='utf-8')",
                        "out_dir = Path(args[args.index('-o') + 1])",
                        "out_dir.mkdir(parents=True, exist_ok=True)",
                        "cfg = {",
                        "    'schema': 'laylark.eval_config',",
                        "    'schema_version': '0.2',",
                        "    'entry_root': 'lay_draft-conc',",
                        "    'roots': {",
                        f"        'lay_draft-conc': {{'path': {(lay_dir / 'src').resolve().as_posix()!r}, 'mounts': {{'pdk': {pdk_hash!r}}}}},",
                        f"        {pdk_hash!r}: {{'path': {(pdk_dir / 'toa' / pdk_hash / 'src').resolve().as_posix()!r}, 'mounts': {{}}}},",
                        "    },",
                        "}",
                        "(out_dir / 'eval-config.json').write_text(json.dumps(cfg, indent=2) + '\\n', encoding='utf-8')",
                        "print(json.dumps({'kind': 'result', 'ok': True}))",
                    ]
                )
                + "\n",
            )
            mock_ll = tmp / "mock_ll_conc.py"
            _write_lf(
                mock_ll,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        f"with open({str(ll_log)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "if args and args[0] == 'build':",
                        "    out_d = Path(args[args.index('--out-dir') + 1])",
                        "    out_d.mkdir(parents=True, exist_ok=True)",
                        "    (out_d / 'layout.gds').write_bytes(b'GDS')",
                        "    (out_d / 'check-evidence.json').write_text('{}', encoding='utf-8')",
                        "elif args and args[0] == 'assert':",
                        "    rep = Path(args[args.index('--out') + 1])",
                        "    rep.write_text(json.dumps({'completed': True}), encoding='utf-8')",
                        "    print(json.dumps({'type': 'result', 'status': 'ok', 'report': {'completed': True}}))",
                        "    sys.exit(0)",
                        "print(json.dumps({'type': 'result', 'status': 'ok'}))",
                    ]
                )
                + "\n",
            )
            toa_shim = _make_shim(tmp / "bin", "toa", mock_toa)
            ll_shim = _make_shim(tmp / "bin", "laylark", mock_ll)

            env_clean = dict(os.environ)
            for k in ("PLAIN_ANALOG_HOME", "PLAIN_ANALOG_PRIVATE_PDK_HOME"):
                env_clean.pop(k, None)
            p = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--pdk",
                    str(pdk_dir),
                    "--toa",
                    str(toa_shim),
                    "--laylark",
                    str(ll_shim),
                    "--json",
                    "layout",
                    "--lay",
                    "lay_draft-conc",
                    "--run-id",
                    "ut-conc-1",
                ],
                capture_output=True,
                text=True,
                env=env_clean,
            )
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            out = json.loads(p.stdout)
            self.assertEqual(out["status"], "verified")
            self.assertEqual(out["pdk_maturity"], "placeholder")
            self.assertFalse(out["production"])

            seen = json.loads(toa_seen_ws.read_text(encoding="utf-8"))
            self.assertNotIn("--mount", seen["args"])
            self.assertIn("-w", seen["args"])
            ws_parsed = [json.loads(ln) for ln in seen["ws_lines"]]
            self.assertIn(
                {"include": "library.source.jsonl", "sources": [{"local": pdks_root.resolve().as_posix()}]},
                ws_parsed,
            )
            self.assertIn(
                {"include": "library.source.jsonl", "sources": [{"local": (root / "toa-lib").resolve().as_posix()}]},
                ws_parsed,
            )

            asm_dir = Path(out["run_dir"]) / "assemble"
            orig_cfg = json.loads((asm_dir / "eval-config.json").read_text(encoding="utf-8"))
            self.assertNotIn("maturity", orig_cfg["roots"][pdk_hash])
            ph_cfg = json.loads((asm_dir / "eval-config.placeholder.json").read_text(encoding="utf-8"))
            self.assertEqual(ph_cfg["roots"][pdk_hash]["maturity"], "placeholder")

            ll_calls = [json.loads(ln) for ln in ll_log.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(str(asm_dir / "eval-config.placeholder.json") in c for c in ll_calls))
            self.assertTrue(all("--production" not in c for c in ll_calls))

    def test_seancer_open_eda_sim_ngspice_params_and_handoff(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-seancer-ng-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            _make_minimal_repo(root)

            cmd_log = tmp / "seancer_ng_cmds.jsonl"
            mock_seancer_py = tmp / "mock_seancer_ng.py"
            _write_lf(
                mock_seancer_py,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        f"with open({str(cmd_log)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "if 'usage' in args:",
                        "    print(json.dumps({'ok': True, 'can_submit': True, 'balance': 500.0, 'cap': 1000.0}))",
                        "elif 'run' in args:",
                        "    print(json.dumps({'ok': True, 'handle': 'h-ng-1', 'state': 'succeeded', 'verdict': 'none'}))",
                        "elif 'result' in args:",
                        "    out_dir = Path(args[args.index('-o') + 1])",
                        "    out_dir.mkdir(parents=True, exist_ok=True)",
                        "    (out_dir / 'ngspice.log').write_text('meas gain = 42.1\\n', encoding='utf-8')",
                        "    print(json.dumps({'ok': True, 'outputs': {}}))",
                        "else:",
                        "    print(json.dumps({'ok': True}))",
                    ]
                )
                + "\n",
            )
            seancer_shim = _make_shim(tmp / "bin", "seancer", mock_seancer_py)

            mock_toa_py = tmp / "mock_toa_ng.py"
            _write_lf(
                mock_toa_py,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        "if '-n' in args:",
                        "    print(json.dumps({'kind': 'result', 'ok': True, 'dry_run': True}))",
                        "    sys.exit(0)",
                        "out_dir = Path(args[args.index('-o') + 1])",
                        "out_dir.mkdir(parents=True, exist_ok=True)",
                        "(out_dir / 'tb.sp').write_text('* ngspice tb\\n.end\\n', encoding='utf-8')",
                        "run_json = {",
                        "  'top': 'tb.sp',",
                        "  'files': [{'path': 'tb.sp'}],",
                        "  'simulator': {'results': 'results', 'format': 'psfascii'},",
                        "  'conditions': {'models': [{'file': 'm.sp', 'section': 'tt_5'}], 'options': {'temp': 27}}",
                        "}",
                        "(out_dir / 'toa-run.json').write_text(json.dumps(run_json), encoding='utf-8')",
                        "print(json.dumps({'kind': 'result', 'ok': True}))",
                    ]
                )
                + "\n",
            )
            toa_shim = _make_shim(tmp / "bin", "toa", mock_toa_py)

            _write_lf(
                root / "project.yaml",
                "\n".join(
                    [
                        "schema: plain-analog-project/1",
                        "name: seancer-ng-test",
                        "title: Seancer Open-EDA ngspice Test",
                        "toolchain: {toa: '0.3.4', rnl: '0.7.1', laylark: '0.2.4'}",
                        "pdk: {id: mock180, maturity: placeholder, path: ''}",
                        "execution:",
                        "  simulator:",
                        "    backend: seancer",
                        f"    command: {seancer_shim.as_posix()}",
                        "    job_type: sim.ngspice@1",
                        "    variant: std",
                        "    corner: none",
                        "    temp: 85",
                        "    threads: 4",
                        "    raw_mode: none",
                        "    filetype: ascii",
                        "    vars: {VDD: 1.8, CLOAD: '1p'}",
                        "    engine: aps",
                        "    errpreset: conservative",
                        "    preset: mx",
                        "    format: psfxl",
                        "    params: {engine: aps, errpreset: moderate, preset: cx, format: psfascii}",
                        "  drc: {backend: pa-verify, command: pa-verify}",
                        "  lvs: {backend: pa-verify, command: pa-verify}",
                        "  pex: {backend: pa-verify, command: pa-verify}",
                        "paths: {toa_lib: toa-lib, runs: runs}",
                    ]
                )
                + "\n",
            )

            # 1. Dry-run previews ngspice sets and strips all Spectre-only params
            p_dry = subprocess.run(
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
                    "tpl_draft-demo",
                    "--dry-run",
                    "--run-id",
                    "ut-ng-dry",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_dry.returncode, 0, p_dry.stdout + p_dry.stderr)
            dry_out = json.loads(p_dry.stdout)
            self.assertEqual(dry_out["status"], "dry_run")
            self.assertFalse(dry_out["lang_switch"])
            self.assertEqual(dry_out["job_kind"], "sim.ngspice@1")
            dry_sets = {item["name"]: item["value"] for item in dry_out["sets"]}
            self.assertEqual(dry_sets["pdk"], "mock180")
            self.assertEqual(dry_sets["variant"], "std")
            self.assertEqual(dry_sets["corner"], "none")
            self.assertEqual(dry_sets["temp"], "85")
            self.assertEqual(dry_sets["threads"], "4")
            self.assertEqual(dry_sets["vars"], "VDD=1.8,CLOAD=1p")
            self.assertEqual(dry_sets["raw_mode"], "none")
            self.assertEqual(dry_sets["filetype"], "ascii")
            for forbidden in ("engine", "errpreset", "preset", "format", "pex_top", "pex_include"):
                self.assertNotIn(forbidden, dry_sets)

            # 2. Default handoff emits seancer-sim-handoff.json with assembled sets (rc=2)
            p_ho = subprocess.run(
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
                    "tpl_draft-demo",
                    "--run-id",
                    "ut-ng-ho",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_ho.returncode, 2, p_ho.stdout + p_ho.stderr)
            ho_out = json.loads(p_ho.stdout)
            self.assertEqual(ho_out["status"], "handoff")
            ho_doc = json.loads(Path(ho_out["handoff"]).read_text(encoding="utf-8"))
            self.assertEqual(ho_doc["job_kind"], "sim.ngspice@1")
            self.assertEqual([i["name"] for i in ho_doc["inputs"]], ["netlist"])
            ho_sets = {item["name"]: item["value"] for item in ho_doc["sets"]}
            self.assertEqual(ho_sets["entry"], "tb.sp")
            self.assertEqual(ho_sets["corner"], "none")
            self.assertEqual(ho_sets["raw_mode"], "none")
            for forbidden in ("engine", "errpreset", "preset", "format"):
                self.assertNotIn(forbidden, ho_sets)

            # 3. Live --submit invokes `seancer --json run sim.ngspice@1` without Spectre params
            p_sub = subprocess.run(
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
                    "tpl_draft-demo",
                    "--submit",
                    "--wait",
                    "30s",
                    "--run-id",
                    "ut-ng-sub",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_sub.returncode, 0, p_sub.stdout + p_sub.stderr)
            sub_out = json.loads(p_sub.stdout)
            self.assertEqual(sub_out["status"], "verified")
            self.assertEqual(sub_out["job_kind"], "sim.ngspice@1")
            scalls = [json.loads(ln) for ln in cmd_log.read_text(encoding="utf-8").splitlines()]
            run_cmd = next(c for c in scalls if "sim.ngspice@1" in c)
            for expected in (
                "entry=tb.sp",
                "pdk=mock180",
                "variant=std",
                "corner=none",
                "temp=85",
                "threads=4",
                "vars=VDD=1.8,CLOAD=1p",
                "raw_mode=none",
                "filetype=ascii",
            ):
                self.assertIn(expected, run_cmd)
            joined = " ".join(run_cmd)
            for forbidden in ("engine=", "errpreset=", "preset=", "format=", "pex_top=", "pex_include="):
                self.assertNotIn(forbidden, joined)

            # 4. Unit checks on corner fallback, archive/binary modes, and invalid raw_mode rejection
            _, fallback_sets = run_flow._build_seancer_sim_spec(
                job_kind="sim.ngspice@1",
                sim_cfg={"job_type": "sim.ngspice@1", "raw_mode": "archive", "filetype": "binary"},
                project={"pdk": {"id": "sky130A"}},
                run_spec={"conditions": {"models": [{"section": "tt_5"}], "options": {"temp": 27}}},
                sim_info={"format": "psfascii"},
                entry_default="tb.sp",
                netlist_input="bundle",
            )
            fb_map = dict(fallback_sets)
            self.assertEqual(fb_map["corner"], "tt")
            self.assertEqual(fb_map["temp"], "27")
            self.assertEqual(fb_map["raw_mode"], "archive")
            self.assertEqual(fb_map["filetype"], "binary")
            self.assertNotIn("format", fb_map)
            self.assertNotIn("engine", fb_map)

            with self.assertRaises(ValueError):
                run_flow._build_seancer_sim_spec(
                    job_kind="sim.ngspice@1",
                    sim_cfg={"job_type": "sim.ngspice@1", "raw_mode": "bogus"},
                    project={"pdk": {"id": "mock180"}},
                    run_spec=None,
                    sim_info=None,
                    entry_default="tb.sp",
                    netlist_input="bundle",
                )

    def test_seancer_open_eda_pa_verify_drc_lvs_pex(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-seancer-pv-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            _make_minimal_repo(root)
            gds = tmp / "ota.gds"
            gds.write_bytes(b"GDS")
            sch = tmp / "ota.sp"
            _write_lf(sch, ".subckt ota_sch in out\n.ends\n")

            cmd_log = tmp / "seancer_pv_cmds.jsonl"
            mock_seancer_py = tmp / "mock_seancer_pv.py"
            _write_lf(
                mock_seancer_py,
                "\n".join(
                    [
                        "import io, json, os, sys, tarfile",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        f"with open({str(cmd_log)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "if 'usage' in args:",
                        "    print(json.dumps({'ok': True, 'can_submit': True, 'balance': 500.0, 'cap': 1000.0}))",
                        "    sys.exit(0)",
                        "if 'run' in args:",
                        "    kind = args[args.index('run') + 1]",
                        "    fail_kind = os.environ.get('MOCK_FAIL_KIND', '')",
                        "    if fail_kind and fail_kind == kind:",
                        "        print(json.dumps({'ok': True, 'handle': 'h-fail', 'state': 'succeeded', 'verdict': 'fail'}))",
                        "        sys.exit(7)",
                        "    verdict = 'none' if kind == 'layout.pa-verify-pex@1' else 'pass'",
                        "    print(json.dumps({'ok': True, 'handle': f'h-{kind}', 'state': 'succeeded', 'verdict': verdict}))",
                        "    sys.exit(0)",
                        "if 'result' in args:",
                        "    out_dir = Path(args[args.index('-o') + 1])",
                        "    out_dir.mkdir(parents=True, exist_ok=True)",
                        "    handle = args[args.index('result') + 1]",
                        "    if 'pex' in handle:",
                        "        (out_dir / 'pex.sp').write_text('* extracted rc\\n.subckt ota_top\\n.ends\\n', encoding='utf-8')",
                        "        with tarfile.open(out_dir / 'pex.tar.gz', 'w:gz') as tf:",
                        "            data = b'* tar pex\\n'",
                        "            ti = tarfile.TarInfo('pex_extra.sp')",
                        "            ti.size = len(data)",
                        "            tf.addfile(ti, io.BytesIO(data))",
                        "        print(json.dumps({'ok': True, 'outputs': {'pex_sp': {'local': 'pex.sp'}, 'pex_archive': {'local': 'pex.tar.gz'}}}))",
                        "    else:",
                        "        print(json.dumps({'ok': True, 'outputs': {}}))",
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
                        "name: seancer-pv-test",
                        "title: Seancer Open-EDA pa-verify Test",
                        "toolchain: {toa: '0.3.4', rnl: '0.7.1', laylark: '0.2.4'}",
                        "pdk: {id: sky130A, maturity: release, path: ''}",
                        "execution:",
                        "  simulator: {backend: ngspice, command: ngspice}",
                        "  drc:",
                        "    backend: seancer",
                        f"    command: {seancer_shim.as_posix()}",
                        "    job_type: layout.pa-verify-drc@1",
                        "    threads: 4",
                        "    save_rdb: true",
                        "    rule: calibre.drc",
                        "    params: {rule: bad_drc, window: '0,0,10,10'}",
                        "  lvs:",
                        "    backend: seancer",
                        f"    command: {seancer_shim.as_posix()}",
                        "    job_type: layout.pa-verify-lvs@1",
                        "    threads: 2",
                        "    save_report: true",
                        "    save_extracted: false",
                        "    rule: calibre.lvs",
                        "    params: {rule: bad_lvs, device_map: false}",
                        "  pex:",
                        "    backend: seancer",
                        f"    command: {seancer_shim.as_posix()}",
                        "    job_type: layout.pa-verify-pex@1",
                        "    mode: c",
                        "    coupling: false",
                        "    extract: rcc",
                        "    rule: calibre.pex",
                        "    netlist_format: calibre",
                        "    params: {extract: rcc, rule: bad_pex, netlist_format: dspf, device_map: false, schematic_top: bad_sch}",
                        "paths: {toa_lib: toa-lib, runs: runs}",
                    ]
                )
                + "\n",
            )

            # 1. DRC + LVS handoff verifies pa-verify sets and strips Calibre-only params
            p_both_ho = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--json",
                    "verify",
                    "--kind",
                    "both",
                    "--gds",
                    str(gds),
                    "--schematic",
                    str(sch),
                    "--top",
                    "ota_top",
                    "--subckt",
                    "ota_sch",
                    "--no-server-device-map",
                    "--run-id",
                    "ut-pv-both-ho",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_both_ho.returncode, 2, p_both_ho.stdout + p_both_ho.stderr)
            both_ho = json.loads(p_both_ho.stdout)
            self.assertEqual(both_ho["status"], "handoff")

            drc_sets = {s["name"]: s["value"] for s in both_ho["drc"]["sets"]}
            self.assertEqual(both_ho["drc"]["job_kind"], "layout.pa-verify-drc@1")
            self.assertEqual(drc_sets, {"pdk": "sky130A", "top": "ota_top", "threads": "4", "save_rdb": "true"})

            lvs_sets = {s["name"]: s["value"] for s in both_ho["lvs"]["sets"]}
            self.assertEqual(both_ho["lvs"]["job_kind"], "layout.pa-verify-lvs@1")
            self.assertEqual(
                lvs_sets,
                {
                    "pdk": "sky130A",
                    "top": "ota_top",
                    "schematic_top": "ota_sch",
                    "threads": "2",
                    "save_report": "true",
                    "save_extracted": "false",
                },
            )
            self.assertNotIn("rule", lvs_sets)
            self.assertNotIn("device_map", lvs_sets)

            # 2. DRC violation returns exit code 7 + state=succeeded + verdict=fail -> failed stage
            with mock.patch.dict(os.environ, {"MOCK_FAIL_KIND": "layout.pa-verify-drc@1"}, clear=False):
                p_drc_fail = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        str(SCRIPTS_DIR / "run_flow.py"),
                        "--root",
                        str(root),
                        "--json",
                        "verify",
                        "--kind",
                        "drc",
                        "--gds",
                        str(gds),
                        "--top",
                        "ota_top",
                        "--submit",
                        "--run-id",
                        "ut-pv-drc-fail",
                    ],
                    capture_output=True,
                    text=True,
                )
            self.assertEqual(p_drc_fail.returncode, 1, p_drc_fail.stdout + p_drc_fail.stderr)
            drc_fail = json.loads(p_drc_fail.stdout)
            self.assertEqual(drc_fail["status"], "failed")
            self.assertEqual(drc_fail["drc"]["returncode"], 7)
            self.assertEqual(drc_fail["drc"]["verdict"], "fail")
            self.assertEqual(drc_fail["drc"]["job_status"], "succeeded")

            # 3. LVS mismatch returns exit code 7 + verdict=fail -> lvs_verdict=mismatch
            with mock.patch.dict(os.environ, {"MOCK_FAIL_KIND": "layout.pa-verify-lvs@1"}, clear=False):
                p_lvs_fail = subprocess.run(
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
                        "ota_top",
                        "--subckt",
                        "ota_sch",
                        "--no-server-device-map",
                        "--submit",
                        "--run-id",
                        "ut-pv-lvs-fail",
                    ],
                    capture_output=True,
                    text=True,
                )
            self.assertEqual(p_lvs_fail.returncode, 1, p_lvs_fail.stdout + p_lvs_fail.stderr)
            lvs_fail = json.loads(p_lvs_fail.stdout)
            self.assertEqual(lvs_fail["status"], "failed")
            self.assertEqual(lvs_fail["lvs_verdict"], "mismatch")
            self.assertEqual(lvs_fail["lvs"]["returncode"], 7)

            # 4. PEX handoff WITHOUT --schematic/--ckt works, maps config mode=c & coupling=false, strips Calibre keys
            p_pex_ho = subprocess.run(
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
                    "--top",
                    "ota_top",
                    "--run-id",
                    "ut-pv-pex-ho",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_pex_ho.returncode, 2, p_pex_ho.stdout + p_pex_ho.stderr)
            pex_ho = json.loads(p_pex_ho.stdout)
            self.assertEqual(pex_ho["status"], "handoff")
            self.assertEqual(pex_ho["pex"]["job_kind"], "layout.pa-verify-pex@1")
            self.assertEqual(pex_ho["pex"]["mode"], "batch")
            self.assertEqual(pex_ho["pex"]["pex_mode"], "c")
            self.assertFalse(pex_ho["pex"]["coupling"])
            self.assertIsNone(pex_ho["pex"]["extract"])
            self.assertEqual([i["name"] for i in pex_ho["pex"]["inputs"]], ["layout"])
            pex_ho_sets = {s["name"]: s["value"] for s in pex_ho["pex"]["sets"]}
            self.assertEqual(pex_ho_sets, {"pdk": "sky130A", "top": "ota_top", "mode": "c", "coupling": "false"})

            # 5. PEX --submit WITHOUT --schematic/--ckt with CLI --pex-mode rc & --pex-no-coupling
            cmd_log.unlink(missing_ok=True)
            p_pex_sub = subprocess.run(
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
                    "--top",
                    "ota_top",
                    "--pex-mode",
                    "rc",
                    "--pex-no-coupling",
                    "--submit",
                    "--run-id",
                    "ut-pv-pex-sub",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_pex_sub.returncode, 0, p_pex_sub.stdout + p_pex_sub.stderr)
            pex_sub = json.loads(p_pex_sub.stdout)
            self.assertEqual(pex_sub["status"], "verified")
            self.assertEqual(pex_sub["pex"]["verdict"], "none")
            self.assertTrue(Path(pex_sub["pex_sp"]).is_file())
            self.assertIn("pex_extra.sp", pex_sub["pex"]["extracted_pex"])

            scalls = [json.loads(ln) for ln in cmd_log.read_text(encoding="utf-8").splitlines()]
            pex_run = next(c for c in scalls if "layout.pa-verify-pex@1" in c)
            self.assertIn("--mode", pex_run)
            self.assertEqual(pex_run[pex_run.index("--mode") + 1], "batch")
            self.assertIn("pdk=sky130A", pex_run)
            self.assertIn("top=ota_top", pex_run)
            self.assertIn("mode=rc", pex_run)
            self.assertIn("coupling=false", pex_run)
            joined_pex = " ".join(pex_run)
            self.assertNotIn("schematic=", joined_pex)
            for forbidden in ("extract=", "rule=", "netlist_format=", "device_map=", "schematic_top="):
                self.assertNotIn(forbidden, joined_pex)

            # 6. PEX --dry-run --submit WITH optional --schematic forwards both layout & schematic inputs
            p_pex_dry = subprocess.run(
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
                    "ota_top",
                    "--submit",
                    "--dry-run",
                    "--run-id",
                    "ut-pv-pex-dry",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_pex_dry.returncode, 0, p_pex_dry.stdout + p_pex_dry.stderr)
            pex_dry = json.loads(p_pex_dry.stdout)
            self.assertEqual([i["name"] for i in pex_dry["pex"]["inputs"]], ["layout", "schematic"])
            self.assertNotIn("schematic_top", {s["name"] for s in pex_dry["pex"]["sets"]})

            # 7. --pex-mode rcc is rejected cleanly on layout.pa-verify-pex@1
            p_bad_mode = subprocess.run(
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
                    "--top",
                    "ota_top",
                    "--pex-mode",
                    "rcc",
                    "--run-id",
                    "ut-pv-pex-bad",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_bad_mode.returncode, 1)
            bad_out = json.loads(p_bad_mode.stdout)
            self.assertIn("expected 'c' or 'rc'", bad_out["error"])

    def test_seancer_spectre_teardown_sigsegv_contract_direct_and_resumed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-seancer-sigsegv-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            _make_minimal_repo(root)

            analyze_py = tmp / "an_sigsegv.py"
            _write_lf(
                analyze_py,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "out_dir = Path(sys.argv[2])",
                        "out_dir.mkdir(parents=True, exist_ok=True)",
                        "(out_dir / 'metrics.json').write_text(json.dumps({'dc_gain_db': 41.5}), encoding='utf-8')",
                    ]
                )
                + "\n",
            )

            mock_toa_py = tmp / "mock_toa_sigsegv.py"
            _write_lf(
                mock_toa_py,
                "\n".join(
                    [
                        "import json, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        "out_dir = Path(args[args.index('-o') + 1])",
                        "out_dir.mkdir(parents=True, exist_ok=True)",
                        "(out_dir / 'input.scs').write_text('simulator lang=spectre\\n', encoding='utf-8')",
                        "run_json = {",
                        "  'top': 'input.scs',",
                        "  'files': [{'path': 'input.scs'}],",
                        "  'simulator': {'results': 'results', 'format': 'psfascii'},",
                        f"  'analysis': {{'entry': {str(analyze_py)!r}}},",
                        "  'conditions': {'models': [{'file': 'm.scs', 'section': 'tt'}], 'options': {'temp': 27}}",
                        "}",
                        "(out_dir / 'toa-run.json').write_text(json.dumps(run_json), encoding='utf-8')",
                        "print(json.dumps({'kind': 'result', 'ok': True}))",
                    ]
                )
                + "\n",
            )
            toa_shim = _make_shim(tmp / "bin", "toa", mock_toa_py)

            mock_seancer_py = tmp / "mock_seancer_sigsegv.py"
            _write_lf(
                mock_seancer_py,
                "\n".join(
                    [
                        "import io, json, os, sys, tarfile",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        "fixture = json.loads(os.environ['MOCK_SEANCER_FIXTURE'])",
                        "task_id = fixture.get('task_id', 'tsk_demo')",
                        "handle = fixture.get('handle', f'srv:sim.spectre@1/{task_id}')",
                        "summary = fixture.get('summary')",
                        "state = fixture.get('state', 'succeeded')",
                        "if 'usage' in args:",
                        "    print(json.dumps({'ok': True, 'can_submit': True, 'balance': 500.0, 'cap': 1000.0}))",
                        "    sys.exit(0)",
                        "if 'run' in args:",
                        "    if fixture.get('defer_run'):",
                        "        print(json.dumps({'ok': True, 'handle': handle, 'task_id': task_id, 'state': 'running'}))",
                        "        sys.exit(4)",
                        "    print(json.dumps({'ok': True, 'handle': handle, 'task_id': task_id, 'state': state, 'verdict': 'none', 'summary': summary}))",
                        "    sys.exit(int(fixture.get('outer_rc', 0)))",
                        "if 'status' in args or 'wait' in args:",
                        "    print(json.dumps({'ok': True, 'tasks': [{'handle': handle, 'task_id': task_id, 'kind': 'sim.spectre@1', 'state': state}]}))",
                        "    sys.exit(int(fixture.get('poll_rc', 0)))",
                        "if 'result' in args:",
                        "    outputs = {}",
                        "    if '-o' in args:",
                        "        out_dir = Path(args[args.index('-o') + 1])",
                        "        out_dir.mkdir(parents=True, exist_ok=True)",
                        "        (out_dir / 'spectre.out').write_text('spectre diagnostic log\\n', encoding='utf-8')",
                        "        with tarfile.open(out_dir / 'raw.tar.gz', 'w:gz') as tf:",
                        "            data = b'waveform data\\n'",
                        "            ti = tarfile.TarInfo('dcOp.dc')",
                        "            ti.size = len(data)",
                        "            tf.addfile(ti, io.BytesIO(data))",
                        "        outputs = {'log': {'local': 'spectre.out'}, 'raw_archive': {'local': 'raw.tar.gz'}}",
                        "    print(json.dumps({'ok': True, 'handle': handle, 'task_id': task_id, 'state': state, 'verdict': 'none', 'summary': summary, 'outputs': outputs}))",
                        "    sys.exit(int(fixture.get('result_rc', 0)))",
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
                        "name: seancer-sigsegv-test",
                        "title: Seancer Spectre Teardown SIGSEGV Contract Test",
                        "toolchain: {toa: '0.3.4', rnl: '0.7.1', laylark: '0.2.4'}",
                        "pdk: {id: mock-ext, maturity: release, path: ''}",
                        "execution:",
                        f"  simulator: {{backend: seancer, command: {seancer_shim.as_posix()}, job_type: sim.spectre@1}}",
                        "  drc: {backend: pa-verify, command: pa-verify}",
                        "  lvs: {backend: pa-verify, command: pa-verify}",
                        "  pex: {backend: pa-verify, command: pa-verify}",
                        "paths: {toa_lib: toa-lib, runs: runs}",
                    ]
                )
                + "\n",
            )

            def _run_direct(run_id: str, fixture: dict[str, Any], extra_args: list[str] | None = None) -> tuple[int, dict[str, Any]]:
                cmd = [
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
                    "tpl_draft-demo",
                    "--submit",
                    "--allow-analyze",
                    "--run-id",
                    run_id,
                    *(extra_args or []),
                ]
                with mock.patch.dict(os.environ, {"MOCK_SEANCER_FIXTURE": json.dumps(fixture)}, clear=False):
                    proc = subprocess.run(cmd, capture_output=True, text=True)
                return proc.returncode, json.loads(proc.stdout)

            def _run_resumed_via_run_dir(
                run_id: str, fixture: dict[str, Any], extra_args: list[str] | None = None
            ) -> tuple[int, dict[str, Any]]:
                deferred = dict(fixture, defer_run=True)
                rc_init, out_init = _run_direct(run_id, deferred)
                self.assertEqual(rc_init, 2, out_init)
                self.assertEqual(out_init["status"], "handoff")
                self.assertEqual(out_init["task_id"], fixture["task_id"])

                cmd_res = [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--json",
                    "sim",
                    "--resume",
                    out_init["run_dir"],
                    "--allow-analyze",
                    *(extra_args or []),
                ]
                with mock.patch.dict(os.environ, {"MOCK_SEANCER_FIXTURE": json.dumps(fixture)}, clear=False):
                    proc = subprocess.run(cmd_res, capture_output=True, text=True)
                return proc.returncode, json.loads(proc.stdout)

            # Fixture 1: Clean completion -> PASS on direct & resumed
            fix1 = {
                "task_id": "tsk_fix1",
                "state": "succeeded",
                "summary": {
                    "errors": 0,
                    "exit_code": 0,
                    "raw_exit_code": 0,
                    "teardown_sigsegv": False,
                },
            }
            for tag, runner in (("direct", _run_direct), ("resumed", _run_resumed_via_run_dir)):
                rc, out = runner(f"ut-f1-{tag}", fix1)
                self.assertEqual(rc, 0, f"Fixture 1 ({tag}): {out}")
                self.assertEqual(out["status"], "verified")
                self.assertTrue(out["verified"])
                self.assertEqual(out["metrics"], {"dc_gain_db": 41.5})
                self.assertFalse(out.get("teardown_sigsegv_recovered", False))
                self.assertFalse(out.get("warnings"))

            # Fixture 2: Waveform-verified teardown SIGSEGV -> PASS with explicit recovery marker;
            # rejected when --strict-sim-exit is passed (direct & resumed)
            fix2 = {
                "task_id": "tsk_fix2",
                "state": "succeeded",
                "summary": {
                    "errors": 0,
                    "exit_code": 139,
                    "raw_exit_code": 139,
                    "teardown_sigsegv": True,
                    "waveform_verified": True,
                    "raw_files": 4,
                },
            }
            for tag, runner, extra in (
                ("direct", _run_direct, []),
                ("resumed", _run_resumed_via_run_dir, ["--wait", "30s"]),
            ):
                rc, out = runner(f"ut-f2-{tag}", fix2, extra)
                self.assertEqual(rc, 0, f"Fixture 2 ({tag}): {out}")
                self.assertEqual(out["status"], "verified")
                self.assertTrue(out["verified"])
                self.assertTrue(out.get("teardown_sigsegv_recovered"))
                self.assertIn("waveform_verified=true", out.get("recovery_note", ""))
                self.assertIn("raw_files=4", out.get("recovery_note", ""))
                self.assertTrue(any("teardown SIGSEGV" in w for w in (out.get("warnings") or [])))
                self.assertTrue(any(s.get("step") == "sim_seancer_teardown_recovery" for s in out["steps"]))
                self.assertEqual(out["metrics"], {"dc_gain_db": 41.5})

                rc_strict, out_strict = runner(f"ut-f2-strict-{tag}", fix2, ["--strict-sim-exit"])
                self.assertEqual(rc_strict, 1, f"Fixture 2 strict ({tag}): {out_strict}")
                self.assertEqual(out_strict["status"], "failed")
                self.assertFalse(out_strict["verified"])
                self.assertIn("--strict-sim-exit", out_strict["error"])
                self.assertEqual(out_strict["task_id"], "tsk_fix2")
                self.assertTrue(any(p.endswith("spectre.out") and Path(p).is_file() for p in out_strict.get("diagnostic_files") or []))

            # Fixture 3: teardown_sigsegv=True WITHOUT waveform_verified=True (missing AND False) -> FAIL-CLOSED
            for sub_name, wv_patch in (("missing", {}), ("false", {"waveform_verified": False})):
                fix3 = {
                    "task_id": f"tsk_fix3_{sub_name}",
                    "state": "succeeded",
                    "summary": {
                        "errors": 0,
                        "exit_code": 139,
                        "raw_exit_code": 139,
                        "teardown_sigsegv": True,
                        **wv_patch,
                    },
                }
                for tag, runner in (("direct", _run_direct), ("resumed", _run_resumed_via_run_dir)):
                    rc, out = runner(f"ut-f3-{sub_name}-{tag}", fix3, ["--cleanup-raw"])
                    self.assertEqual(rc, 1, f"Fixture 3 {sub_name} ({tag}): {out}")
                    self.assertEqual(out["status"], "failed")
                    self.assertFalse(out["ok"])
                    self.assertFalse(out["verified"])
                    self.assertIsNone(out["metrics"])
                    self.assertIn("waveform_verified=true", out["error"])
                    self.assertEqual(out["task_id"], f"tsk_fix3_{sub_name}")
                    # Diagnostic artifacts must be preserved untouched on disk
                    diag = out.get("diagnostic_files") or []
                    self.assertTrue(any(p.endswith("spectre.out") and Path(p).is_file() for p in diag), out)
                    self.assertTrue((Path(out["fetched_dir"]) / "raw.tar.gz").is_file())

            # Fixture 4: Non-zero inner raw_exit_code with outer rc=0 & state="succeeded" -> FAIL-CLOSED
            for sub_name, summary_obj in (
                ("rc1", {"errors": 0, "exit_code": 0, "raw_exit_code": 1, "teardown_sigsegv": False}),
                ("rc139_unflagged", {"errors": 0, "exit_code": 139, "raw_exit_code": 139}),
            ):
                fix4 = {
                    "task_id": f"tsk_fix4_{sub_name}",
                    "state": "succeeded",
                    "summary": summary_obj,
                }
                rc_d, out_d = _run_direct(f"ut-f4-{sub_name}-direct", fix4)
                self.assertEqual(rc_d, 1, f"Fixture 4 {sub_name} (direct): {out_d}")
                self.assertEqual(out_d["status"], "failed")
                self.assertFalse(out_d["verified"])
                self.assertEqual(out_d["task_id"], f"tsk_fix4_{sub_name}")
                self.assertTrue(any(p.endswith("spectre.out") and Path(p).is_file() for p in out_d.get("diagnostic_files") or []))

                # Also exercise direct handle resume (--resume <handle> without --tpl)
                cmd_h = [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    "--json",
                    "sim",
                    "--resume",
                    f"srv:sim.spectre@1/tsk_fix4_{sub_name}",
                    "--run-id",
                    f"ut-f4-{sub_name}-handle",
                ]
                with mock.patch.dict(os.environ, {"MOCK_SEANCER_FIXTURE": json.dumps(fix4)}, clear=False):
                    p_h = subprocess.run(cmd_h, capture_output=True, text=True)
                out_h = json.loads(p_h.stdout)
                self.assertEqual(p_h.returncode, 1, f"Fixture 4 {sub_name} (resumed handle): {out_h}")
                self.assertEqual(out_h["status"], "failed")
                self.assertTrue(out_h.get("resumed"))
                self.assertEqual(out_h["task_id"], f"tsk_fix4_{sub_name}")
                self.assertTrue(any(p.endswith("spectre.out") and Path(p).is_file() for p in out_h.get("diagnostic_files") or []))

            # Unit checks on remaining contract edge cases (-11, errors>0, bool/str errors, mismatched codes, non-Spectre)
            ok_neg11 = run_flow._evaluate_seancer_sim_result(
                job_kind="sim.spectre@1",
                outer_returncode=0,
                payload={"ok": True},
                state="succeeded",
                verdict="none",
                summary={"errors": 0, "exit_code": -11, "raw_exit_code": 139, "teardown_sigsegv": True, "waveform_verified": True},
            )
            self.assertTrue(ok_neg11["ok"])
            self.assertTrue(ok_neg11["teardown_sigsegv_recovered"])

            for bad_kind, bad_state, bad_summary in (
                ("sim.spectre@1", "succeeded", {"errors": 1, "exit_code": 0, "raw_exit_code": 0}),
                ("sim.spectre@1", "succeeded", {"errors": 1, "exit_code": 139, "raw_exit_code": 139, "teardown_sigsegv": True, "waveform_verified": True}),
                ("sim.spectre@1", "succeeded", {"errors": True, "exit_code": 0, "raw_exit_code": 0}),
                ("sim.spectre@1", "succeeded", {"errors": "0", "exit_code": 0, "raw_exit_code": 0}),
                ("sim.spectre@1", "succeeded", {"errors": 0, "exit_code": 0, "raw_exit_code": 139, "teardown_sigsegv": True, "waveform_verified": True}),
                ("sim.spectre@1", "succeeded", {"errors": 0, "teardown_sigsegv": True, "waveform_verified": True}),
                ("sim.spectre@1", "failed", {"errors": 0, "exit_code": 0, "raw_exit_code": 0}),
                ("sim.ngspice@1", "succeeded", {"errors": 0, "exit_code": 139, "raw_exit_code": 139, "teardown_sigsegv": True, "waveform_verified": True}),
            ):
                res_bad = run_flow._evaluate_seancer_sim_result(
                    job_kind=bad_kind,
                    outer_returncode=0,
                    payload={"ok": True},
                    state=bad_state,
                    verdict="none",
                    summary=bad_summary,
                )
                self.assertFalse(res_bad["ok"], f"Expected fail-closed for {bad_kind}/{bad_state}/{bad_summary}")
                self.assertEqual(res_bad["status"], "failed")

    def test_seancer_calibre_pex_ground_export_and_reference_net(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pa-ut-pex-gnd-") as td:
            tmp = Path(td)
            root = tmp / "repo"
            _make_minimal_repo(root)
            gds = tmp / "top.gds"
            gds.write_bytes(b"GDS")
            sch = tmp / "top.cdl"
            _write_lf(sch, ".SUBCKT top a b\n.ENDS\n")

            cmd_log = tmp / "seancer_pex_gnd_cmds.jsonl"
            mock_seancer_py = tmp / "mock_seancer_pex_gnd.py"
            _write_lf(
                mock_seancer_py,
                "\n".join(
                    [
                        "import json, os, sys",
                        "from pathlib import Path",
                        "args = sys.argv[1:]",
                        f"with open({str(cmd_log)!r}, 'a', encoding='utf-8') as fh:",
                        "    fh.write(json.dumps(args) + '\\n')",
                        "if 'usage' in args:",
                        "    print(json.dumps({'ok': True, 'can_submit': True, 'balance': 500.0, 'cap': 1000.0}))",
                        "    sys.exit(0)",
                        "ref_net = json.loads(os.environ.get('MOCK_REF_NET', 'null'))",
                        "summary = {'reference_net': ref_net} if ref_net is not None else {}",
                        "if 'run' in args:",
                        "    print(json.dumps({'ok': True, 'handle': 'h-pex-gnd', 'state': 'succeeded', 'verdict': 'none', 'summary': summary}))",
                        "    sys.exit(0)",
                        "if 'result' in args:",
                        "    if '-o' in args:",
                        "        Path(args[args.index('-o') + 1]).mkdir(parents=True, exist_ok=True)",
                        "    print(json.dumps({'ok': True, 'handle': 'h-pex-gnd', 'state': 'succeeded', 'verdict': 'none', 'summary': summary, 'outputs': {}}))",
                        "    sys.exit(0)",
                        "print(json.dumps({'ok': True}))",
                    ]
                )
                + "\n",
            )
            seancer_shim = _make_shim(tmp / "bin", "seancer", mock_seancer_py)

            def _write_proj(pex_block: str) -> None:
                _write_lf(
                    root / "project.yaml",
                    "\n".join(
                        [
                            "schema: plain-analog-project/1",
                            "name: pex-gnd-test",
                            "title: PEX Ground & Reference Net Test",
                            "toolchain: {toa: '0.3.4', rnl: '0.7.2', laylark: '0.2.4'}",
                            "pdk: {id: mock-ext, maturity: release, path: ''}",
                            "execution:",
                            "  simulator: {backend: ngspice, command: ngspice}",
                            "  drc: {backend: pa-verify, command: pa-verify}",
                            "  lvs: {backend: pa-verify, command: pa-verify}",
                            f"  pex: {pex_block}",
                            "paths: {runs: runs}",
                        ]
                    )
                    + "\n",
                )

            def _run_verify(
                run_id: str, extra: list[str], *, ref_net: dict[str, Any] | None = None, as_json: bool = True
            ) -> subprocess.CompletedProcess[str]:
                cmd = [
                    sys.executable,
                    "-B",
                    str(SCRIPTS_DIR / "run_flow.py"),
                    "--root",
                    str(root),
                    *(["--json"] if as_json else []),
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
                    run_id,
                    *extra,
                ]
                env = dict(os.environ)
                env["MOCK_REF_NET"] = json.dumps(ref_net)
                return subprocess.run(cmd, capture_output=True, text=True, env=env)

            # 1. Default calibre-pex@1 omits ground & ground_export when not passed
            _write_proj(
                f"{{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.calibre-pex@1, mode: batch, extract: rcc}}"
            )
            p_def = _run_verify("ut-gnd-default", ["--submit", "--dry-run"])
            self.assertEqual(p_def.returncode, 0, p_def.stdout + p_def.stderr)
            def_sets = {s["name"]: s["value"] for s in json.loads(p_def.stdout)["pex"]["sets"]}
            self.assertNotIn("ground", def_sets)
            self.assertNotIn("ground_export", def_sets)

            # 2. Dry-run + handoff + submit with --pex-ground VSUB_CHIP --pex-ground-export global
            p_dry = _run_verify(
                "ut-gnd-dry",
                ["--pex-ground", "VSUB_CHIP", "--pex-ground-export", "global", "--submit", "--dry-run"],
            )
            self.assertEqual(p_dry.returncode, 0, p_dry.stdout + p_dry.stderr)
            dry_out = json.loads(p_dry.stdout)
            dry_sets = {s["name"]: s["value"] for s in dry_out["pex"]["sets"]}
            self.assertEqual(dry_sets["ground"], "VSUB_CHIP")
            self.assertEqual(dry_sets["ground_export"], "global")
            self.assertIn("ground=VSUB_CHIP", dry_out["pex"]["cmd"])
            self.assertIn("ground_export=global", dry_out["pex"]["cmd"])

            p_ho = _run_verify(
                "ut-gnd-ho",
                ["--pex-ground", "0", "--pex-ground-export", "global"],
            )
            self.assertEqual(p_ho.returncode, 2, p_ho.stdout + p_ho.stderr)
            ho_out = json.loads(p_ho.stdout)
            ho_sets = {s["name"]: s["value"] for s in ho_out["pex"]["sets"]}
            self.assertEqual(ho_sets["ground"], "0")
            self.assertEqual(ho_sets["ground_export"], "global")
            self.assertEqual(ho_out["pex"]["ground"], "0")
            self.assertEqual(ho_out["pex"]["ground_export"], "global")
            ho_doc = json.loads(Path(ho_out["pex"]["handoff"]).read_text(encoding="utf-8"))
            self.assertEqual(ho_doc["ground"], "0")
            self.assertEqual(ho_doc["ground_export"], "global")

            # Config-level ground: 0 (parsed as YAML int 0) + ground_export: none also forwards cleanly
            _write_proj(
                f"{{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.calibre-pex@1, mode: batch, extract: rcc, ground: 0, ground_export: none}}"
            )
            p_cfg_ho = _run_verify("ut-gnd-cfg-zero", [])
            self.assertEqual(p_cfg_ho.returncode, 2, p_cfg_ho.stdout + p_cfg_ho.stderr)
            cfg_sets = {s["name"]: s["value"] for s in json.loads(p_cfg_ho.stdout)["pex"]["sets"]}
            self.assertEqual(cfg_sets["ground"], "0")
            self.assertEqual(cfg_sets["ground_export"], "none")

            # 3. Submit with reference_net binding="port" -> propagated cleanly with ZERO warnings
            cmd_log.unlink(missing_ok=True)
            ref_port = {"net": "VSS", "binding": "port", "warnings": []}
            p_port = _run_verify(
                "ut-gnd-port",
                ["--pex-ground", "VSUB_CHIP", "--pex-ground-export", "global", "--submit"],
                ref_net=ref_port,
            )
            self.assertEqual(p_port.returncode, 0, p_port.stdout + p_port.stderr)
            port_out = json.loads(p_port.stdout)
            self.assertEqual(port_out["status"], "verified")
            self.assertEqual(port_out["reference_net"], ref_port)
            self.assertEqual(port_out["pex"]["reference_net"], ref_port)
            self.assertNotIn("warnings", port_out)
            logged = [json.loads(ln) for ln in cmd_log.read_text(encoding="utf-8").splitlines()]
            run_call = next(c for c in logged if "layout.calibre-pex@1" in c)
            self.assertIn("ground=VSUB_CHIP", run_call)
            self.assertIn("ground_export=global", run_call)

            # 4. Submit with reference_net binding="floating_internal" -> non-blocking warning (rc=0)
            ref_float = {
                "net": "0",
                "binding": "floating_internal",
                "warnings": ["ground net '0' is internal to extracted subcircuit"],
            }
            p_float = _run_verify(
                "ut-gnd-float",
                ["--pex-ground", "0", "--submit"],
                ref_net=ref_float,
            )
            self.assertEqual(p_float.returncode, 0, p_float.stdout + p_float.stderr)
            float_out = json.loads(p_float.stdout)
            self.assertEqual(float_out["status"], "verified")
            self.assertTrue(float_out["verified"])
            self.assertEqual(float_out["reference_net"], ref_float)
            self.assertTrue(any("floating_internal" in w for w in float_out.get("warnings") or []))
            self.assertTrue(
                any("internal to extracted subcircuit" in w for w in float_out.get("warnings") or [])
            )
            self.assertTrue(any(s.get("step") == "pex_reference_net_warning" for s in float_out["steps"]))

            # Also verify human CLI output prints explicit [warning] reminder and still exits 0
            p_float_txt = _run_verify(
                "ut-gnd-float-txt",
                ["--pex-ground", "0", "--submit"],
                ref_net=ref_float,
                as_json=False,
            )
            self.assertEqual(p_float_txt.returncode, 0, p_float_txt.stdout + p_float_txt.stderr)
            self.assertIn("[warning]", p_float_txt.stdout)
            self.assertIn("floating_internal", p_float_txt.stdout)

            # 5. layout.pa-verify-pex@1 rejects --pex-ground cleanly with guidance to --pex-stack / --stack
            _write_proj(
                f"{{backend: seancer, command: {seancer_shim.as_posix()}, job_type: layout.pa-verify-pex@1}}"
            )
            p_rej = _run_verify("ut-gnd-pa-verify-rej", ["--pex-ground", "VSS"])
            self.assertEqual(p_rej.returncode, 1)
            rej_out = json.loads(p_rej.stdout)
            self.assertIn("layout.pa-verify-pex@1", rej_out["error"])
            self.assertIn("substrate_net", rej_out["error"])


if __name__ == "__main__":
    unittest.main()
