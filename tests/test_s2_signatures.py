"""Acceptance tests for the shared commit signature verifier (item 358 step C1a)."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from workro import engine_pin
from tests import _helpers_ship as test_ship
from tests import test_deploy_gate, test_ops_scripts

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_GATE_PY = ROOT / "scripts/lib/deploy_gate.py"
DEPLOY_GATE_SH = ROOT / "scripts/lib/deploy-gate.sh"
MERGE_PR_SH = ROOT / "scripts/ops/merge-pr.sh"
REPO = "example-org/demo"
HEAD_A = "a" * 40
OLD_HEAD = "9" * 40


def _load_gate():
    spec = importlib.util.spec_from_file_location("deploy_gate_s2", DEPLOY_GATE_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GATE = _load_gate()


def _write_600(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)


def _st(context: str, state: str, login: str, actor_type: str = "User", **extra) -> dict:
    return {"context": context, "state": state, "creator": {"login": login, "type": actor_type}, **extra}


def _run_git(cwd: Path, home: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture.invalid",
        "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture.invalid",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    }
    return subprocess.run([test_ops_scripts.REAL_GIT, "-C", str(cwd), *args],
                          env=env, capture_output=True, text=True, check=True).stdout.strip()


def _install_fake_gh(path: Path, pr_num: int) -> None:
    path.write_text(
        f"""#!{sys.executable}
import json, os, sys
args = sys.argv[1:]
open(os.environ["FAKE_GH_CALLS"], "a", encoding="utf-8").write(json.dumps(args) + "\\n")
state = json.loads(open(os.environ["FAKE_GH_STATE"], encoding="utf-8").read())
repo = os.environ["FAKE_REPO"]
if args[:2] == ["pr", "merge"]: sys.exit(0)
if args[:2] == ["api", "graphql"]:
    print(json.dumps({{"data": {{"repository": {{"pullRequest": {{"reviewThreads": {{"totalCount": 1, "nodes": [{{"isResolved": True}}]}}}}}}}}}}))
    sys.exit(0)
assert args[0] == "api" and len(args) == 4 and args[2] == "--hostname" and bool(args[3]), args
ep = args[1]
overrides = state.get("responses", {{}})
if ep in overrides:
    print(json.dumps(overrides[ep])); sys.exit(0)
if ep == "user":
    if state.get("user_rc", 0) != 0: sys.stderr.write("user err\\n"); sys.exit(state["user_rc"])
    print(json.dumps(state["user"])); sys.exit(0)
merged = bool(state.get("pr_merged", False))
pr = {{"number": {pr_num}, "state": "closed" if merged else "open", "merged": merged, "title": "s", "body": "s",
      "base": {{"ref": "main", "repo": {{"full_name": repo}}}}, "head": {{"sha": state["head"]}},
      "merged_at": "2026-01-01T00:00:00Z" if merged else None,
      "merge_commit_sha": state.get("target") if merged else None, "merged_by": state.get("merged_by")}}
pr["changed_files"] = state.get("changed_files", len(state.get("files", [])))
if ep.startswith(f"repos/{{repo}}/pulls/{pr_num}/files?per_page=100&page="):
    page = int(ep.split("page=")[-1])
    if page == state.get("failed_files_page"): sys.exit(1)
    print(json.dumps(state["files"][(page-1)*100:page*100])); sys.exit(0)
if ep == f"repos/{{repo}}/pulls/{pr_num}": print(json.dumps(pr)); sys.exit(0)
if ep == f"repos/{{repo}}/commits/{{state.get('target')}}/pulls": print(json.dumps([pr])); sys.exit(0)
if ep.startswith(f"repos/{{repo}}/commits/") and "/statuses?" in ep:
    sha = ep.split("/commits/", 1)[1].split("/statuses?", 1)[0]
    page = next((int(p.split("=", 1)[1]) for p in ep.split("?", 1)[1].split("&") if p.startswith("page=")), 1)
    pages = state.get("statuses_pages_by_head", {{}}).get(sha)
    out = (pages[page - 1] if 1 <= page <= len(pages) else []) if pages is not None else state.get("statuses_by_head", {{}}).get(sha, [])
    print(json.dumps(out)); sys.exit(0)
sys.stderr.write("unexpected gh call: " + repr(args) + "\\n"); sys.exit(1)
""",
        encoding="utf-8",
    )
    path.chmod(0o700)


class _MergePrHarness:
    def __init__(self, tc: unittest.TestCase):
        td = tempfile.TemporaryDirectory(prefix="workro-s2-merge-")
        tc.addCleanup(td.cleanup)
        self.root = Path(os.path.realpath(td.name))
        self.home, self.cfg, self.fake_bin = self.root / "home", self.root / "config", self.root / "bin"
        for d in (self.home, self.cfg, self.fake_bin):
            d.mkdir()
        (self.cfg / "denylist.txt").write_text("# empty\n", encoding="utf-8")
        self.deploy_root = self.root / "deploy-root"
        self.gate_state = self.deploy_root / "state" / "deploy-main"
        _write_600(self.gate_state / "trusted-actors", "operator\nreviewer\n")

        origin, seed = self.root / "origin.git", self.root / "seed"
        origin.mkdir(); seed.mkdir()
        _run_git(origin, self.home, "init", "-q", "--bare", "-b", "main")
        _run_git(origin, self.home, "config", "uploadpack.allowAnySHA1InWant", "true")
        _run_git(seed, self.home, "init", "-q", "-b", "main")
        (seed / "README.md").write_text("base\n", encoding="utf-8")
        _run_git(seed, self.home, "add", "-A"); _run_git(seed, self.home, "commit", "-q", "-m", "base")
        _run_git(seed, self.home, "remote", "add", "origin", str(origin)); _run_git(seed, self.home, "push", "-q", "origin", "main")
        _run_git(seed, self.home, "checkout", "-q", "-b", "feature")
        (seed / "feature.txt").write_text("change\n", encoding="utf-8")
        _run_git(seed, self.home, "add", "-A"); _run_git(seed, self.home, "commit", "-q", "-m", "feature")
        self.head = _run_git(seed, self.home, "rev-parse", "HEAD")
        _run_git(seed, self.home, "push", "-q", "origin", "feature")

        self.engine = self.root / "engine"
        _run_git(self.root, self.home, "clone", "-q", str(origin), str(self.engine))
        _run_git(self.engine, self.home, "fetch", "-q", "origin", "main", self.head)
        tree = _run_git(self.engine, self.home, "merge-tree", "--write-tree", "origin/main", self.head).splitlines()[0]
        self.gate_file = self.root / "gate.txt"
        self.gate_file.write_text(f"{tree}\n10 passed in 1.00s\n2 passed in 0.20s\nleak=0\nsuite_seconds=2\n", encoding="utf-8")
        self.calls_log, self.state_json = self.root / "gh-calls.jsonl", self.root / "gh-state.json"
        self.state = {"user": {"login": "operator", "type": "User"}, "user_rc": 0,
                      "statuses_by_head": {self.head: [_st("88/review", "success", "operator")]}, "head": self.head}
        _install_fake_gh(self.fake_bin / "gh", 42)

    def run(self, *extra_leading, env_overrides=None, cwd=None, batch=()):
        self.state_json.write_text(json.dumps(self.state), encoding="utf-8")
        self.calls_log.write_text("", encoding="utf-8")
        env = {"PATH": str(self.fake_bin) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
               "HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1",
               "WORKRO_OPS_REPO": REPO, "WORKRO_OPS_ENGINE": str(self.engine),
               "WORKRO_CONFIG_DIR": str(self.cfg), "WORKRO_DEPLOY_ROOT": str(self.deploy_root),
               "FAKE_GH_CALLS": str(self.calls_log), "FAKE_GH_STATE": str(self.state_json), "FAKE_REPO": REPO}
        for k, v in (env_overrides or {}).items():
            env.pop(k, None) if v is None else env.__setitem__(k, v)
        cp = subprocess.run(["bash", str(MERGE_PR_SH), *extra_leading, "42", self.head, str(self.gate_file), *batch],
                            env=env, cwd=cwd, capture_output=True, text=True, timeout=60)
        return cp, [json.loads(ln) for ln in self.calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]


class _DeployGateHarness:
    def __init__(self, tc: unittest.TestCase):
        td = tempfile.TemporaryDirectory(prefix="workro-s2-gate-")
        tc.addCleanup(td.cleanup)
        self.root = Path(os.path.realpath(td.name))
        self.home, self.src, self.dest = self.root / "home", self.root / "src", self.root / "dest"
        self.home.mkdir(); self.src.mkdir(); self.dest.mkdir(mode=0o700)
        self.gate_state = self.dest / "state" / "deploy-main"
        _write_600(self.gate_state / "trusted-actors", "operator\nreviewer\n")
        self.calls_log, self.state_json, self.fake_gh = self.root / "gh-calls.jsonl", self.root / "gh-state.json", self.root / "gh"
        _install_fake_gh(self.fake_gh, 7)

        lib = self.dest / "scripts" / "lib"
        lib.mkdir(parents=True, mode=0o700)
        shutil.copy(DEPLOY_GATE_SH, lib / "deploy-gate.sh"); (lib / "deploy-gate.sh").chmod(0o700)
        text = DEPLOY_GATE_PY.read_text(encoding="utf-8")
        s, e = text.index("PRODUCTION_GH_PATHS ="), text.index("SHA_RE =")
        (lib / "deploy_gate.py").write_text(text[:s] + f"PRODUCTION_GH_PATHS = ({str(self.fake_gh)!r},)\n" + text[e:], encoding="utf-8")
        (lib / "deploy_gate.py").chmod(0o700)
        _write_600(self.dest / "scripts" / "repository", REPO + "\n")

        _run_git(self.src, self.home, "init", "-q", "-b", "main")
        (self.src / "README.md").write_text("base\n", encoding="utf-8")
        _run_git(self.src, self.home, "add", "-A"); _run_git(self.src, self.home, "commit", "-q", "-m", "base")
        self.base_commit = _run_git(self.src, self.home, "rev-parse", "HEAD")
        _write_600(self.gate_state / "last-deployed", self.base_commit + "\n")
        (self.src / "normal.txt").write_text("v1\n", encoding="utf-8")
        _run_git(self.src, self.home, "add", "-A"); _run_git(self.src, self.home, "commit", "-q", "-m", "change")
        self.target_commit = _run_git(self.src, self.home, "rev-parse", "HEAD")
        self.state = {"user": {"login": "operator", "type": "User"}, "user_rc": 0,
                      "merged_by": {"login": "operator", "type": "User"},
                      "head": HEAD_A, "pr_merged": True, "target": self.target_commit,
                      "statuses_by_head": {HEAD_A: [_st("88/review", "success", "operator")]}}

    def _exec(self, subcmd: list):
        self.state_json.write_text(json.dumps(self.state), encoding="utf-8")
        self.calls_log.write_text("", encoding="utf-8")
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1",
               "FAKE_GH_CALLS": str(self.calls_log), "FAKE_GH_STATE": str(self.state_json), "FAKE_REPO": REPO}
        cp = subprocess.run(["python3", "-I", "-B", str(self.dest / "scripts/lib/deploy_gate.py"), *subcmd],
                            env=env, capture_output=True, text=True, timeout=60)
        return cp, [json.loads(ln) for ln in self.calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def verify(self, *extra_args, target=None):
        self.state["pr_merged"], self.state["target"] = True, target or self.target_commit
        return self._exec(["verify", "--repo", REPO, "--repo-dir", str(self.src),
                           "--target", self.state["target"], "--dest-root", str(self.dest), *extra_args])[0]

    def merge(self, *extra_args):
        self.state["pr_merged"] = False
        return self._exec(["merge", "--repo", REPO, "--dest-root", str(self.dest),
                           "--pr", "7", "--match-head-commit", self.state["head"], *extra_args])


_UNSET = object()


class SharedSignatureVerifierTests(unittest.TestCase):
    def _ship(self) -> test_ship.ShipTestBase:
        cli = test_ship.ShipTestBase()
        self.addCleanup(cli.doCleanups)
        cli.setUp()
        return cli

    def _verify(self, policy, statuses=None, **kw):
        return GATE.verify_head_signatures(repo=REPO, pr_num=7, head_sha=HEAD_A, policy=policy, statuses=statuses, **kw)

    def _check_all_four_refuse(self, statuses_fn, *, signers=None, ship_risk="normal",
                               merger_user=_UNSET, merged_by=_UNSET, tier_args=(), extra_heads=None):
        def _status_map(head):
            return {**(extra_heads or {}), **({head: statuses_fn(head)} if statuses_fn is not None else {})}

        cli = self._ship()
        cli.task = cli.evidence(7, test_ship.HEAD, ship_risk)
        if signers is not None: _write_600(cli.deploy_root / "state/deploy-main/trusted-signers", signers)
        if merger_user is not _UNSET: cli.gh_user = merger_user
        cli.head_statuses = _status_map(test_ship.HEAD)
        self.assertNotEqual(cli.invoke().returncode, 0)
        self.assertEqual((cli.dispatches, cli.merges), ([], []))

        mh = _MergePrHarness(self)
        if signers is not None: _write_600(mh.gate_state / "trusted-signers", signers)
        if merger_user is not _UNSET: mh.state["user"] = merger_user
        mh.state["statuses_by_head"] = _status_map(mh.head)
        cp_m, calls_m = mh.run(*tier_args)
        self.assertEqual(cp_m.returncode, 9, cp_m.stdout + cp_m.stderr)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_m))

        dg = _DeployGateHarness(self)
        if signers is not None: _write_600(dg.gate_state / "trusted-signers", signers)
        if merged_by is not _UNSET: dg.state["merged_by"] = merged_by
        if merger_user is not _UNSET: dg.state["user"] = merger_user
        dg.state["statuses_by_head"] = _status_map(HEAD_A)
        self.assertEqual(dg.verify().returncode, 3)
        cp_dm, calls_dm = dg.merge()
        self.assertEqual(cp_dm.returncode, 3)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_dm))

    def test_d1_login_no_trimming_exact_regex_and_case_insensitive_compare(self):
        """D1: login names are never trimmed and must match LOGIN_RE to end of string (trailing newline fails)."""
        # Carry-over negative case: newest 88/review has trailing tab, older valid -> all four refuse.
        self._check_all_four_refuse(lambda _h: [_st("88/review", "success", "reviewer\t"), _st("88/review", "success", "reviewer")])
        pol = GATE.SignaturePolicy(frozenset({"operator", "reviewer"}), frozenset({"signer"}))
        for bad in ("signer\n", " signer", "signer ", "-signer", "signer-", "bad name"):
            with self.subTest(bad=bad):
                with self.assertRaises(GATE.SignatureCheckError):
                    self._verify(pol, [_st("88/review", "success", bad), _st("88/review", "success", "signer")], merger_login="operator")
                with self.assertRaises(GATE.SignatureCheckError):
                    self._verify(pol, [_st("88/review", "success", "signer")], merger_login=bad)
                self.assertFalse(GATE.validate_actor({"login": bad, "type": "User"}, frozenset({"signer"}), "merged_by", HEAD_A)[0])
        with tempfile.TemporaryDirectory() as td:
            droot = Path(os.path.realpath(td))
            _write_600(droot / "state/deploy-main/trusted-actors", "operator\t\n")
            with self.assertRaises(GATE.SignatureCheckError):
                GATE.load_signature_policy(str(droot))
        self.assertEqual(self._verify(pol, [_st("88/review", "success", "SiGnEr")], merger_login="OpErAtOr").checked_contexts, ("88/review",))

    def test_d2_status_page_limit_refuses_over_2000_with_named_reason(self):
        """D2: 20 status pages (2000 statuses) is the limit; a full page 20 followed by more entries refuses."""
        def page_of(ep: str) -> int:
            return int(ep.split("&page=")[1]) if "&page=" in ep else 1

        def make_page(p: int) -> list:
            return [_st("ci/fill", "success", "operator", id=(25 - p) * 100 + (100 - i)) for i in range(100)]

        with self.assertRaises(GATE.SignatureCheckError) as ctx:
            GATE.fetch_head_statuses(
                None, REPO, HEAD_A, 7,
                api_json=lambda ep, _s, _l: make_page(page_of(ep)) if page_of(ep) <= 20 else [_st("88/review", "success", "reviewer", id=1)],
            )
        self.assertEqual(ctx.exception.code, "statuses_page_limit_exceeded")
        items = GATE.fetch_head_statuses(
            None, REPO, HEAD_A, 7,
            api_json=lambda ep, _s, _l: make_page(page_of(ep)) if page_of(ep) <= 20 else [],
        )
        self.assertEqual(len(items), 2000)

    def test_d3_deploy_root_sources_no_tilde_strict_home_and_engine_pin_parity(self):
        """D3: 3 sources in order, tilde refused, missing/relative HOME refused when needed, abs matches engine_pin."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(os.path.realpath(td))
            r_env, r_cfg, r_mark, home, cfg = [base / n for n in ("r-env", "r-cfg", "r-mark", "home", "cfg")]
            for d in (r_env, r_cfg, r_mark, home, cfg):
                d.mkdir()
            (cfg / "deploy.json").write_text(json.dumps({"deploy_root": str(r_cfg)}), encoding="utf-8")
            _write_600(r_mark / "state/deploy-main/last-deployed", HEAD_A + "\n")
            _write_600(home / ".local/state/workro/deploy-root", str(r_mark) + "\n")

            self.assertEqual(GATE.resolve_deploy_root({"WORKRO_DEPLOY_ROOT": str(r_env), "WORKRO_CONFIG_DIR": str(cfg), "HOME": str(home)}), str(r_env))
            self.assertEqual(GATE.resolve_deploy_root({"WORKRO_CONFIG_DIR": str(cfg), "HOME": str(home)}), str(r_cfg))
            self.assertEqual(GATE.resolve_deploy_root({"WORKRO_CONFIG_DIR": str(base / "empty"), "HOME": str(home)}), str(r_mark))
            # H1: absolute marker path with '~' resolves like engine_pin at ship & merge-pr.sh; relative '~' refuses.
            r_tilde, home_t = base / "release~blue", base / "home-tilde"
            _write_600(r_tilde / "state/deploy-main/last-deployed", HEAD_A + "\n")
            _write_600(r_tilde / "state/deploy-main/trusted-actors", "operator\nreviewer\n")
            _write_600(home_t / ".local/state/workro/deploy-root", str(r_tilde) + "\n")
            self.assertEqual(GATE.resolve_deploy_root({"WORKRO_CONFIG_DIR": str(base / "empty"), "HOME": str(home_t)}), str(engine_pin.deploy_root(None, {"HOME": str(home_t)})))
            cli_mk = self._ship(); cli_mk.deploy_root, cli_mk.home_dir = None, home_t
            self.assertEqual((cli_mk.invoke().returncode, _MergePrHarness(self).run(env_overrides={"WORKRO_DEPLOY_ROOT": None, "HOME": str(home_t)})[0].returncode), (0, 0))
            _write_600(home_t / ".local/state/workro/deploy-root", "~/release\n")
            for bad_home in (base / "no-home", home_t):
                with self.assertRaises(GATE.SignatureCheckError) as unset:
                    GATE.resolve_deploy_root({"WORKRO_CONFIG_DIR": str(base / "empty"), "HOME": str(bad_home)})
                self.assertEqual(unset.exception.code, "deploy_root_unset")

            tilde_cfg, mid_tilde_cfg = base / "tilde-cfg", base / "mid-tilde-cfg"
            for d, val in ((tilde_cfg, "~/root"), (mid_tilde_cfg, "/tmp/mid~root")):
                d.mkdir()
                (d / "deploy.json").write_text(json.dumps({"deploy_root": val}), encoding="utf-8")
            for env_case in (
                {"WORKRO_DEPLOY_ROOT": "~/root", "HOME": str(home)}, {"WORKRO_DEPLOY_ROOT": "/tmp/mid~root", "HOME": str(home)},
                {"WORKRO_CONFIG_DIR": "~/cfg", "HOME": str(home)}, {"WORKRO_CONFIG_DIR": "/tmp/mid~cfg", "HOME": str(home)},
                {"WORKRO_CONFIG_DIR": "~user/cfg", "HOME": str(home)}, {"WORKRO_CONFIG_DIR": str(tilde_cfg), "HOME": str(home)},
                {"WORKRO_CONFIG_DIR": str(mid_tilde_cfg), "HOME": str(home)},
                {"WORKRO_DEPLOY_ROOT": str(r_env), "WORKRO_CONFIG_DIR": "~/cfg", "HOME": str(home)},
                {"WORKRO_DEPLOY_ROOT": str(r_env), "WORKRO_CONFIG_DIR": "/tmp/mid~cfg", "HOME": str(home)},
            ):
                with self.subTest(tilde=env_case), self.assertRaises(GATE.SignatureCheckError) as exc:
                    GATE.resolve_deploy_root(env_case)
                self.assertEqual(exc.exception.code, "deploy_tilde_unsupported")

            # G2: tilde anywhere in WORKRO_CONFIG_DIR (even when WORKRO_DEPLOY_ROOT is set) or WORKRO_DEPLOY_ROOT refuses at ship & merge-pr.sh.
            mid_cfg_real = base / "cfg~mid"; mid_cfg_real.mkdir()
            (mid_cfg_real / "denylist.txt").write_text("# empty\n", encoding="utf-8")
            for overrides in ({"WORKRO_CONFIG_DIR": str(mid_cfg_real)}, {"WORKRO_CONFIG_DIR": "~/cfg"}, {"WORKRO_DEPLOY_ROOT": "/tmp/mid~root"}):
                with self.subTest(g2_cli=overrides):
                    cli_t = self._ship(); cli_t.env_overrides = overrides
                    res_t = cli_t.invoke()
                    self.assertNotEqual(res_t.returncode, 0); self.assertIn("deploy_tilde_unsupported", res_t.stderr)
                    cp_t, calls_t = _MergePrHarness(self).run(env_overrides=overrides)
                    self.assertEqual(cp_t.returncode, 9); self.assertIn("deploy_tilde_unsupported", cp_t.stdout)
                    self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_t))

            # Carry-over negative case: relative HOME with valid deploy.json below it refuses at unit, ship & merge-pr.sh.
            rel_parent = base / "rel-parent"
            rel_cfg = rel_parent / "rel-home" / ".config" / "workro"
            rel_cfg.mkdir(parents=True)
            (rel_cfg / "deploy.json").write_text(json.dumps({"deploy_root": str(r_cfg)}), encoding="utf-8")
            (rel_cfg / "denylist.txt").write_text("# empty\n", encoding="utf-8")
            old_cwd = os.getcwd()
            try:
                os.chdir(rel_parent)
                for env_case in ({"HOME": "rel-home"}, {}, {"WORKRO_CONFIG_DIR": str(base / "empty")},
                                 {"WORKRO_CONFIG_DIR": str(base / "empty"), "HOME": "rel-home"}):
                    with self.subTest(strict_home=env_case), self.assertRaises(GATE.SignatureCheckError) as exc:
                        GATE.resolve_deploy_root(env_case)
                    self.assertEqual(exc.exception.code, "deploy_home_invalid")
                cli = self._ship()
                cli.deploy_root, cli.env_overrides = None, {"WORKRO_CONFIG_DIR": None, "HOME": "rel-home"}
                res_s = cli.invoke()
                self.assertNotEqual(res_s.returncode, 0)
                self.assertIn("deploy_home_invalid", res_s.stderr)
            finally:
                os.chdir(old_cwd)
            self.assertEqual(GATE.resolve_deploy_root({"WORKRO_DEPLOY_ROOT": str(r_env), "HOME": "rel"}), str(r_env))
            self.assertEqual(GATE.resolve_deploy_root({"WORKRO_CONFIG_DIR": str(cfg)}), str(r_cfg))

            # Absolute symlink + '..' matches engine_pin.
            (base / "sub" / "dir").mkdir(parents=True)
            root_b = base / "sub" / "root_b"; root_b.mkdir()
            link = base / "link"; os.symlink(base / "sub" / "dir", link)
            sp = f"{link}/../root_b"
            self.assertEqual(GATE.resolve_deploy_root({"WORKRO_DEPLOY_ROOT": sp}), str(engine_pin.deploy_root(None, {"WORKRO_DEPLOY_ROOT": sp})))

            mh = _MergePrHarness(self)
            cp_m, _ = mh.run(env_overrides={"WORKRO_DEPLOY_ROOT": None, "WORKRO_CONFIG_DIR": None, "HOME": "rel-home"}, cwd=str(rel_parent))
            self.assertEqual(cp_m.returncode, 9)
            self.assertIn("deploy_home_invalid", cp_m.stdout)

    def test_d4_which_status_counts_with_and_without_trusted_signers(self):
        """D4(a-e): newest entry only, API order not created_at, case-folding, non-object/malformed creator rules."""
        pol_on = GATE.SignaturePolicy(frozenset({"operator", "reviewer"}), frozenset({"signer"}))
        pol_off = GATE.SignaturePolicy(frozenset({"operator", "reviewer"}), None)

        # (b) newest failure/pending/error refuses whoever posted it; same signer withdrawal refuses.
        for bad_state in ("failure", "pending", "error"):
            with self.subTest(bad_state=bad_state), self.assertRaises(GATE.SignatureCheckError):
                self._verify(pol_on, [_st("88/review", bad_state, "signer"), _st("88/review", "success", "signer")], merger_login="operator")

        # (c) missing/malformed creator or non-object list element refuses with signers; skipped without signers.
        for bad_sts in ([{"context": "88/review", "state": "success"}, _st("88/review", "success", "signer")],
                        [{"context": "88/review", "state": "success", "creator": "bad"}, _st("88/review", "success", "signer")],
                        ["not-an-object", _st("88/review", "success", "signer")],
                        [None, _st("88/review", "success", "signer")]):
            with self.subTest(bad_sts=bad_sts), self.assertRaises(GATE.SignatureCheckError):
                self._verify(pol_on, bad_sts, merger_login="operator")
        self._verify(pol_off, ["not-an-object", _st("88/review", "success", "operator")])

        # (d) API order, NOT created_at.
        with self.assertRaises(GATE.SignatureCheckError):
            self._verify(pol_on, [_st("88/review", "failure", "signer", created_at="2020-01-01T00:00:00Z"),
                                  _st("88/review", "success", "signer", created_at="2026-01-01T00:00:00Z")], merger_login="operator")
        self._verify(pol_on, [_st("88/review", "success", "signer", created_at="2020-01-01T00:00:00Z"),
                              _st("88/review", "failure", "operator", created_at="2026-01-01T00:00:00Z")], merger_login="operator")

        # (e) Casefold (not lower) with signers vs case-sensitive base behavior without signers.
        with self.assertRaises(GATE.SignatureCheckError):
            self._verify(pol_on, [_st("88/Review", "failure", "signer"), _st("88/review", "success", "signer")], merger_login="operator")
        self._verify(pol_off, [_st("88/Review", "failure", "operator"), _st("88/review", "success", "operator")])
        with self.assertRaises(GATE.SignatureCheckError):
            self._verify(pol_on, [_st("88/review", "success", "signer"), _st("88/Blind", "failure", "signer"),
                                  _st("88/blind", "success", "signer")], caller_tier="normal", merger_login="operator")
        # G1/M3: U+017F (long s) folds to 's' under casefold (not lower); unconfigured 88/* also uses casefold.
        with self.assertRaises(GATE.SignatureCheckError):
            self._verify(pol_on, [_st("88/review", "success", "signer"), _st("88/\u017f", "success", "operator"),
                                  _st("88/S", "success", "signer")], merger_login="operator")
        self._verify(pol_on, [_st("88/review", "success", "signer"), _st("88/\u017f", "success", "signer"),
                              _st("88/S", "success", "operator")], merger_login="operator")

        # (a) Unconfigured 88/x across two pages: older merger + newer signer passes; reverse refuses.
        fillers = [_st("ci/f", "success", "operator", id=500 - i) for i in range(98)]
        dg = _DeployGateHarness(self)
        _write_600(dg.gate_state / "trusted-signers", "signer\noperator\n")
        dg.state["statuses_pages_by_head"] = {HEAD_A: [[_st("88/review", "success", "signer", id=600), _st("88/x", "success", "signer", id=599), *fillers],
                                                       [_st("88/X", "success", "operator", id=1)]]}
        self.assertEqual(dg.verify().returncode, 0)
        dg.state["statuses_pages_by_head"] = {HEAD_A: [[_st("88/review", "success", "signer", id=600), _st("88/X", "success", "operator", id=599), *fillers],
                                                       [_st("88/x", "success", "signer", id=1)]]}
        self.assertEqual(dg.verify().returncode, 3)
        # G1 at deploy verify and deploy merge: newer 88/\u017f failure hides older 88/S success.
        dg.state.pop("statuses_pages_by_head", None)
        dg.state["statuses_by_head"] = {HEAD_A: [_st("88/review", "success", "signer"),
                                                _st("88/\u017f", "failure", "signer"), _st("88/S", "success", "signer")]}
        contexts = ("--review-context=88/review", "--review-context=88/S")
        self.assertEqual(dg.verify(*contexts).returncode, 3)
        cp_g1, calls_g1 = dg.merge(*contexts)
        self.assertEqual(cp_g1.returncode, 3)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_g1))

    def test_d5_a3_paginated_statuses_snapshot_consistency(self):
        """D5/A3: multi-page reads re-check page 1 id; retry once on change; refuse twice-unstable or bad id."""
        fill = lambda start, n: [_st("ci/f", "success", "operator", id=start - i) for i in range(n)]
        # 1. Below 100 statuses makes no extra request (1 call).
        for count in (1, 99):
            calls_one = []
            page_under = [_st("88/review", "success", "operator"), *fill(98, count - 1)]
            self._verify(GATE.SignaturePolicy(frozenset({"operator"})), api_json=lambda ep, _s, _l, p=page_under: (calls_one.append(ep), p)[1])
            self.assertEqual(len(calls_one), 1)
        # 1b. G3: exactly 100 statuses (empty page 2) counts as one page: 2 calls, no page-1 re-check, no id needed.
        for label, first_entry in (("int_ids", _st("88/review", "success", "operator", id=100)),
                                   ("missing_first_id", _st("88/review", "success", "operator"))):
            with self.subTest(exact_100=label):
                calls_100 = []
                p100 = [first_entry, *fill(99, 99)]
                self._verify(GATE.SignaturePolicy(frozenset({"operator"})),
                             api_json=lambda ep, _s, _l, p=p100: (calls_100.append(ep), [] if "&page=2" in ep else p)[1])
                self.assertEqual(len(calls_100), 2)
                self.assertTrue(calls_100[1].endswith("&page=2"))
        # 2. Two unchanged pages pass (3 requests).
        calls_two = []
        p1, p2 = [_st("88/review", "success", "signer", id=200), *fill(199, 99)], [_st("ci/t", "success", "operator", id=1)]
        self._verify(GATE.SignaturePolicy(frozenset({"operator"}), frozenset({"signer"})), merger_login="operator",
                     api_json=lambda ep, _s, _l: (calls_two.append(ep), p2 if "&page=2" in ep else p1)[1])
        self.assertEqual(len(calls_two), 3)
        # 3. A3: between reads signer posts failure + 100 fillers -> stable re-read refuses (with & without signers).
        for signers, merger in ((frozenset({"signer"}), "operator"), (None, None)):
            with self.subTest(with_signers=signers is not None):
                step = [0]
                old_all = [_st("88/review", "success", "signer", id=200), *fill(199, 100)]
                new_all = [_st("88/review", "failure", "signer", id=401), *fill(400, 100), *old_all]
                def api_shift(ep, _s, _l):
                    pg = int(ep.split("&page=")[1]) if "&page=" in ep else 1
                    step[0] += 1
                    snap = old_all if step[0] == 1 else new_all
                    return snap[(pg - 1) * 100 : pg * 100]
                with self.assertRaises(GATE.SignatureCheckError) as exc:
                    self._verify(GATE.SignaturePolicy(frozenset({"operator", "signer"}), signers), merger_login=merger, api_json=api_shift)
                self.assertEqual(exc.exception.code, "review_not_success")
        # 4. Unstable twice refuses with named reason saying retry later.
        seq = [0]
        def api_unstable(ep, _s, _l):
            if "&page=2" in ep: return [_st("ci/t", "success", "operator", id=1)]
            seq[0] += 1
            return [_st("88/review", "success", "operator", id=1000 + seq[0]), *fill(900, 99)]
        with self.assertRaises(GATE.SignatureCheckError) as exc:
            GATE.fetch_head_statuses(None, REPO, HEAD_A, 7, api_json=api_unstable)
        self.assertEqual(exc.exception.code, "statuses_snapshot_unstable")
        self.assertIn("retry later", exc.exception.message)
        # 5. Missing/non-int/bool first id or failed re-check refuses.
        for bad_first in ({"context": "88/review", "state": "success"}, _st("88/review", "success", "operator", id="5"),
                          _st("88/review", "success", "operator", id=True), _st("88/review", "success", "operator", id=False)):
            with self.subTest(bad_first=bad_first), self.assertRaises(GATE.SignatureCheckError) as exc:
                GATE.fetch_head_statuses(None, REPO, HEAD_A, 7,
                                         api_json=lambda ep, _s, _l: [_st("ci/t", "success", "operator", id=1)] if "&page=2" in ep else [bad_first, *fill(99, 99)])
            self.assertEqual(exc.exception.code, "statuses_unverified")
        recheck_n = [0]
        def api_recheck_fail(ep, _s, _l):
            if "&page=2" in ep: return [_st("ci/t", "success", "operator", id=1)]
            recheck_n[0] += 1
            if recheck_n[0] == 2: raise GATE.SignatureCheckError("api_failed", "recheck failed")
            return [_st("88/review", "success", "operator", id=500), *fill(499, 99)]
        with self.assertRaises(GATE.SignatureCheckError) as exc:
            GATE.fetch_head_statuses(None, REPO, HEAD_A, 7, api_json=api_recheck_fail)
        self.assertEqual(exc.exception.code, "statuses_unverified")

    def test_a1_core_signature_rules_and_tier_printing(self):
        # 88/blind from untrusted/Bot/[bot]/Org: ship refuses before dispatch.
        for creator in ({"login": "stranger", "type": "User"}, {"login": "reviewer", "type": "Bot"},
                        {"login": "reviewer[bot]", "type": "User"}, {"login": "reviewer", "type": "Organization"}):
            with self.subTest(blind_creator=creator):
                cli = self._ship()
                cli.head_statuses = {test_ship.HEAD: [_st("88/review", "success", "reviewer"), {"context": "88/blind", "state": "success", "creator": creator}]}
                self.assertNotEqual(cli.invoke().returncode, 0)
                self.assertEqual(cli.dispatches, [])
        # Success followed by failure, older head only (M2), normal tier with invalid 88/blind -> all four refuse.
        self._check_all_four_refuse(lambda _h: [_st("88/review", "failure", "reviewer"), _st("88/review", "success", "reviewer")])
        self._check_all_four_refuse(None, extra_heads={OLD_HEAD: [_st("88/review", "success", "reviewer")]})
        self._check_all_four_refuse(lambda _h: [_st("88/review", "success", "reviewer"), _st("88/blind", "failure", "reviewer")],
                                    ship_risk="normal", tier_args=("--tier", "normal"))
        # High tier with only 88/review -> refused before dispatch (ship, no tier line) and at merge-pr.sh --tier high.
        cli = self._ship()
        cli.head_statuses = {test_ship.HEAD: [_st("88/review", "success", "reviewer")]}
        res_ref = cli.invoke()
        self.assertNotEqual(res_ref.returncode, 0); self.assertEqual(cli.dispatches, [])
        self.assertIn("blind_not_success", res_ref.stderr); self.assertNotIn("tier=", res_ref.stderr)
        mh = _MergePrHarness(self)
        cp_m, calls_m = mh.run("--tier", "high")
        self.assertEqual(cp_m.returncode, 9); self.assertIn("merge-pr: PR #42 tier=high reason=merge_pr_tier_option", cp_m.stdout)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_m))
        # Two configured contexts with one missing -> deploy gate exits 3 and prints tier unknown.
        dg = _DeployGateHarness(self)
        self.assertEqual(dg.verify("--review-context=88/review", "--review-context=workro/review").returncode, 3)
        cp_dm, _ = dg.merge("--review-context=88/review", "--review-context=workro/review")
        self.assertEqual(cp_dm.returncode, 3); self.assertIn("deploy-gate: PR #7 tier=unknown reason=tier_not_known", cp_dm.stdout)
        # M1: batch cases (check-only, missing queued review, post-merge recovery, check-only already merged); no tier lines.
        mail_prefix = f"gate_run={test_ship.RUN}\nmerge_commit={test_ship.SQUASH}\ntree={test_ship.TREE}\n"
        for label, chk, want_rc, want_out, mode in (
            ("check_only", True, 0, "would_merge\n", None), ("refuse_queued", False, 1, "", "refuse_queued"),
            ("recover_merge", False, 0, mail_prefix, "after_merge"), ("check_only_merged", True, 0, "already_merged\n", "merged"),
        ):
            with self.subTest(batch=label):
                cli_q = self._ship(); cli_q.gate_tree = test_ship.BATCH
                if mode == "refuse_queued":
                    cli_q.head_statuses = {test_ship.QUEUED: [], test_ship.HEAD: [_st("88/review", "success", "reviewer"), _st("88/blind", "success", "reviewer")]}
                elif mode == "after_merge":
                    cli_q.stop_at = "after_merge"
                    with self.assertRaises(test_ship.Interrupted): cli_q.invoke(queue=True)
                elif mode == "merged":
                    self.assertEqual(cli_q.invoke(queue=True).returncode, 0)
                res_q = cli_q.invoke(check_only=chk, queue=True)
                self.assertEqual(res_q.returncode, want_rc, res_q.stderr)
                if mode == "refuse_queued": self.assertEqual(cli_q.dispatches, [])
                if mode == "after_merge": self.assertTrue(res_q.stdout.startswith(want_out), res_q.stdout)
                else: self.assertEqual(res_q.stdout, want_out)
                self.assertNotIn("tier=", res_q.stdout + res_q.stderr)
        cli_norm = self._ship(); cli_norm.task, cli_norm.blind = cli_norm.evidence(7, test_ship.HEAD, "normal"), None
        res_ok = cli_norm.invoke(); self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        self.assertNotIn("tier=", res_ok.stderr); self.assertEqual(cli_norm.merge_tiers, ["normal"])
        self.assertTrue(cli_norm.statuses and all(not s["context"].startswith("88/") for s in cli_norm.statuses))

    def test_a2_trusted_signers_and_signer_differs(self):
        for cl in ("operator", "OpErAtOr"):
            self._check_all_four_refuse(lambda _h, cl=cl: [_st("88/review", "success", cl)], signers="operator\nsigner\n")
        self._check_all_four_refuse(lambda _h: [_st("88/review", "success", "reviewer")], signers="signer\n")
        self._check_all_four_refuse(lambda _h: [_st("88/review", "success", "signer")], signers="signer\n",
                                    merger_user={"type": "User"}, merged_by=None)
        cli = self._ship()
        _write_600(cli.deploy_root / "state/deploy-main/trusted-signers", "signer\n")
        cli.head_statuses = {test_ship.HEAD: [_st("88/review", "success", "signer"), _st("88/blind", "success", "signer")]}
        self.assertEqual(cli.invoke().returncode, 0)
        mh = _MergePrHarness(self)
        _write_600(mh.gate_state / "trusted-signers", "signer\n")
        mh.state["statuses_by_head"] = {mh.head: [_st("88/review", "success", "signer")]}
        cp_m, calls_m = mh.run("--tier", "normal")
        self.assertEqual(cp_m.returncode, 0, cp_m.stdout + cp_m.stderr); self.assertIn("merge-pr: PR #42 tier=normal reason=merge_pr_tier_option", cp_m.stdout)
        self.assertTrue(any(c[:2] == ["pr", "merge"] for c in calls_m))
        dg = _DeployGateHarness(self)
        _write_600(dg.gate_state / "trusted-signers", "signer\n")
        dg.state["statuses_by_head"] = {HEAD_A: [_st("88/review", "success", "signer")]}
        cp_v = dg.verify()
        self.assertEqual(cp_v.returncode, 0, cp_v.stderr); self.assertIn("tier=unknown reason=tier_not_known", cp_v.stdout)
        cp_dm, calls_dm = dg.merge()
        self.assertEqual(cp_dm.returncode, 0, cp_dm.stderr); self.assertTrue(any(c[:2] == ["pr", "merge"] for c in calls_dm))
        # Non-88/* configured context posted by merger passes under trusted-actors; untrusted still refuses.
        dg.state["statuses_by_head"] = {HEAD_A: [_st("88/review", "success", "signer"), _st("workro/review", "success", "operator")]}
        self.assertEqual(dg.verify("--review-context=88/review", "--review-context=workro/review").returncode, 0)
        dg.state["statuses_by_head"] = {HEAD_A: [_st("88/review", "success", "signer"), _st("workro/review", "success", "stranger")]}
        self.assertEqual(dg.verify("--review-context=88/review", "--review-context=workro/review").returncode, 3)

    def test_a4_no_lockout_and_broken_trusted_signers_refused(self):
        for tier in ("normal", "high"):
            sts = [_st("88/review", "success", "operator")] + ([_st("88/blind", "success", "operator")] if tier == "high" else [])
            cli = self._ship()
            cli.task, cli.head_statuses = cli.evidence(7, test_ship.HEAD, tier), {test_ship.HEAD: sts}
            res = cli.invoke()
            self.assertEqual(res.returncode, 0, res.stderr); self.assertIn("trusted-signers absent", res.stderr)
            mh = _MergePrHarness(self); mh.state["statuses_by_head"] = {mh.head: sts}
            cp_m, _ = mh.run("--tier", tier)
            self.assertEqual(cp_m.returncode, 0, cp_m.stdout + cp_m.stderr); self.assertIn("trusted-signers absent", cp_m.stdout)
            dg = _DeployGateHarness(self); dg.state["statuses_by_head"] = {HEAD_A: sts}
            cp_v = dg.verify()
            self.assertEqual(cp_v.returncode, 0, cp_v.stderr); self.assertIn("trusted-signers absent", cp_v.stdout)

        for kind in ("empty", "mode_644", "symlink", "bot"):
            def break_f(path: Path, k=kind):
                if k == "empty": _write_600(path, "# comment\n")
                elif k == "mode_644": path.write_text("signer\n", encoding="utf-8"); path.chmod(0o644)
                elif k == "symlink": real = path.parent / "real-s"; _write_600(real, "signer\n"); os.symlink(real, path)
                else: _write_600(path, "bad[bot]\n")
            cli = self._ship(); break_f(cli.deploy_root / "state/deploy-main/trusted-signers"); self.assertNotEqual(cli.invoke().returncode, 0)
            mh = _MergePrHarness(self); break_f(mh.gate_state / "trusted-signers"); self.assertEqual(mh.run()[0].returncode, 9)
            dg = _DeployGateHarness(self); break_f(dg.gate_state / "trusted-signers"); self.assertEqual(dg.verify().returncode, 3)

    def test_earlier_closed_findings_preserved(self):
        # 1. Merging account must be listed non-bot User in trusted-actors even without trusted-signers.
        for bad in ({"login": "stranger", "type": "User"}, {"login": "operator", "type": "Bot"}):
            self._check_all_four_refuse(lambda _h: [_st("88/review", "success", "reviewer")], merger_user=bad, merged_by=bad)
        # 2. Policy files checked before early return when no new commits.
        dg = _DeployGateHarness(self)
        bad_s = dg.gate_state / "trusted-signers"; bad_s.write_text("signer\n", encoding="utf-8"); bad_s.chmod(0o644)
        self.assertEqual(dg.verify(target=dg.base_commit).returncode, 3)
        bad_s.unlink()
        cp_noop = dg.verify(target=dg.base_commit)
        self.assertEqual(cp_noop.returncode, 0); self.assertIn("trusted-signers absent", cp_noop.stdout)
        # 3. deploy-main.sh prints verifier lines on success and refusal.
        gate = test_deploy_gate.DeployGateTest(); self.addCleanup(gate.doCleanups); gate.setUp(); gate.install()
        ok = gate.deploy()
        self.assertIn("deploy-gate: trusted-signers absent", ok.stdout)
        self.assertIn("deploy-gate: PR #7 tier=unknown reason=tier_not_known", ok.stdout)
        (gate.src / "bin/sample").write_text("v2\n"); gate.commit(); gate.env["STATE"] = "failure"
        ref = gate.deploy(expected=3)
        self.assertIn("deploy-gate: trusted-signers absent", ref.stderr)
        self.assertIn("deploy-gate: PR #7 tier=unknown reason=tier_not_known", ref.stderr)
        # 4. Symlink/dir/FIFO/deeply nested deploy.json & FIFO operator files refuse without blocking.
        with tempfile.TemporaryDirectory() as td:
            base = Path(os.path.realpath(td))
            for kind in ("dir", "fifo", "nested", "symlink"):
                c = base / f"cfg-{kind}"; c.mkdir(); (c / "denylist.txt").write_text("# empty\n", encoding="utf-8"); dj = c / "deploy.json"
                if kind == "dir": dj.mkdir()
                elif kind == "fifo": os.mkfifo(dj)
                elif kind == "nested": dj.write_text("[" * 5000 + "]" * 5000, encoding="utf-8")
                else: real = c / "real.json"; real.write_text("{}", encoding="utf-8"); os.symlink(real, dj)
                cp_m, _ = _MergePrHarness(self).run(env_overrides={"WORKRO_DEPLOY_ROOT": None, "WORKRO_CONFIG_DIR": str(c)})
                self.assertEqual(cp_m.returncode, 9, kind); self.assertIn("deploy_config_invalid", cp_m.stdout); self.assertIn("WORKRO_DEPLOY_ROOT", cp_m.stdout)
                cli = self._ship(); cli.deploy_root, cli.config_dir = None, c
                res_s = cli.invoke(); self.assertNotEqual(res_s.returncode, 0, kind); self.assertIn("deploy_config_invalid", res_s.stderr)
            for op_name in ("trusted-actors", "trusted-signers"):
                droot = base / f"fifo-{op_name}"; _write_600(droot / "state/deploy-main/trusted-actors", "operator\n")
                target = droot / "state/deploy-main" / op_name
                if target.exists(): target.unlink()
                os.mkfifo(target, 0o600)
                with self.assertRaises(GATE.SignatureCheckError):
                    GATE.load_signature_policy(str(droot))
        # 5. merge-pr.sh refuses empty and repeated --tier.
        mh_t = _MergePrHarness(self)
        for bad_args in (("--tier", ""), ("--tier=",), ("--tier", "normal", "--tier", "high"), ("--tier=normal", "--tier=high")):
            cp, calls = mh_t.run(*bad_args)
            self.assertEqual(cp.returncode, 2); self.assertEqual(calls, [])

    def test_list_m_direct_verify_head_signatures_table(self):
        """List M (M1-M13): direct table coverage of verify_head_signatures."""
        p_on = GATE.SignaturePolicy(frozenset({"operator", "reviewer"}), frozenset({"operator", "signer"}))
        p_only = GATE.SignaturePolicy(frozenset({"operator", "reviewer"}), frozenset({"signer"}))
        p_off = GATE.SignaturePolicy(frozenset({"operator", "reviewer"}), None)
        rev = _st("88/review", "success", "signer")
        p1_n = [0]
        fill = lambda s, n: [_st("ci/f", "success", "operator", id=s - i) for i in range(n)]
        def m13_api(ep, _s, _l):
            pg = int(ep.split("&page=")[1]) if "&page=" in ep else 1
            if pg == 1:
                p1_n[0] += 1
                return [_st("88/review", "success", "signer", id=1000 + p1_n[0]), *fill(900, 99)]
            return fill(800, 100) if pg == 2 else []
        # (row, policy, head, base_contexts, tier, merger, statuses, api_json, expected_code)
        rows = (
            ("M1", p_on, HEAD_A, ("88/review",), None, "operator", [_st("88/review", "success", "operator"), rev], None, "signer_matches_merger"),
            ("M2", p_only, HEAD_A, ("88/review",), None, "operator", [rev, _st("88/x", "failure", "signer")], None, None),
            ("M3_unlisted", p_only, HEAD_A, ("88/review",), None, "operator", [rev, _st("88/x", "failure", "stranger")], None, "signature_untrusted"),
            ("M3_no_creator", p_only, HEAD_A, ("88/review",), None, "operator", [rev, {"context": "88/x", "state": "failure"}], None, "signature_untrusted"),
            ("M4", p_only, HEAD_A, ("workro/review",), None, "operator", [_st("workro/review", "success", "operator"), _st("88/x", "success", "stranger")], None, "signature_untrusted"),
            ("M5", p_only, HEAD_A, ("88/review",), "high", "operator", [rev], None, "blind_not_success"),
            ("M6_signers", p_only, HEAD_A, ("88/review",), "normal", "operator", [rev, _st("88/Blind", "failure", "signer")], None, "blind_not_success"),
            ("M6_no_signers", p_off, HEAD_A, ("88/review",), "normal", None, [_st("88/review", "success", "operator"), _st("88/Blind", "failure", "signer")], None, None),
            ("M7", p_only, HEAD_A, ("88/S",), None, "operator", [_st("88/S", "success", "signer")], None, None),
            ("M8", p_only, HEAD_A, ("88/review",), None, "operator", [_st("88/review-extra", "success", "signer")], None, "review_not_success"),
            ("M9", p_only, HEAD_A, ("88/review", "workro/review"), None, "operator", [rev, _st("Workro/Review", "success", "operator")], None, "signature_not_success"),
            ("M10_review", p_on, HEAD_A, ("88/review",), None, "OPERATOR", [_st("88/review", "success", "operator")], None, "signer_matches_merger"),
            ("M10_extra", p_on, HEAD_A, ("88/review",), None, "OPERATOR", [rev, _st("88/x", "success", "operator")], None, "signer_matches_merger"),
            ("M11", p_only, "A" * 40, ("88/review",), None, "operator", [rev], None, None),
            ("M12", p_only, HEAD_A, ("88/review",), "small", "operator", [rev], None, None),
            ("M13", p_only, HEAD_A, ("88/review",), None, "operator", None, m13_api, "statuses_snapshot_unstable"),
        )
        for row, pol, head, ctxs, tier, merger, sts, api_fn, want in rows:
            with self.subTest(row=row):
                kw = dict(repo=REPO, pr_num=7, head_sha=head, policy=pol, base_contexts=ctxs, caller_tier=tier, merger_login=merger, statuses=sts, api_json=api_fn)
                if want is None:
                    self.assertIsInstance(GATE.verify_head_signatures(**kw), GATE.SignatureCheckResult)
                else:
                    with self.assertRaises(GATE.SignatureCheckError) as exc:
                        GATE.verify_head_signatures(**kw)
                    self.assertEqual(exc.exception.code, want)

    def test_j_merge_pr_squash_message_strips_trailers_in_both_gate_modes(self):
        """Acceptance J: merge-pr.sh passes subject + cleaned body once in both file and --run modes."""
        with tempfile.TemporaryDirectory(prefix="workro-s2-j-") as td:
            root = Path(os.path.realpath(td))
            home, cfg, fake_bin = root / "home", root / "config", root / "bin"
            for d in (home, cfg, fake_bin):
                d.mkdir()
            (cfg / "denylist.txt").write_text("# empty\n", encoding="utf-8")
            deploy_root = root / "deploy-root"
            gate_state = deploy_root / "state" / "deploy-main"
            _write_600(gate_state / "trusted-actors", "operator\nreviewer\n")

            origin, seed = root / "origin.git", root / "seed"
            origin.mkdir(); seed.mkdir()
            _run_git(origin, home, "init", "-q", "--bare", "-b", "main")
            _run_git(origin, home, "config", "uploadpack.allowAnySHA1InWant", "true")
            _run_git(seed, home, "init", "-q", "-b", "main")
            (seed / "README.md").write_text("base\n", encoding="utf-8")
            _run_git(seed, home, "add", "-A"); _run_git(seed, home, "commit", "-q", "-m", "base")
            main_sha = _run_git(seed, home, "rev-parse", "HEAD")
            _run_git(seed, home, "remote", "add", "origin", str(origin)); _run_git(seed, home, "push", "-q", "origin", "main")

            rich_msg = (
                "head commit subject\n\n"
                "First body paragraph.\n\n"
                "Second paragraph with Co-authored-by: prose mention kept.\n"
                "claude-session: lowercase kept\n"
                "cursor-task: lowercase kept\n"
                "workro-attempt-uuid: lowercase kept\n\n"
                "  Co-authored-by : Helper One\n"
                "CO-AUTHORED-BY: Helper Two\n"
                "Claude-Session: sess-1\n"
                "  Cursor-Task : task-1 done\n"
                "Workro-Attempt-UUID: 00000000-0000-0000-0000-000000000001\n\n"
            )
            expected_rich_body = (
                "First body paragraph.\n\n"
                "Second paragraph with Co-authored-by: prose mention kept.\n"
                "claude-session: lowercase kept\n"
                "cursor-task: lowercase kept\n"
                "workro-attempt-uuid: lowercase kept"
            )
            empty_body_msg = (
                "subject only commit\n\n"
                "Cursor-Task: task-2 done\n"
                "Co-authored-by: Helper One\n"
            )

            _run_git(seed, home, "checkout", "-q", "-b", "feat-rich", "main")
            (seed / "rich.txt").write_text("rich\n", encoding="utf-8")
            _run_git(seed, home, "add", "-A"); _run_git(seed, home, "commit", "-q", "-m", rich_msg)
            head_rich = _run_git(seed, home, "rev-parse", "HEAD")
            _run_git(seed, home, "push", "-q", "origin", "feat-rich")

            _run_git(seed, home, "checkout", "-q", "-b", "feat-empty", "main")
            (seed / "empty.txt").write_text("empty\n", encoding="utf-8")
            _run_git(seed, home, "add", "-A"); _run_git(seed, home, "commit", "-q", "-m", empty_body_msg)
            head_empty = _run_git(seed, home, "rev-parse", "HEAD")
            _run_git(seed, home, "push", "-q", "origin", "feat-empty")

            engine = root / "engine"
            _run_git(root, home, "clone", "-q", str(origin), str(engine))
            _run_git(engine, home, "fetch", "-q", "origin", "main", head_rich, head_empty)
            trees = {
                head_rich: _run_git(engine, home, "merge-tree", "--write-tree", "origin/main", head_rich).splitlines()[0],
                head_empty: _run_git(engine, home, "merge-tree", "--write-tree", "origin/main", head_empty).splitlines()[0],
            }

            calls_log = root / "gh-calls.jsonl"
            env_log = root / "gh-env.jsonl"
            squash_json = root / "squash.json"
            fake_gh = fake_bin / "gh"
            fake_gh.write_text(
                f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
calls_path = Path(os.environ["FAKE_GH_CALLS"])
with calls_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
with open(os.environ["FAKE_GH_ENV"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": args, "gh_host": os.environ.get("GH_HOST")}}) + "\\n")
repo = os.environ["WORKRO_OPS_REPO"]
head = os.environ["FAKE_HEAD"]
tree = os.environ["FAKE_TREE"]
base = os.environ["FAKE_MAIN"]
squash_path = Path(os.environ["FAKE_SQUASH"])
if args[:2] == ["pr", "merge"]:
    squash_path.write_text(json.dumps({{"sha": "b" * 40, "tree": {{"sha": tree}}, "parents": [{{"sha": base}}]}}), encoding="utf-8")
    sys.exit(0)
if args[:2] == ["api", "graphql"]:
    print(json.dumps({{"data": {{"repository": {{"pullRequest": {{"reviewThreads": {{"totalCount": 1, "nodes": [{{"isResolved": True}}]}}}}}}}}}}))
    sys.exit(0)
if args[:2] == ["run", "download"]:
    dest = Path(args[args.index("-D") + 1])
    (dest / "record.txt").write_text(os.environ["FAKE_GATE_BODY"], encoding="utf-8")
    sys.exit(0)
assert args[0] == "api" and args[2:] == ["--hostname", os.environ["GH_HOST"]], args
ep = args[1]
if ep == "user":
    print(json.dumps({{"login": "operator", "type": "User"}})); sys.exit(0)
if ep == f"repos/{{repo}}/pulls/42":
    merged = any(json.loads(ln)[:2] == ["pr", "merge"] for ln in calls_path.read_text(encoding="utf-8").splitlines() if ln.strip())
    print(json.dumps({{
        "number": 42, "state": "closed" if merged else "open", "merged": merged,
        "merge_commit_sha": "b" * 40 if merged else None,
        "title": "synthetic pr title", "body": "synthetic pr body",
        "base": {{"ref": "main", "repo": {{"full_name": repo}}}},
        "head": {{"sha": head}},
    }}))
    sys.exit(0)
if ep == f"repos/{{repo}}/commits/{{head.lower()}}/statuses?per_page=100":
    print(json.dumps(json.loads(os.environ["FAKE_STATUSES"]))); sys.exit(0)
if ep == f"repos/{{repo}}/git/ref/heads/main":
    print(json.dumps({{"ref": "refs/heads/main", "object": {{"type": "commit", "sha": base}}}})); sys.exit(0)
if ep == f"repos/{{repo}}/actions/runs/7001":
    print(json.dumps({{
        "id": 7001, "path": ".github/workflows/merge-gate.yml", "event": "workflow_dispatch",
        "head_branch": "main", "status": "completed", "conclusion": "success",
        "repository": {{"full_name": repo}}, "head_repository": {{"full_name": repo}},
    }}))
    sys.exit(0)
if ep == f"repos/{{repo}}/git/commits/" + ("b" * 40):
    print(squash_path.read_text(encoding="utf-8")); sys.exit(0)
sys.stderr.write("unexpected gh call: " + repr(args) + "\\n"); sys.exit(1)
""",
                encoding="utf-8",
            )
            fake_gh.chmod(0o700)

            for head_label, target_head, expected_body in (
                ("rich_body", head_rich, expected_rich_body),
                ("empty_body", head_empty, ""),
            ):
                gate_body = f"{trees[target_head]}\n10 passed in 1.00s\n2 passed in 0.20s\nleak=0\nsuite_seconds=2\n"
                gate_file = root / f"gate-{head_label}.txt"
                gate_file.write_text(gate_body, encoding="utf-8")
                for mode_label, gate_args in (("file", [str(gate_file)]), ("run", ["--run", "7001"])):
                    with self.subTest(head=head_label, mode=mode_label):
                        calls_log.write_text("", encoding="utf-8")
                        env_log.write_text("", encoding="utf-8")
                        if squash_json.exists():
                            squash_json.unlink()
                        env = {
                            "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
                            "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1",
                            "GH_HOST": test_ops_scripts.SYNTH_HOST,
                            "WORKRO_OPS_REPO": REPO, "WORKRO_OPS_ENGINE": str(engine),
                            "WORKRO_CONFIG_DIR": str(cfg), "WORKRO_DEPLOY_ROOT": str(deploy_root),
                            "FAKE_GH_CALLS": str(calls_log), "FAKE_GH_ENV": str(env_log),
                            "FAKE_SQUASH": str(squash_json), "FAKE_HEAD": target_head,
                            "FAKE_TREE": trees[target_head], "FAKE_MAIN": main_sha,
                            "FAKE_GATE_BODY": gate_body,
                            "FAKE_STATUSES": json.dumps([_st("88/review", "success", "reviewer")]),
                        }
                        cp = subprocess.run(
                            ["bash", str(MERGE_PR_SH), "42", target_head, *gate_args],
                            env=env, capture_output=True, text=True, timeout=60,
                        )
                        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
                        calls = [json.loads(ln) for ln in calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                        merges = [c for c in calls if c[:2] == ["pr", "merge"]]
                        self.assertEqual(len(merges), 1, calls)
                        m = merges[0]
                        env_recs = [json.loads(ln) for ln in env_log.read_text(encoding="utf-8").splitlines()]
                        pinned_host = env_recs[0]["gh_host"]
                        self.assertTrue(pinned_host)
                        self.assertNotEqual(pinned_host, env["GH_HOST"])
                        self.assertTrue(all(r["gh_host"] == pinned_host for r in env_recs), env_recs)
                        self.assertEqual(m[m.index("-R") + 1], f"{pinned_host}/{REPO}")
                        self.assertIn("--squash", m)
                        self.assertEqual(m[m.index("--match-head-commit") + 1], target_head)
                        self.assertEqual(m[m.index("--subject") + 1], "synthetic pr title (#42)")
                        self.assertEqual(m[m.index("--body") + 1], expected_body)
                        for forbidden in ("Helper One", "Helper Two", "sess-1", "task-1 done", "00000000-0000-0000-0000-000000000001"):
                            self.assertNotIn(forbidden, m[m.index("--body") + 1])

            # Negative check: gate checks stay intact (missing 88/review refuses with zero merge calls in both modes).
            gate_file_neg = root / "gate-neg.txt"
            neg_body = f"{trees[head_rich]}\n10 passed in 1.00s\n2 passed in 0.20s\nleak=0\nsuite_seconds=2\n"
            gate_file_neg.write_text(neg_body, encoding="utf-8")
            for mode_label, gate_args in (("file", [str(gate_file_neg)]), ("run", ["--run", "7001"])):
                with self.subTest(neg_gate=mode_label):
                    calls_log.write_text("", encoding="utf-8")
                    env_log.write_text("", encoding="utf-8")
                    env = {
                        "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
                        "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1",
                        "WORKRO_OPS_REPO": REPO, "WORKRO_OPS_ENGINE": str(engine),
                        "WORKRO_CONFIG_DIR": str(cfg), "WORKRO_DEPLOY_ROOT": str(deploy_root),
                        "FAKE_GH_CALLS": str(calls_log), "FAKE_GH_ENV": str(env_log),
                        "FAKE_SQUASH": str(squash_json), "FAKE_HEAD": head_rich,
                        "FAKE_TREE": trees[head_rich], "FAKE_MAIN": main_sha,
                        "FAKE_GATE_BODY": neg_body,
                        "FAKE_STATUSES": json.dumps([]),
                    }
                    cp = subprocess.run(
                        ["bash", str(MERGE_PR_SH), "42", head_rich, *gate_args],
                        env=env, capture_output=True, text=True, timeout=60,
                    )
                    self.assertEqual(cp.returncode, 9, cp.stdout + cp.stderr)
                    calls = [json.loads(ln) for ln in calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                    self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls), calls)


if __name__ == "__main__":
    unittest.main()
