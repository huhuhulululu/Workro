"""Shared helpers and base fixture class for `workro split` intake tests.

No test_* methods and no runTest method, so unittest discovery ignores this
module.
"""

from __future__ import annotations

import contextlib
import copy
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from tests.cli_harness import write_synthetic_repo_policy
from tests.replay_helpers import load_replay_fixture
from tests.synthetic_shapes import linux_home_path, mail_address, tilde_home_path
from workro import cli, intake_split, policy

_GIT_READ_ONLY = frozenset({"rev-parse", "ls-tree", "ls-files", "cat-file"})


def _git_env(home: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "HOME": home, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Fixture", "GIT_COMMITTER_NAME": "Fixture",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    })
    return env


_DECISION = {"placement": "local", "lane_id": "fixture-lane", "agent": "fixture-agent", "model": "fixture-model", "effort": "high"}
_NORMAL_DATA = {"repo_class": "normal", "task_local_only": False, "no_model_read": []}


def _diagnose_route_fixture():
    """R2 replay config with diagnose ratings and a registered build stage (synthetic)."""
    base = copy.deepcopy(load_replay_fixture("R2"))
    base["snapshot"]["taken_at"] = datetime.now(timezone.utc).isoformat()
    config = base["config"]
    config["lanes"]["stages"].append({"name": "build", "placement_constraint": "any"})
    for rating in list(config["routing"]["ratings"]):
        diag = copy.deepcopy(rating)
        diag["id"] = "diag-" + rating["id"]
        diag["task_type"] = "diagnose"
        config["routing"]["ratings"].append(diag)
    return config, base["snapshot"]


_CUT_SENTENCES = (
    "Cut the goal into the smallest tasks that can each be reviewed and merged alone.",
    "Use depends_on only where the evidence is a real producer and consumer, never for convenience or reading order.",
    "Keep one task when a cut would make two tasks edit the same file.",
    "Each verify command is one plain command: no shell syntax, no pipe, no redirect, no command chain.",
)
_OVERLAP_SENTENCES = (
    "Unlisted companion tests emit a non-blocking advisory warning on stderr during plan and scope checks.",
    "Only the files a task lists in allowed_files, and its generated artifacts, count for the overlap of two tasks.",
    "A test that a task merely reaches through an import never counts, also when another task lists that test.",
    "Two unordered tasks that list the same file are refused as file_overlap.",
    "Under workro go, a task without prerequisites starts at once from main, without the changes of the other tasks.",
    "A task with prerequisites starts only after each of them is written, reviewed, merged and, where Workro deploys, deployed.",
)
_TITLE_SENTENCE = "Each title is one short Chinese line that says what changes, with identifiers in their original form."


_FIXTURE_FILES = {
    "src/pkg/__init__.py": "",
    "src/pkg/alpha.py": "def alpha():\n    return 1\n",
    "src/pkg/beta.py": "def beta():\n    return 2\n",
    "src/pkg/shared.py": "def shared_helper():\n    return 3\n",
    "tests/test_alpha.py": "import unittest\n",
    "tests/test_beta.py": "import unittest\n",
}


def _task(task_id: str, allowed: list, prompt: str = None, depends_on: list = None) -> dict:
    return {
        "id": task_id,
        "title": f"Update {task_id}",
        "task_prompt": prompt or f"Change the {task_id} module and its unit test only.",
        "allowed_files": allowed,
        "verify": [f"PYTHONPATH=src python3 -B -m unittest tests.test_{task_id}"],
        "risk": "small",
        "est_lines": 40,
        "depends_on": depends_on or [],
    }


def _sensitive_values() -> dict:
    return {
        "abs_path": linux_home_path("synth-op", "proj"),
        "tilde_path": tilde_home_path(".config", "workro", "cfg"),
        "email": mail_address("synth-op", "example.invalid"),
        "secret_sk": "sk" + "-" + "a" * 20,
    }



class IntakeSplitBase(unittest.TestCase):
    """Shared intake-split fixture without test_* methods."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-split-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.repo = self.root / "repo"
        home = self.root / "home"
        home.mkdir()
        env = _git_env(str(home))

        def git(*args: str) -> str:
            return subprocess.run(["git", "-c", "gc.auto=0", "-c", "user.useConfigOnly=false", "-c", "user.email=", *args], env=env, check=True, capture_output=True, text=True).stdout

        git("init", "-q", str(self.repo))
        for rel, content in _FIXTURE_FILES.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        git("-C", str(self.repo), "add", "--", *sorted(_FIXTURE_FILES))
        git("-C", str(self.repo), "commit", "-q", "-m", "fixture")
        self.base = git("-C", str(self.repo), "rev-parse", "HEAD").strip()
        self.goal = self.root / "goal.md"
        self.goal.write_text(
            "# Goal\n\nUpdate alpha and beta independently.\n\n"
            "Keep the module interfaces unchanged.\n"
            "The project uses Python and unittest.\n",
            encoding="utf-8",
        )
        self.out = self.root / "out"
        self.config_dir = self.root / "config"
        self.config_dir.mkdir()
        write_synthetic_repo_policy(
            self.config_dir,
            "example/repo",
            entry={"local_only": False, "repo_class": "normal"},
            extra_repos={str(self.repo): {"local_only": True, "repo_class": "normal"}},
        )
        patcher = mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.config_dir), "WORKRO_STATE_DIR": str(self.root / "state")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.calls = []
        self.routed = []

    def _source(self, plan, revision=None) -> callable:
        replies = iter((plan, revision if revision is not None else plan))

        def source(brief, node, decision):
            self.calls.append((brief, dict(node), dict(decision)))
            reply = next(replies)
            return reply if isinstance(reply, str) else "```json\n" + json.dumps(reply) + "\n```\n"
        return source

    def _route(self, decision=_DECISION) -> callable:
        def route_fn(node):
            self.routed.append(dict(node))
            return dict(decision)
        return route_fn

    def _split(self, plan, *, revision=None, route_fn="default", extra=(), base_sha=None):
        out, err = io.StringIO(), io.StringIO()
        argv = ["split", str(self.goal), "--repo", str(self.repo), "--base-sha", base_sha or self.base, "--out", str(self.out), *extra]
        kwargs = {} if plan is None else {"split_reply_source": self._source(plan, revision)}
        if route_fn is not None:
            kwargs["split_route_fn"] = self._route() if route_fn == "default" else route_fn
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv, **kwargs)
        return code, out.getvalue(), err.getvalue()

    def _out_entries(self) -> list:
        return sorted(p.name for p in self.out.iterdir()) if self.out.exists() else []

    def _write_repo_policy(self, entry: dict, *, legacy_entry: dict | None = None) -> None:
        doc = {"version": 1, "repos": {"example/repo": entry}, "legacy_policy_path": "legacy.json"}
        doc["sha256"] = policy.policy_digest(doc)
        legacy = {"repos": {"example/repo": entry if legacy_entry is None else legacy_entry}}
        for name, value in (("repo-policy.json", doc), ("legacy.json", legacy)):
            (self.config_dir / name).write_text(json.dumps(value), encoding="utf-8")

    def _replay_policy_plan(self, **fields):
        plan = {"tasks": [
            {**_task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"]), **fields},
            {**_task("beta", ["src/pkg/beta.py", "tests/test_beta.py"]), **fields},
        ]}
        reply = self.root / "reply.json"
        reply.write_text(json.dumps(plan), encoding="utf-8")
        return self._split(None, extra=["--repo-id", "example/repo", "--reply-file", str(reply)])

    def _write_high_risk_paths(self, listed) -> None:
        doc = {"repos": {"example/repo": {"high_risk_paths": listed}}}
        (self.config_dir / "accept-policy.json").write_text(json.dumps(doc), encoding="utf-8")

    def _risk_after_policy(self, allowed, risk="normal"):
        plan, err = {"tasks": [{**_task("alpha", allowed), "risk": risk}]}, io.StringIO()
        with contextlib.redirect_stderr(err):
            intake_split._apply_repo_policy(plan, "example/repo")
        return plan["tasks"][0]["risk"], err.getvalue()

    def _small_order(self):
        lines = ("Tier: normal. Repo: example/repo.", "Allowed files: src/pkg/alpha.py", "Verify: make a",
                 "Size: about 40 lines", "Change alpha.")
        self.goal.write_text("\n".join(lines), encoding="utf-8")
        return intake_split.parse_order(self.goal.read_bytes(), repo_id="example/repo", risk="normal")

    def _publish_order(self, order):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            paths = intake_split.publish_order(order, self.repo, self.base, self.out, repo_id="example/repo")
        return paths, err.getvalue()

