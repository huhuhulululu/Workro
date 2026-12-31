"""Tests for W4-4: non-editable wheel packaging completeness, v1.0.0 release readiness, and lease.sh syntax."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional
import unittest
from unittest.mock import patch

import workro
from workro import intake_split, policy


REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
CHANGELOG_PATH = REPO_ROOT / "CHANGELOG.md"
RELEASE_CHECKLIST_PATH = REPO_ROOT / "docs" / "release-checklist.md"
CATALOG_PATH = REPO_ROOT / "catalog" / "model-info.json"
SKILL_PATH = REPO_ROOT / "skills" / "workro-decompose" / "SKILL.md"
LEASE_SH_PATH = REPO_ROOT / "vendor" / "legacy" / "scripts" / "vm" / "lease.sh"
_PACKAGING_FILES = ("pyproject.toml", "README.md", "LICENSE", "CHANGELOG.md")
_PACKAGING_DIRS = ("src/workro", "config", "catalog", "skills")


def _read_pyproject() -> Dict[str, Any]:
    text = PYPROJECT_PATH.read_text(encoding="utf-8")
    if sys.version_info >= (3, 11):
        import tomllib

        return tomllib.loads(text)

    # Python 3.9/3.10 stdlib-only parser for the flat/list TOML tables in pyproject.toml.
    section = ""
    parsed: Dict[str, Any] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        sec_match = re.match(r"^\[([^\]]+)\]$", line)
        if sec_match:
            section = sec_match.group(1).strip()
            continue
        if "=" not in line:
            continue
        key, val = [part.strip() for part in line.split("=", 1)]
        key = key.strip('"')
        target = parsed
        for part in section.split("."):
            if not part:
                continue
            target = target.setdefault(part, {})
        if val.startswith('"') and val.endswith('"'):
            target[key] = val[1:-1]
        elif val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            target[key] = [item.strip().strip('"') for item in inner.split(",") if item.strip()]
        else:
            target[key] = val
    return parsed


def _has_wheel_build_backend(python_exe: str) -> bool:
    """Return True if python_exe can build a setuptools wheel offline without build isolation."""
    probe = (
        "import importlib.util, re, setuptools, setuptools.build_meta\n"
        "m = re.match(r'^(\\d+)', str(getattr(setuptools, '__version__', '') or ''))\n"
        "major = int(m.group(1)) if m else 0\n"
        "has_bdist = (\n"
        "    importlib.util.find_spec('setuptools.command.bdist_wheel') is not None\n"
        "    or importlib.util.find_spec('wheel.bdist_wheel') is not None\n"
        ")\n"
        "raise SystemExit(0 if (has_bdist and major >= 61) else 1)\n"
    )
    proc = subprocess.run(
        [python_exe, "-c", probe],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return proc.returncode == 0


def _materialize_target_from_pyproject(target: Path, data: Dict[str, Any]) -> None:
    """Materialize the exact --target layout declared by pyproject.toml when setuptools/wheel is absent."""
    st_cfg = data["tool"]["setuptools"]
    package_dir = st_cfg["package-dir"]
    package_data = st_cfg.get("package-data", {})
    for pkg in st_cfg["packages"]:
        src_root = REPO_ROOT / package_dir[pkg]
        dst_root = target / Path(*pkg.split("."))
        dst_root.mkdir(parents=True, exist_ok=True)
        for py_file in sorted(src_root.glob("*.py")):
            shutil.copy2(py_file, dst_root / py_file.name)
        for pattern in package_data.get(pkg, []):
            for matched in sorted(src_root.glob(pattern)):
                if matched.is_file():
                    shutil.copy2(matched, dst_root / matched.name)
    for dest_rel, files in st_cfg.get("data-files", {}).items():
        dest_dir = target / dest_rel
        dest_dir.mkdir(parents=True, exist_ok=True)
        for src_rel in files:
            src_path = REPO_ROOT / src_rel
            shutil.copy2(src_path, dest_dir / src_path.name)
    pkg_name = data["project"]["name"].replace("-", "_").lower()
    version = data["project"]["version"]
    dist_info = target / f"{pkg_name}-{version}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {pkg_name}\nVersion: {version}\n",
        encoding="utf-8",
    )


def _stage_packaging_source(dst: Path) -> None:
    """Copy minimal packaging inputs into an isolated temp tree so wheel builds never touch REPO_ROOT."""
    dst.mkdir(parents=True, exist_ok=True)
    for rel_file in _PACKAGING_FILES:
        src_file = REPO_ROOT / rel_file
        if src_file.is_file():
            shutil.copy2(src_file, dst / rel_file)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", "*.egg-info")
    for rel_dir in _PACKAGING_DIRS:
        src_dir = REPO_ROOT / rel_dir
        target_dir = dst / rel_dir
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src_dir, target_dir, ignore=ignore)


class WheelPackagingCompletenessTests(unittest.TestCase):
    _wheel_tmp: Optional[tempfile.TemporaryDirectory] = None
    _built_wheel: Optional[Path] = None
    _wheel_checked: bool = False

    @classmethod
    def _ensure_built_wheel(cls) -> Optional[Path]:
        if cls._wheel_checked:
            return cls._built_wheel
        cls._wheel_checked = True
        if not _has_wheel_build_backend(sys.executable):
            return None
        tmp = tempfile.TemporaryDirectory(prefix="workro-w4-wheel-build-")
        try:
            build_root = Path(tmp.name).resolve()
            staged_src = build_root / "src-pkg"
            wheel_dir = build_root / "wheels"
            wheel_dir.mkdir()
            _stage_packaging_source(staged_src)
            build = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "wheel",
                    "--no-index",
                    "--no-build-isolation",
                    "--no-deps",
                    "--wheel-dir",
                    str(wheel_dir),
                    str(staged_src),
                ],
                capture_output=True,
                text=True,
                cwd=str(build_root),
                timeout=120,
            )
            if build.returncode != 0:
                raise AssertionError(f"pip wheel failed:\n{build.stderr}\n{build.stdout}")
            wheels = sorted(wheel_dir.glob("workro-*.whl"))
            if len(wheels) != 1:
                raise AssertionError(f"expected 1 built wheel in {wheel_dir}, got {wheels}")
            cls._wheel_tmp = tmp
            cls._built_wheel = wheels[0]
            return cls._built_wheel
        except Exception:
            cls._wheel_checked = False
            tmp.cleanup()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._wheel_tmp is not None:
            cls._wheel_tmp.cleanup()
            cls._wheel_tmp = None
        cls._built_wheel = None
        cls._wheel_checked = False
        super().tearDownClass()

    def _install_wheel_to_target(self, target: Path, data: Dict[str, Any], *, cwd: Path) -> None:
        wheel = self._ensure_built_wheel()
        if wheel is not None:
            install = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "--no-index",
                    "--no-deps",
                    str(wheel),
                    "--target",
                    str(target),
                ],
                capture_output=True,
                text=True,
                cwd=str(cwd),
                timeout=120,
            )
            self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        else:
            _materialize_target_from_pyproject(target, data)

    def test_pyproject_declares_catalog_and_skill_data_files(self) -> None:
        data = _read_pyproject()
        data_files = data["tool"]["setuptools"]["data-files"]
        self.assertEqual(data_files["share/workro/catalog"], ["catalog/model-info.json"])
        self.assertEqual(
            data_files["share/workro/skills/workro-decompose"],
            ["skills/workro-decompose/SKILL.md"],
        )

    def test_wheel_build_backend_rejects_setuptools_below_61(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-w4-setuptools-old-") as tmp:
            stub_root = Path(tmp).resolve()
            st_pkg = stub_root / "setuptools"
            (st_pkg / "command").mkdir(parents=True)
            (st_pkg / "__init__.py").write_text('__version__ = "58.0.4"\n', encoding="utf-8")
            (st_pkg / "build_meta.py").write_text("", encoding="utf-8")
            (st_pkg / "command" / "__init__.py").write_text("", encoding="utf-8")
            (st_pkg / "command" / "bdist_wheel.py").write_text("", encoding="utf-8")
            with patch.dict(os.environ, {"PYTHONPATH": str(stub_root)}):
                self.assertFalse(_has_wheel_build_backend(sys.executable))

    def test_wheel_install_resolves_catalog_skill_and_init_outside_checkout(self) -> None:
        data = _read_pyproject()
        expected_catalog_bytes = CATALOG_PATH.read_bytes()
        expected_skill_bytes = SKILL_PATH.read_bytes()
        expected_models = sorted(policy.load_catalog_models(CATALOG_PATH) or ())
        self.assertTrue(expected_models)

        with tempfile.TemporaryDirectory(prefix="workro-w4-wheel-") as tmp:
            root = Path(tmp).resolve()
            target = root / "target"
            outside = root / "outside"
            outside.mkdir()

            self._install_wheel_to_target(target, data, cwd=outside)

            env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "WORKRO_CONFIG_DIR")}
            env["PYTHONPATH"] = str(target)

            probe_code = (
                "import json\n"
                "from pathlib import Path\n"
                "import workro\n"
                "from workro import intake_split, policy\n"
                "cat_path = policy.default_catalog_path()\n"
                "skill_path = intake_split.default_skill_path()\n"
                "models = policy.load_catalog_models()\n"
                "skill_text = intake_split.load_skill_text()\n"
                "err = policy.validate_routing_catalog({'ratings': [{'id': 'r1', 'model': sorted(models)[0]}]})\n"
                "print(json.dumps({\n"
                "    'workro_file': str(Path(workro.__file__).resolve()),\n"
                "    'catalog_path': str(cat_path),\n"
                "    'catalog_is_symlink': cat_path.is_symlink(),\n"
                "    'catalog_hex': cat_path.read_bytes().hex(),\n"
                "    'models': sorted(models) if models else [],\n"
                "    'validate_err': err,\n"
                "    'skill_path': str(skill_path),\n"
                "    'skill_is_symlink': skill_path.is_symlink(),\n"
                "    'skill_hex': skill_path.read_bytes().hex(),\n"
                "    'skill_len': len(skill_text),\n"
                "}))\n"
            )
            proc = subprocess.run(
                [sys.executable, "-B", "-c", probe_code],
                capture_output=True,
                text=True,
                cwd=str(outside),
                env=env,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            info = json.loads(proc.stdout)

            self.assertTrue(Path(info["workro_file"]).is_relative_to(target), info)
            self.assertTrue(Path(info["catalog_path"]).is_relative_to(target), info)
            self.assertFalse(info["catalog_is_symlink"])
            self.assertEqual(bytes.fromhex(info["catalog_hex"]), expected_catalog_bytes)
            self.assertEqual(info["models"], expected_models)
            self.assertIsNone(info["validate_err"])

            self.assertTrue(Path(info["skill_path"]).is_relative_to(target), info)
            self.assertFalse(info["skill_is_symlink"])
            self.assertEqual(bytes.fromhex(info["skill_hex"]), expected_skill_bytes)
            self.assertGreater(info["skill_len"], 0)

            out_cfg = root / "init-cfg"
            init_proc = subprocess.run(
                [sys.executable, "-m", "workro", "init", "--config-dir", str(out_cfg)],
                capture_output=True,
                text=True,
                cwd=str(outside),
                env=env,
                timeout=30,
            )
            self.assertEqual(init_proc.returncode, 0, init_proc.stderr + init_proc.stdout)
            self.assertTrue(json.loads(init_proc.stdout)["ok"])

    def test_checkout_preferred_and_symlinks_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-w4-sec-") as tmp:
            root = Path(tmp).resolve()
            # 1. Checkout tree is preferred over bundled data when both exist.
            repo = root / "repo"
            pkg = repo / "src" / "workro"
            pkg.mkdir(parents=True)
            (repo / "pyproject.toml").write_text("[project]\nname = 'workro'\n", encoding="utf-8")
            fake_policy = pkg / "policy.py"
            fake_split = pkg / "intake_split.py"
            fake_policy.write_text("# stub\n", encoding="utf-8")
            fake_split.write_text("# stub\n", encoding="utf-8")

            co_cat = repo / "catalog" / "model-info.json"
            co_cat.parent.mkdir(parents=True)
            co_cat.write_text('[{"model":"checkout-model"}]\n', encoding="utf-8")
            bd_cat = pkg / "_bundled_catalog" / "model-info.json"
            bd_cat.parent.mkdir(parents=True)
            bd_cat.write_text('[{"model":"bundled-model"}]\n', encoding="utf-8")

            co_skill = repo / "skills" / "workro-decompose" / "SKILL.md"
            co_skill.parent.mkdir(parents=True)
            co_skill.write_text("checkout skill\n", encoding="utf-8")
            bd_skill = pkg / "_bundled_skills" / "workro-decompose" / "SKILL.md"
            bd_skill.parent.mkdir(parents=True)
            bd_skill.write_text("bundled skill\n", encoding="utf-8")

            with patch.object(policy, "__file__", str(fake_policy)), patch.object(
                intake_split, "__file__", str(fake_split)
            ):
                self.assertEqual(policy.default_catalog_path(), co_cat)
                self.assertEqual(policy.load_catalog_models(), frozenset({"checkout-model"}))
                self.assertEqual(intake_split.default_skill_path(), co_skill)
                self.assertEqual(intake_split.load_skill_text(), "checkout skill\n")

                # 2. Symlink at checkout path fails closed (never falls back to bundled copy).
                co_cat.unlink()
                co_cat.symlink_to(bd_cat)
                self.assertEqual(policy.default_catalog_path(), co_cat)
                self.assertIsNone(policy.load_catalog_models())

                co_skill.unlink()
                co_skill.symlink_to(bd_skill)
                self.assertEqual(intake_split.default_skill_path(), co_skill)
                with self.assertRaises(intake_split.SplitRefused) as raised:
                    intake_split.load_skill_text()
                self.assertEqual(raised.exception.kind, "skill_unreadable")

            # 3. Symlinked bundled file or directory fails closed when checkout copy is absent.
            wheel_root = root / "wheel"
            w_pkg = wheel_root / "workro"
            w_pkg.mkdir(parents=True)
            w_policy = w_pkg / "policy.py"
            w_split = w_pkg / "intake_split.py"
            w_policy.write_text("# stub\n", encoding="utf-8")
            w_split.write_text("# stub\n", encoding="utf-8")

            decoy_cat = root / "decoy-catalog.json"
            decoy_cat.write_text('[{"model":"decoy"}]\n', encoding="utf-8")
            decoy_skill = root / "decoy-skill.md"
            decoy_skill.write_text("decoy skill\n", encoding="utf-8")

            share_cat = wheel_root / "share" / "workro" / "catalog" / "model-info.json"
            share_cat.parent.mkdir(parents=True)
            share_cat.symlink_to(decoy_cat)

            share_skill_dir = wheel_root / "share" / "workro" / "skills"
            share_skill_dir.mkdir(parents=True)
            decoy_dir = root / "decoy-skill-dir"
            decoy_dir.mkdir()
            (decoy_dir / "SKILL.md").write_text("decoy dir skill\n", encoding="utf-8")
            (share_skill_dir / "workro-decompose").symlink_to(decoy_dir, target_is_directory=True)

            with patch.object(policy, "__file__", str(w_policy)), patch.object(
                intake_split, "__file__", str(w_split)
            ):
                self.assertIsNone(policy.load_catalog_models())
                with self.assertRaises(intake_split.SplitRefused) as raised:
                    intake_split.load_skill_text()
                self.assertEqual(raised.exception.kind, "skill_unreadable")

    def test_synthetic_src_checkout_without_pyproject_resolves_assets(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-w4-deployed-co-") as tmp:
            root = Path(tmp).resolve()
            checkout = root / "deploy-root" / "checkouts" / "deadbeef"
            pkg = checkout / "src" / "workro"
            pkg.mkdir(parents=True)
            self.assertFalse((checkout / "pyproject.toml").exists())

            fake_policy = pkg / "policy.py"
            fake_split = pkg / "intake_split.py"
            fake_policy.write_text("# stub\n", encoding="utf-8")
            fake_split.write_text("# stub\n", encoding="utf-8")

            co_cat = checkout / "catalog" / "model-info.json"
            co_cat.parent.mkdir(parents=True)
            co_cat.write_text('[{"model":"deployed-checkout-model"}]\n', encoding="utf-8")

            co_skill = checkout / "skills" / "workro-decompose" / "SKILL.md"
            co_skill.parent.mkdir(parents=True)
            co_skill.write_text("deployed checkout skill\n", encoding="utf-8")

            with patch.object(policy, "__file__", str(fake_policy)), patch.object(
                intake_split, "__file__", str(fake_split)
            ):
                self.assertEqual(policy.default_catalog_path(), co_cat)
                self.assertEqual(policy.load_catalog_models(), frozenset({"deployed-checkout-model"}))
                self.assertEqual(intake_split.default_skill_path(), co_skill)
                self.assertEqual(intake_split.load_skill_text(), "deployed checkout skill\n")

                # If src/ cannot be inspected, fail closed and never climb to parents[2].
                with patch.object(policy.os, "scandir", side_effect=PermissionError("denied")):
                    self.assertIsNone(policy.load_catalog_models())
                    with self.assertRaises(intake_split.SplitRefused) as raised:
                        intake_split.load_skill_text()
                    self.assertEqual(raised.exception.kind, "skill_unreadable")

    def test_target_install_ignores_decoy_parent_assets(self) -> None:
        data = _read_pyproject()
        expected_catalog_bytes = CATALOG_PATH.read_bytes()
        expected_skill_text = SKILL_PATH.read_text(encoding="utf-8")
        expected_models = sorted(policy.load_catalog_models(CATALOG_PATH) or ())
        self.assertTrue(expected_models)

        with tempfile.TemporaryDirectory(prefix="workro-w4-target-decoy-") as tmp:
            root = Path(tmp).resolve()
            outside = root / "outside"
            outside.mkdir()

            def _install_to(dst: Path) -> None:
                self._install_wheel_to_target(dst, data, cwd=outside)
                self.assertTrue(list(dst.glob("workro-*.dist-info")), f"missing dist-info in {dst}")

            # Create unrelated decoy assets (and even pyproject.toml) in the parent directory of --target.
            decoy_cat = root / "catalog" / "model-info.json"
            decoy_cat.parent.mkdir(parents=True)
            decoy_cat.write_text('[{"model":"stale"}]', encoding="utf-8")

            decoy_skill = root / "skills" / "workro-decompose" / "SKILL.md"
            decoy_skill.parent.mkdir(parents=True)
            decoy_skill.write_text("stale instructions", encoding="utf-8")
            (root / "pyproject.toml").write_text("[project]\nname = 'decoy'\n", encoding="utf-8")

            base_env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "WORKRO_CONFIG_DIR")}
            probe_code = (
                "import json\n"
                "from pathlib import Path\n"
                "from workro import intake_split, policy\n"
                "cat_path = policy.default_catalog_path()\n"
                "skill_path = intake_split.default_skill_path()\n"
                "models = policy.load_catalog_models()\n"
                "skill_text = intake_split.load_skill_text()\n"
                "print(json.dumps({\n"
                "    'catalog_path': str(cat_path),\n"
                "    'catalog_hex': cat_path.read_bytes().hex(),\n"
                "    'models': sorted(models) if models else [],\n"
                "    'skill_path': str(skill_path),\n"
                "    'skill_text': skill_text,\n"
                "}))\n"
            )

            for target_name in ("target", "src"):
                target = root / target_name
                _install_to(target)

                env = dict(base_env, PYTHONPATH=str(target))
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", probe_code],
                    capture_output=True,
                    text=True,
                    cwd=str(outside),
                    env=env,
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                info = json.loads(proc.stdout)

                expected_cat_path = target / "share" / "workro" / "catalog" / "model-info.json"
                expected_skill_path = target / "share" / "workro" / "skills" / "workro-decompose" / "SKILL.md"
                self.assertEqual(Path(info["catalog_path"]), expected_cat_path)
                self.assertEqual(bytes.fromhex(info["catalog_hex"]), expected_catalog_bytes)
                self.assertEqual(info["models"], expected_models)
                self.assertNotIn("stale", info["models"])

                self.assertEqual(Path(info["skill_path"]), expected_skill_path)
                self.assertEqual(info["skill_text"], expected_skill_text)
                self.assertNotEqual(info["skill_text"], "stale instructions")

                # Removing packaged share/workro assets fails closed instead of falling back to decoy parent files.
                shutil.rmtree(target / "share")
                with patch.object(policy, "__file__", str(target / "workro" / "policy.py")), patch.object(
                    intake_split, "__file__", str(target / "workro" / "intake_split.py")
                ):
                    self.assertIsNone(policy.load_catalog_models())
                    with self.assertRaises(intake_split.SplitRefused) as raised:
                        intake_split.load_skill_text()
                    self.assertEqual(raised.exception.kind, "skill_unreadable")

    def test_target_install_symlinked_share_never_climbs_to_ancestor_decoy(self) -> None:
        data = _read_pyproject()
        with tempfile.TemporaryDirectory(prefix="workro-w4-target-climb-") as tmp:
            ancestor = Path(tmp).resolve()
            outside = ancestor / "outside"
            outside.mkdir()
            target = ancestor / "a" / "b" / "src"

            decoy_cat = ancestor / "share" / "workro" / "catalog" / "model-info.json"
            decoy_cat.parent.mkdir(parents=True)
            decoy_cat.write_text('[{"model":"stale-ancestor"}]\n', encoding="utf-8")

            decoy_skill = ancestor / "share" / "workro" / "skills" / "workro-decompose" / "SKILL.md"
            decoy_skill.parent.mkdir(parents=True)
            decoy_skill.write_text("stale ancestor skill\n", encoding="utf-8")

            self._install_wheel_to_target(target, data, cwd=outside)
            self.assertTrue(list(target.glob("workro-*.dist-info")), f"missing dist-info in {target}")

            # Replace <target>/share with a symlink pointing to the decoy <d>/share tree.
            target_share = target / "share"
            shutil.rmtree(target_share)
            target_share.symlink_to(ancestor / "share", target_is_directory=True)

            base_env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "WORKRO_CONFIG_DIR")}
            env = dict(base_env, PYTHONPATH=str(target))
            fail_closed_probe = (
                "import json\n"
                "from workro import intake_split, policy\n"
                "cat_path = str(policy.default_catalog_path())\n"
                "skill_path = str(intake_split.default_skill_path())\n"
                "models = policy.load_catalog_models()\n"
                "skill_err = None\n"
                "skill_text = None\n"
                "try:\n"
                "    skill_text = intake_split.load_skill_text()\n"
                "except intake_split.SplitRefused as exc:\n"
                "    skill_err = exc.kind\n"
                "print(json.dumps({\n"
                "    'catalog_path': cat_path,\n"
                "    'skill_path': skill_path,\n"
                "    'models': sorted(models) if models is not None else None,\n"
                "    'skill_err': skill_err,\n"
                "    'skill_text': skill_text,\n"
                "}))\n"
            )

            proc = subprocess.run(
                [sys.executable, "-B", "-c", fail_closed_probe],
                capture_output=True,
                text=True,
                cwd=str(outside),
                env=env,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            info = json.loads(proc.stdout)
            self.assertEqual(Path(info["catalog_path"]), target_share)
            self.assertEqual(Path(info["skill_path"]), target_share)
            self.assertIsNone(info["models"])
            self.assertEqual(info["skill_err"], "skill_unreadable")
            self.assertIsNone(info["skill_text"])

            # Removing <target>/share entirely also fails closed and never climbs parents[4] to <d>/share/workro.
            target_share.unlink()
            proc_missing = subprocess.run(
                [sys.executable, "-B", "-c", fail_closed_probe],
                capture_output=True,
                text=True,
                cwd=str(outside),
                env=env,
                timeout=30,
            )
            self.assertEqual(proc_missing.returncode, 0, proc_missing.stderr + proc_missing.stdout)
            info_missing = json.loads(proc_missing.stdout)
            self.assertIsNone(info_missing["models"])
            self.assertEqual(info_missing["skill_err"], "skill_unreadable")
            self.assertIsNone(info_missing["skill_text"])

    def test_standard_venv_prefix_layout_resolves_bundled_data(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-w4-venv-") as tmp:
            root = Path(tmp).resolve()
            prefix = root / "venv"
            site_packages = prefix / "lib" / "python3.9" / "site-packages"
            w_pkg = site_packages / "workro"
            w_pkg.mkdir(parents=True)
            (prefix / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            (site_packages / "workro-1.0.0.dist-info").mkdir()
            w_policy = w_pkg / "policy.py"
            w_split = w_pkg / "intake_split.py"
            w_policy.write_text("# stub\n", encoding="utf-8")
            w_split.write_text("# stub\n", encoding="utf-8")

            share_cat = prefix / "share" / "workro" / "catalog" / "model-info.json"
            share_cat.parent.mkdir(parents=True)
            share_cat.write_text('[{"model":"venv-model"}]\n', encoding="utf-8")

            share_skill = prefix / "share" / "workro" / "skills" / "workro-decompose" / "SKILL.md"
            share_skill.parent.mkdir(parents=True)
            share_skill.write_text("venv skill\n", encoding="utf-8")

            with patch.object(policy, "__file__", str(w_policy)), patch.object(
                intake_split, "__file__", str(w_split)
            ):
                self.assertEqual(policy.default_catalog_path(), share_cat)
                self.assertEqual(policy.load_catalog_models(), frozenset({"venv-model"}))
                self.assertEqual(intake_split.default_skill_path(), share_skill)
                self.assertEqual(intake_split.load_skill_text(), "venv skill\n")

                # A symlinked higher-priority share dir fails closed instead of falling through to <venv>/share.
                decoy_share = root / "decoy-share"
                decoy_share.mkdir()
                (site_packages / "share").symlink_to(decoy_share, target_is_directory=True)
                self.assertEqual(policy.default_catalog_path(), site_packages / "share")
                self.assertIsNone(policy.load_catalog_models())
                self.assertEqual(intake_split.default_skill_path(), site_packages / "share")
                with self.assertRaises(intake_split.SplitRefused) as raised:
                    intake_split.load_skill_text()
                self.assertEqual(raised.exception.kind, "skill_unreadable")

    def test_site_packages_never_blindly_climbs_parents4_to_decoy(self) -> None:
        data = _read_pyproject()
        with tempfile.TemporaryDirectory(prefix="workro-w4-site-decoy-") as tmp:
            root = Path(tmp).resolve()

            # (a) Arbitrary .../a/b/c/site-packages/workro/{policy,intake_split}.py (no dist-info, no pyvenv.cfg)
            #     with decoy .../a/share/workro/... must fail closed.
            decoy_a = root / "a"
            decoy_a_cat = decoy_a / "share" / "workro" / "catalog" / "model-info.json"
            decoy_a_cat.parent.mkdir(parents=True)
            decoy_a_cat.write_text('[{"model":"decoy-a"}]\n', encoding="utf-8")
            decoy_a_skill = decoy_a / "share" / "workro" / "skills" / "workro-decompose" / "SKILL.md"
            decoy_a_skill.parent.mkdir(parents=True)
            decoy_a_skill.write_text("decoy a skill\n", encoding="utf-8")

            arb_pkg = decoy_a / "b" / "c" / "site-packages" / "workro"
            arb_pkg.mkdir(parents=True)
            arb_policy = arb_pkg / "policy.py"
            arb_split = arb_pkg / "intake_split.py"
            arb_policy.write_text("# stub\n", encoding="utf-8")
            arb_split.write_text("# stub\n", encoding="utf-8")

            with patch.object(policy, "__file__", str(arb_policy)), patch.object(
                intake_split, "__file__", str(arb_split)
            ):
                self.assertNotEqual(policy.default_catalog_path(), decoy_a_cat)
                self.assertIsNone(policy.load_catalog_models())
                self.assertNotEqual(intake_split.default_skill_path(), decoy_a_skill)
                with self.assertRaises(intake_split.SplitRefused) as raised:
                    intake_split.load_skill_text()
                self.assertEqual(raised.exception.kind, "skill_unreadable")

            # Also verify lib/python3.x/site-packages requires BOTH workro-*.dist-info AND regular pyvenv.cfg.
            fake_venv = root / "fake-venv"
            fv_site = fake_venv / "lib" / "python3.12" / "site-packages"
            fv_pkg = fv_site / "workro"
            fv_pkg.mkdir(parents=True)
            fv_policy = fv_pkg / "policy.py"
            fv_split = fv_pkg / "intake_split.py"
            fv_policy.write_text("# stub\n", encoding="utf-8")
            fv_split.write_text("# stub\n", encoding="utf-8")
            fv_cat = fake_venv / "share" / "workro" / "catalog" / "model-info.json"
            fv_cat.parent.mkdir(parents=True)
            fv_cat.write_text('[{"model":"decoy-fake-venv"}]\n', encoding="utf-8")
            fv_skill = fake_venv / "share" / "workro" / "skills" / "workro-decompose" / "SKILL.md"
            fv_skill.parent.mkdir(parents=True)
            fv_skill.write_text("decoy fake venv skill\n", encoding="utf-8")

            with patch.object(policy, "__file__", str(fv_policy)), patch.object(
                intake_split, "__file__", str(fv_split)
            ):
                # pyvenv.cfg without dist-info -> fails closed.
                pyvenv_cfg = fake_venv / "pyvenv.cfg"
                pyvenv_cfg.write_text("home = /usr/bin\n", encoding="utf-8")
                self.assertIsNone(policy.load_catalog_models())
                with self.assertRaises(intake_split.SplitRefused) as raised:
                    intake_split.load_skill_text()
                self.assertEqual(raised.exception.kind, "skill_unreadable")

                # dist-info without pyvenv.cfg -> fails closed.
                pyvenv_cfg.unlink()
                (fv_site / "workro-1.0.0.dist-info").mkdir()
                self.assertIsNone(policy.load_catalog_models())
                with self.assertRaises(intake_split.SplitRefused) as raised:
                    intake_split.load_skill_text()
                self.assertEqual(raised.exception.kind, "skill_unreadable")

            # (b) --target <root>/t/a/b/site-packages WITH workro-*.dist-info present and <target>/share deleted,
            #     with decoy <root>/t/share/workro/... -> fails closed.
            t_root = root / "t"
            outside = t_root / "outside"
            outside.mkdir(parents=True)
            target = t_root / "a" / "b" / "site-packages"

            decoy_t_cat = t_root / "share" / "workro" / "catalog" / "model-info.json"
            decoy_t_cat.parent.mkdir(parents=True)
            decoy_t_cat.write_text('[{"model":"decoy-target-root"}]\n', encoding="utf-8")
            decoy_t_skill = t_root / "share" / "workro" / "skills" / "workro-decompose" / "SKILL.md"
            decoy_t_skill.parent.mkdir(parents=True)
            decoy_t_skill.write_text("decoy target root skill\n", encoding="utf-8")

            self._install_wheel_to_target(target, data, cwd=outside)
            self.assertTrue(list(target.glob("workro-*.dist-info")), f"missing dist-info in {target}")
            shutil.rmtree(target / "share")

            base_env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "WORKRO_CONFIG_DIR")}
            env = dict(base_env, PYTHONPATH=str(target))
            fail_closed_probe = (
                "import json\n"
                "from workro import intake_split, policy\n"
                "cat_path = str(policy.default_catalog_path())\n"
                "skill_path = str(intake_split.default_skill_path())\n"
                "models = policy.load_catalog_models()\n"
                "skill_err = None\n"
                "skill_text = None\n"
                "try:\n"
                "    skill_text = intake_split.load_skill_text()\n"
                "except intake_split.SplitRefused as exc:\n"
                "    skill_err = exc.kind\n"
                "print(json.dumps({\n"
                "    'catalog_path': cat_path,\n"
                "    'skill_path': skill_path,\n"
                "    'models': sorted(models) if models is not None else None,\n"
                "    'skill_err': skill_err,\n"
                "    'skill_text': skill_text,\n"
                "}))\n"
            )
            proc = subprocess.run(
                [sys.executable, "-B", "-c", fail_closed_probe],
                capture_output=True,
                text=True,
                cwd=str(outside),
                env=env,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            info = json.loads(proc.stdout)
            self.assertNotEqual(Path(info["catalog_path"]), decoy_t_cat)
            self.assertNotEqual(Path(info["skill_path"]), decoy_t_skill)
            self.assertIsNone(info["models"])
            self.assertEqual(info["skill_err"], "skill_unreadable")
            self.assertIsNone(info["skill_text"])


class ReleaseReadinessAndLeaseSyntaxTests(unittest.TestCase):
    def test_changelog_exists_and_matches_package_and_pyproject_version(self) -> None:
        self.assertTrue(CHANGELOG_PATH.is_file(), "CHANGELOG.md must exist")
        data = _read_pyproject()
        pyproject_version = data["project"]["version"]
        self.assertEqual(workro.__version__, pyproject_version)
        self.assertEqual(pyproject_version, "1.0.0")

        changelog_text = CHANGELOG_PATH.read_text(encoding="utf-8")
        self.assertIn(f"## [{pyproject_version}]", changelog_text)
        self.assertIn("Keep a Changelog", changelog_text)

    def test_release_checklist_covers_core_v1_gates(self) -> None:
        self.assertTrue(RELEASE_CHECKLIST_PATH.is_file())
        text = RELEASE_CHECKLIST_PATH.read_text(encoding="utf-8")
        for needle in (
            "pyproject.toml",
            "__version__",
            "CHANGELOG.md",
            "--target",
            "model-info.json",
            "SKILL.md",
            "merge-gate",
            "deploy-main.sh",
            "drift-check",
            "leak_scan.py",
        ):
            self.assertIn(needle, text, f"docs/release-checklist.md missing gate item: {needle}")

    def test_vendor_lease_sh_bash_syntax_ok(self) -> None:
        self.assertTrue(LEASE_SH_PATH.is_file())
        proc = subprocess.run(
            ["bash", "-n", str(LEASE_SH_PATH)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")


if __name__ == "__main__":
    unittest.main()
