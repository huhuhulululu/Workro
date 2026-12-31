"""``workro go`` and ``workro split`` CLI adapter extracted from ``workro.cli``."""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time

from . import policy as workro_policy
from .ledger import Ledger
from .policy import ConfigFileError, resolve_config_dir

_MISSING = object()


def _cli_mod():
    """Return the live ``workro.cli`` module without creating an import cycle at import time."""
    mod = sys.modules.get("workro.cli")
    if mod is not None:
        return mod
    from . import cli
    return cli


def _cli_attr(name: str):
    """Resolve ``name`` while honoring patches on either ``workro.cli`` or ``workro.cli_go``."""
    cli_mod = sys.modules.get("workro.cli")
    if cli_mod is not None and name in vars(cli_mod):
        cli_val = vars(cli_mod)[name]
        orig = _ORIG_EXPORTS.get(name, _MISSING)
        if orig is _MISSING or cli_val is not orig:
            return cli_val
    if name in globals():
        return globals()[name]
    return getattr(_cli_mod(), name)


def _split_route_fn(runner, gateway_runner, *, clock=time.monotonic, sleep=time.sleep):
    """Route the decompose diagnose node, waiting while local capacity can clear; no ledger, no reservations."""
    from . import host_busy, rework_writer, route as workro_route, split_worker
    policy_ref = []

    def route_once(node):
        lazy_attr = _cli_attr("_lazy_attr")
        load_cfg = lazy_attr("load_config")
        route_fn_target = lazy_attr("route_node")
        keyallow_mod = lazy_attr("keyallow")
        readings_mod = lazy_attr("readings")
        cfg_dir = _cli_attr("resolve_config_dir")()
        load_kw = {"config_dir": cfg_dir, "enforce_launch_qualification": False}
        if policy_ref and load_cfg is workro_route.load_config:
            load_kw["_repo_policy"] = policy_ref[0]
        config = load_cfg(**load_kw)
        if not isinstance(config, dict) or "reason" in config:
            return {"reason": config.get("reason") if isinstance(config, dict) else "invalid_routing_config"}
        pdec = workro_policy.classify_repo_policy(node.get("repo"), config.get("repo_policy"))
        if "data_level" in node:
            derived_level = node["data_level"]
            if type(derived_level) is not str or derived_level not in workro_policy.VALID_DATA_LEVELS:
                return {"reason": workro_policy.INVALID_DATA_LEVEL_REASON}
            if derived_level == workro_policy.NO_MODEL_LEVEL:
                return {"reason": workro_policy.DATA_LEVEL_NO_MODEL_REASON}
        else:
            if not pdec.ok:
                return {"reason": pdec.reason or workro_policy.POLICY_UNREADABLE_REASON}
            derived_level = pdec.policy_level
        trusted_local_only = bool(
            pdec.ok
            and pdec.provenance in ("trusted_local_only", "trusted_normal")
            and (pdec.trusted_local_only or derived_level == "local_only")
        )
        node = {
            **node,
            "data_level": derived_level,
            "data": _cli_attr("_derive_node_data")(node.get("repo"), derived_level, config),
        }
        gateway_exec = gateway_runner if gateway_runner is not None else runner
        try:
            provider = keyallow_mod.make_key_allow_provider(
                lanes_cfg=config["lanes"],
                routing_cfg=config["routing"],
                config_dir=cfg_dir,
                runner=gateway_exec,
                settings=config.get("settings"),
            )
        except ConfigFileError as exc:
            return {"reason": str(exc)}
        snapshot_kwargs = {"key_allow_provider": provider, "config_dir": cfg_dir}
        if "limits" in config:
            snapshot_kwargs["parsed_limits"] = readings_mod.parse_limits(config["limits"])
        if runner is not None:
            snapshot_kwargs["run_cmd"] = runner
        snapshot = readings_mod.snapshot(**snapshot_kwargs)
        if isinstance(snapshot, dict) and "reason" in snapshot:
            return {"reason": snapshot["reason"]}
        route_kw = {"trusted_local_only": trusted_local_only} if route_fn_target is workro_route.route else {}
        return route_fn_target(node, config, snapshot, _cli_attr("datetime").now(timezone.utc).isoformat(), **route_kw)

    def route_fn(node):
        deadline = clock() + split_worker.DEFAULT_TIMEOUT_S
        while True:
            result = route_once(node)
            if (result.get("reason") != "no_legal_candidate"
                    or not rework_writer.capacity_exclusion_can_clear(
                        result.get("excluded") or (), _cli_attr("resolve_config_dir")()
                    )):
                return result
            left = deadline - clock()
            if left <= 0:
                return result
            sleep(min(host_busy.PAUSE_S, left))

    route_fn._policy_ref = policy_ref
    return route_fn


def _saved_go_revision(workers, brief, worker_dir):
    """Recover the dispatched revision when validation now describes the same refused plan differently."""
    from . import accept_fs, intake_split, split_worker
    request, heading, findings = brief.rpartition("\n# Revise the plan\n")
    _, marker, plan = findings.rpartition("\nRefused plan:\n")
    if not heading or not marker:
        return brief
    requests = (request, request.replace(intake_split._ESTIMATE_REQUIREMENT, "", 1))
    first_workers = {worker_dir(text) for text in requests}
    for path in workers.glob("*/state.json"):
        directory = path.parent
        if directory in first_workers or directory.is_symlink():
            continue
        state = split_worker._load_state(directory)
        if state.get("status") == "closed":
            continue
        attempt = state.get("attempt")
        if type(attempt) is not int:
            raise intake_split.SplitRefused("split_state_unreadable", f"invalid split attempt in {directory}")
        spec, error = accept_fs._read_small_regular_text(
            directory / f"attempt-{attempt}.spec.md", anchor_dir=workers,
            max_bytes=len(brief.encode("utf-8")) + split_worker.MAX_REPLY_BYTES,
        )
        if error:
            raise intake_split.SplitRefused("split_state_unreadable", f"invalid split spec in {directory}")
        saved, _, _ = spec.rpartition("\n\n# Read-only worker contract\n")
        revision = intake_split.RevisionBrief(saved + "\n")
        if (any(revision.startswith(text + heading) for text in requests)
                and revision.endswith(marker + plan) and worker_dir(revision) == directory):
            return revision
    return brief


def _split_worker_source(root_dir, base_sha, runner, *, go_run=False):
    """Resume a worker dispatched before the estimate paragraph changed the brief cache key."""
    from . import intake_split, split_worker
    source = split_worker.worker_reply_source(root_dir, runner=runner)
    workers = Path(os.path.realpath(root_dir)) / "split-workers"

    def _resolve_cached_brief(brief, node):
        def worker_dir(text):
            key = json.dumps([node["repo"], base_sha, text], ensure_ascii=True, separators=(",", ":"))
            return workers / hashlib.sha256(key.encode("utf-8")).hexdigest()

        if workers.is_dir() and not os.path.lexists(worker_dir(brief) / "state.json"):
            previous = brief.replace(intake_split._ESTIMATE_REQUIREMENT, "", 1)
            directory = worker_dir(previous)
            if os.path.lexists(directory / "state.json"):
                # Keep the worker's locking, state validation and distinction between first and revised replies.
                return type(brief)(previous)
            if go_run and isinstance(brief, intake_split.RevisionBrief):
                # A go run has its own locked directory. Standalone split shares a root across goals.
                return _cli_attr("_saved_go_revision")(workers, brief, worker_dir)
        return brief

    def reply(brief, node, decision):
        return source(_resolve_cached_brief(brief, node), node, decision)

    reply.recover_existing = lambda brief, node: source.recover_existing(_resolve_cached_brief(brief, node), node)
    return reply


def _run_split(args, reply_source, route_fn, runner, gateway_runner):
    from . import intake_split
    if route_fn is None:
        route_fn = _cli_attr("_split_route_fn")(runner, gateway_runner)
    if reply_source is None:
        reply_source = (
            intake_split.reply_file_source(args.reply_file) if args.reply_file is not None
            else _cli_attr("_split_worker_source")(args.state_dir or _cli_attr("_state_dir")(), args.base_sha, runner)
        )
    try:
        paths = intake_split.split_goal(
            args.goal, args.repo, args.base_sha, args.out, route_fn=route_fn,
            reply_source=reply_source, risk=args.risk, repo_id=args.repo_id,
        )
    except intake_split.SplitRefused as exc:
        message, payload = intake_split.render_refusal(exc)
        if args.reply_file is None and (exc.kind in ("scope", "missing_est_lines") or exc.message.startswith("plan_check:")):
            note = "The parsed plan failed validation. A new go run is needed."
            message = f"{message}\n{note}"
            payload = json.dumps({**exc.as_dict(), "note": note}, sort_keys=True)
        print(message, file=sys.stderr)
        print(payload)
        return 1
    _cli_attr("_emit")({"ok": True, "task_specs": [str(path) for path in paths]})
    return 0


_PARSED_SPLIT_REFUSALS = frozenset({
    "scope", "plan_check", "missing_est_lines", "data_level_policy_mismatch",
    "placement_constraint_policy_mismatch",
})


class _GoRunLock:
    def __init__(self, run_dir, *, create):
        from . import entry
        self._fd, self.refusal, fd = None, None, None
        if not create and (run_dir.is_symlink() or not run_dir.is_dir()):
            self.refusal = entry._refused("handoff", "unknown_run")
            return
        try:
            if create:
                run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(run_dir / "run.lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK, 0o600)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("not regular")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            jpath = run_dir / "journal.json"
            if not create and (jpath.is_symlink() or not jpath.is_file()):
                os.close(fd)
                self.refusal = entry._refused("handoff", "unknown_run")
                return
            self._fd = fd
        except (BlockingIOError, OSError) as exc:
            if fd is not None:
                os.close(fd)
            self.refusal = entry._refused("handoff", "run_busy" if isinstance(exc, BlockingIOError) else "run_lock_unavailable")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self._fd is not None:
            fd, self._fd = self._fd, None
            os.close(fd)


DRIVE_TIMEOUT_SECONDS = 5400
_SLOT_CLEANUP_SUFFIX = " slot ended with the driver"


def _is_drive_timeout_reason(reason):
    return (reason.startswith("timed out waiting for ")
            or " call timed out with " in reason
            or "collect_timeout" in reason)


def _format_timeout_limit(timeout_s):
    value = float(timeout_s)
    return f"{int(value)}s" if value.is_integer() else f"{value:g}s"


def _drive_failure_reason(stderr, rc, *, timeout_s=None):
    slot_cleanup_suffix = _cli_attr("_SLOT_CLEANUP_SUFFIX")
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    reason = None
    for line in reversed(lines):
        if line.startswith("workro-run: "):
            candidate = line[12:].strip() or "drive_failed"
            if candidate.endswith(slot_cleanup_suffix):
                continue
            reason = candidate
            break
    if reason is None:
        reason = next(
            (line for line in reversed(lines)
             if "Next command:" not in line and not line.endswith(slot_cleanup_suffix)),
            f"workro_run_exit_{rc}" if rc else "missing_pr",
        )
    if timeout_s is not None and _cli_attr("_is_drive_timeout_reason")(reason):
        limit = _cli_attr("_format_timeout_limit")(timeout_s)
        if limit not in reason:
            reason = f"{reason} (limit {limit})"
    return reason


def _workro_bin():
    cand = Path(os.path.realpath(__file__)).parents[2] / "bin" / "workro"
    return str(cand) if cand.is_file() and os.access(cand, os.X_OK) else "workro"


@contextlib.contextmanager
def _with_env(updates, *, remove=()):
    saved = {k: os.environ.get(k) for k in (*updates, *remove)}
    for key in remove:
        os.environ.pop(key, None)
    os.environ.update(updates)
    try:
        yield
    finally:
        for k, prev in saved.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev


_GO_BASE_FETCH_TRIES = 3
_GO_BASE_FETCH_PAUSES_S = (2.0, 5.0)


class _GoBaseShaTryFailed(Exception):
    """One attempt to read remote main for go base_sha failed; the outer loop may retry."""


class _DefaultPollInterval:
    """Read the default of entry_wait on use, so that defining _GoDeps does not load that module."""

    def __get__(self, _obj, _owner=None):
        from .entry_wait import DEFAULT_POLL_INTERVAL_S
        return DEFAULT_POLL_INTERVAL_S


class _GoDeps:
    wait_poll_interval = _DefaultPollInterval()
    parts_as_runs = True  # Each part of a split order is a run of its own.
    sweeping = False
    detached = False  # Nobody reads the output of a scan that _scan_soon started.
    launch_session = {}
    _auto = False  # True for a resume that a scan started.
    notified_wait = None
    on_wait = None
    before_phase = None
    known_stop = None  # Time of the stop file that a resume found.

    def __init__(self, args, state_root, split_reply_source, split_route_fn, runner, gateway_runner):
        from . import entry_wait
        self.env, self._state_root = dict(os.environ), str(state_root)
        self.launch_session = {}
        self._auto = getattr(args, "auto_resume", None) is not None
        self._resuming, self._run, self._repo, self._checkout = args.resume is not None, args.resume or "", args.repo or "", ""
        self._split_reply_source, self._split_route_fn, self._runner, self._gateway_runner = split_reply_source, split_route_fn, runner, gateway_runner
        self._launch, self._config_checked, self._wave_commit = None, False, None
        self._base_branches = {}
        self._peer_wait_duration = entry_wait.DEFAULT_WAIT_DEADLINE_S
        self._peer_wait_deadline_at = None
        self.split_via = ""  # How the last split got its plan: passed_through or model.
        self.phases = {"handoff": self._handoff, "ship": self._ship}

    def clock(self):
        return _cli_attr("time").time()

    def sleep(self, seconds):
        if self.on_wait:
            self.on_wait()
        _cli_attr("time").sleep(seconds)

    @property
    def wait_deadline(self):
        """Give before_phase the budget remaining since the first announcement."""
        if self._peer_wait_deadline_at is None:
            return self._peer_wait_duration
        return max(0, self._peer_wait_deadline_at - self.clock())

    @wait_deadline.setter
    def wait_deadline(self, seconds):
        self._peer_wait_duration = seconds

    def _observe_peer_registry(self, observe, *, announcing=False):
        from . import entry, host_reservations
        if self._peer_wait_deadline_at is None:
            self._peer_wait_deadline_at = self.clock() + self.wait_deadline
        first = True
        # A later wave still gets a normal first observation after a long ship.
        while True:
            timeout = host_reservations.DEFAULT_LOCK_TIMEOUT_S
            if not first:
                remaining = self.wait_deadline
                if remaining <= 0:
                    break
                timeout = min(timeout, remaining)
            try:
                result = observe(timeout)
            except host_reservations.HostReservationError as exc:
                if announcing and exc.code != "reservation_lock_timeout":
                    raise entry.PhaseRefused(exc.code, self.resume_command()) from exc
                if first:
                    print(f"workro go: {exc.code}", file=sys.stderr)
                    first = False
                remaining = self.wait_deadline
                if remaining > 0:
                    self.sleep(min(self.wait_poll_interval, remaining))
            else:
                if first or self.wait_deadline > 0:
                    return result
                break
        raise entry.PhaseRefused("awaiting_files", self.resume_command())

    def session_env(self):
        return {**self.env, **self.launch_session}

    def announce_run(self, run_id):
        try:
            if sys.stderr is None:
                raise OSError("standard error is closed")
            print(f"workro go: run {run_id}", file=sys.stderr, flush=True)
        except (OSError, ValueError):
            # print() would send later messages to standard output, or fail again
            # and change the outcome or the exit code of the run.
            sys.stderr = open(os.devnull, "w", encoding="utf-8")
        if not self._auto:
            _cli_attr("_scan_soon")(self.session_env())
        if not self._resuming:
            self._note_session_bot(run_id)

    def _note_session_bot(self, run_id):
        from . import notify
        if not self._state_root or not notify.origin_from_env(self.env):
            return
        sub = _cli_attr("subprocess")
        timeout_exc = getattr(sub, "TimeoutExpired", subprocess.TimeoutExpired)
        try:
            argv = [_cli_attr("_resolve_local_orca_cmd")(None, self.env), "bot", "list", "--json"]
            proc = sub.run(argv, capture_output=True, timeout=5, env=dict(self.env), check=False)
            if proc.returncode != 0:
                return
            parsed = json.loads(proc.stdout)
        except (OSError, ValueError, TypeError, RuntimeError, timeout_exc):
            return
        if not isinstance(parsed, dict) or parsed.get("ok") is False or parsed.get("error"):
            return
        result = parsed.get("result")
        bots = result.get("bots") if isinstance(result, dict) else None
        if not isinstance(bots, list):
            return
        bot_id = next((row.get("id") for row in bots if isinstance(row, dict) and row.get("self") is True), None)
        if not notify._valid_bot_id(bot_id):
            return
        run_dir = Path(self._state_root) / "entry" / run_id
        try:
            notify._atomic_write(run_dir / notify.SESSION_BOT_FILENAME, json.dumps({"bot": bot_id}, sort_keys=True) + "\n")
        except OSError:
            return

    def announce_state_dir(self, state_dir):
        from . import host_reservations
        def register(timeout):
            host_reservations.register_state_dir(state_dir, config_dir=_cli_attr("resolve_config_dir")(), lock_timeout_s=timeout)

        self._observe_peer_registry(register, announcing=True)

    def peer_state_dirs(self, *, timeout=None):
        from . import host_reservations
        def read(timeout):
            cfg_dir = host_reservations._resolve_validated_config_dir(_cli_attr("resolve_config_dir")(), create=False)
            if not cfg_dir.exists():
                return []
            with host_reservations._host_lock(cfg_dir, timeout):
                doc = host_reservations._read_registry_locked(cfg_dir)
                return list(doc["state_dirs"])

        return self._observe_peer_registry(read) if timeout is None else read(timeout)

    def read_state_dirs(self):
        """Read the registry without its lock: the file is always replaced as a whole."""
        from . import host_reservations
        cfg_dir = host_reservations._resolve_validated_config_dir(_cli_attr("resolve_config_dir")(), create=False)
        return host_reservations._read_registry_locked(cfg_dir)["state_dirs"]

    def default_entry_dir(self):
        return Path(_cli_attr("_state_dir")()).resolve() / "entry"

    def _bind(self, journal):
        self._run, self._repo, self._checkout = (
            journal.get("run") or self._run,
            journal.get("repo") or self._repo,
            journal.get("checkout") or self._checkout,
        )

    def _check_launch_config(self):
        from . import engine_checkout, entry
        if not self._config_checked:
            try:
                engine_checkout.check_launch_config(config_dir=_cli_attr("resolve_config_dir")(), environ=self.env)
            except engine_checkout.EngineCheckoutRefused as exc:
                raise entry.PhaseRefused(exc.reason) from exc
            self._config_checked = True

    def _resolve_pointer_commit(self, resume_cmd=""):
        from . import engine_checkout, entry
        cfg_dir = _cli_attr("resolve_config_dir")()
        try:
            droot = engine_checkout.deploy_root(cfg_dir, self.env)
            if droot is None:
                raise engine_checkout.EngineCheckoutRefused(
                    "engine_deploy_root_unset",
                    "deploy root is unset; set WORKRO_DEPLOY_ROOT or deploy.json deploy_root",
                )
            pointer = engine_checkout.read_pointer(droot)
            if pointer is None:
                raise engine_checkout.EngineCheckoutRefused("engine_pointer_missing", "last-deployed pointer is missing")
        except engine_checkout.EngineStartRefused as exc:
            print(f"engine_checkout: {exc.reason}: {exc.detail}", file=sys.stderr)
            raise entry.PhaseRefused(exc.reason, resume_cmd) from exc
        return pointer

    def _wave_engine_json_commit(self, journal, resume_cmd=""):
        from . import engine_pin, entry
        # Only the batch record pins an old go journal. Individual children can
        # already have PRs in the ledger even when the batch has no record.
        batch_dir = Path(journal["state_dir"]) / "runs" / entry._wave_batch_id(journal)
        try:
            record = engine_pin.read_record(batch_dir)
        except engine_pin.EngineStartRefused as exc:
            print(f"engine_checkout: {exc.reason}: {exc.detail}", file=sys.stderr)
            raise entry.PhaseRefused(exc.reason, resume_cmd) from exc
        return record.get("commit") if record else None

    def engine_commit(self, journal):
        self._bind(journal)
        return self._resolve_pointer_commit(self.resume_command(journal))

    def _prepare_launch(self, *, commit=None, allow_create=True, resume_cmd="", refresh=False):
        from . import engine_checkout, entry
        if not refresh and self._launch is not None and commit is not None and self._launch[0].commit == commit:
            return self._launch
        cfg_dir = _cli_attr("resolve_config_dir")()
        try:
            info = engine_checkout.prepare_engine_checkout(
                config_dir=cfg_dir, environ=self.env, commit=commit, allow_create=allow_create,
            )
            launch_env = engine_checkout.build_launch_env(info, self.env | self.launch_session)
        except engine_checkout.EngineCheckoutRefused as exc:
            print(f"engine_checkout: {exc.reason}: {exc.detail}", file=sys.stderr)
            raise entry.PhaseRefused(exc.reason, resume_cmd) from exc
        launch_env.update(WORKRO_CONFIG_DIR=str(cfg_dir), PYTHONDONTWRITEBYTECODE="1")
        launch_env.setdefault("WORKRO_DEPLOY_ROOT", str(info.deploy_root))
        self._launch, self._config_checked, self._wave_commit = (info, launch_env), True, info.commit
        return self._launch

    def prepare_engine(self, run_dir, journal, *, phase):
        self._bind(journal)
        resume_cmd = self.resume_command(journal)
        recorded = journal.get("engine_commit") or ""
        if recorded:
            info, _ = self._prepare_launch(
                commit=recorded, allow_create=not journal.get("engine_prepared"), resume_cmd=resume_cmd, refresh=True,
            )
            return info.commit, True
        if phase == "drive":
            existing = self._wave_engine_json_commit(journal, resume_cmd)
            if existing is not None:
                info, _ = self._prepare_launch(commit=existing, allow_create=False, resume_cmd=resume_cmd, refresh=True)
                return info.commit, True
        pointer = self._resolve_pointer_commit(resume_cmd)
        info, _ = self._prepare_launch(commit=pointer, allow_create=True, resume_cmd=resume_cmd, refresh=True)
        return info.commit, True

    def _handoff(self, run_dir, journal, *, deps):
        from . import entry_handoff
        self._bind(journal)
        if entry_handoff._ready(self.env):
            commit = journal.get("engine_commit") or None
            resume_cmd = self.resume_command(journal) if commit else ""
            info, _ = self._prepare_launch(
                commit=commit, allow_create=not journal.get("engine_prepared"), resume_cmd=resume_cmd, refresh=True,
            )
            res = entry_handoff.run(run_dir, journal, deps=deps)
            if res["status"] == "done" and (journal.get("engine_commit") != info.commit or not journal.get("engine_prepared")):
                res["updates"] = {**res["updates"], "engine_commit": info.commit, "engine_prepared": True}
            return res
        self._check_launch_config()
        return entry_handoff.run(run_dir, journal, deps=deps)

    def _ship(self, run_dir, journal, *, deps):
        from . import entry_ship
        if not self._auto:
            _cli_attr("_scan_soon")(self.session_env())
        self._bind(journal)
        return entry_ship.run(run_dir, journal, deps=deps)

    def lock(self, run_dir):
        self._run = Path(run_dir).name
        return _cli_attr("_GoRunLock")(Path(run_dir), create=not self._resuming)

    def part_lock(self, run_dir):
        return _cli_attr("_GoRunLock")(run_dir, create=True)

    def scan(self):
        _cli_attr("_scan_soon")(self.session_env())

    def start_part(self, run_dir):
        from . import entry_sweep
        return entry_sweep.spawn(run_dir, _cli_attr("_workro_bin")(), self.session_env(), "--part")

    def origin(self):
        from . import notify
        return notify.origin_from_env(self.env)

    def checkout(self, repo):
        from . import dispatch as workro_dispatch, entry
        try:
            path = workro_dispatch.exec_local.load_local_exec_config(config_dir=_cli_attr("resolve_config_dir")()).repos.get(repo)
        except workro_dispatch.exec_local.ExecLocalError as exc:
            raise entry.PhaseRefused(exc.code) from exc
        if not path or not os.path.isdir(path):
            raise entry.PhaseRefused("missing_repo_checkout")
        self._check_launch_config()
        self._checkout = os.path.realpath(path)
        return self._checkout

    @property
    def agent(self):
        from . import dispatch as workro_dispatch
        try:
            agents = workro_dispatch.exec_local.load_local_exec_config(config_dir=_cli_attr("resolve_config_dir")()).agents
        except workro_dispatch.exec_local.ExecLocalError:
            agents = {}
        return agents.get("claude") or next(iter(agents.values()), "claude")

    def run(self, argv):
        cmd = [(_cli_attr("_resolve_local_orca_cmd")(None, self.env) if i == 0 and a == "orca" else a) for i, a in enumerate(argv)]
        if self._runner is not None:
            return self._runner(cmd, cwd=None, env=self.env, timeout=60)
        return _cli_attr("subprocess").run(cmd, capture_output=True, text=True, check=False, env=self.env, timeout=60)

    def _prefix(self):
        return [_cli_attr("_workro_bin")(), "--state-dir", self._state_root]

    def resume_command(self, journal=None):
        run_id = journal["run"] if isinstance(journal, dict) and journal.get("run") else self._run
        return shlex.join([*self._prefix(), "go", "--resume", run_id])

    def go_command(self, repo, risk):
        return shlex.join([*self._prefix(), "go", "<requirement>", "--repo", repo, "--risk", risk])

    def manual_command(self, phase, journal):
        return self.go_command(journal["repo"], journal["risk"]) if phase == "go" else self.resume_command(journal)

    @staticmethod
    def _parse_ls_remote_default_branch(stdout, is_valid_branch):
        symref_branch = None
        has_head_sha = False
        for raw_line in (stdout or "").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split("\t", 1)
            if len(parts) != 2 or parts[1] != "HEAD":
                continue
            left = parts[0]
            if left.startswith("ref: refs/heads/"):
                candidate = left[len("ref: refs/heads/"):]
                if is_valid_branch(candidate):
                    symref_branch = candidate
            elif len(left) in (40, 64) and all(c in "0123456789abcdef" for c in left.lower()):
                has_head_sha = True
        return symref_branch if symref_branch and has_head_sha else None

    def _detect_default_branch(self, repo_path, remote, cred_args, fetch_env, scratch, run_g, is_valid_branch):
        lsr = run_g([*cred_args, "ls-remote", "--symref", "--", remote, "HEAD"], cwd=scratch, env=fetch_env, t=15)
        if lsr.returncode == 0:
            detected = self._parse_ls_remote_default_branch(lsr.stdout, is_valid_branch)
            if detected is not None:
                return detected
        sym = run_g(["-C", repo_path, "symbolic-ref", "-q", "refs/remotes/origin/HEAD"], t=15)
        if sym.returncode == 0:
            raw_ref = sym.stdout.strip()
            prefix = "refs/remotes/origin/"
            if raw_ref.startswith(prefix):
                candidate = raw_ref[len(prefix):]
                if is_valid_branch(candidate):
                    return candidate
        return "main"

    def _base_sha_try(self, cfg, repo_path, remote, push_url, resume):
        from . import delivery, entry, plan_check as workro_plan_check
        sub = _cli_attr("subprocess")
        try_failed = _cli_attr("_GoBaseShaTryFailed")
        git, local_env = [cfg.git_cmd, "-c", "protocol.ext.allow=never", "-c", f"core.hooksPath={os.devnull}"], delivery.accept._clean_git_env()
        run_g = lambda args, *, cwd=None, env=local_env, t=60: sub.run([*git, *args], cwd=cwd, env=env, capture_output=True, text=True, check=False, timeout=t)
        with tempfile.TemporaryDirectory(prefix="workro-go-base-") as tmp:
            scratch = os.path.realpath(tmp)
            cred_args, fetch_env, cred_err = workro_plan_check.git_remote_opts(push_url, cfg.push_credential, {}, scratch, (repo_path, scratch)) if push_url else ([], local_env, None)
            if cred_err:
                raise entry.PhaseRefused("base_sha_unavailable", resume)
            r = run_g(["init", "-q", "--bare"], cwd=scratch, t=15)
            if r.returncode != 0:
                raise try_failed()
            branch = self._detect_default_branch(
                repo_path, remote, cred_args, fetch_env, scratch, run_g, delivery.accept._is_valid_branch_name,
            )
            ref = f"refs/heads/{branch}"
            r = run_g([*cred_args, "fetch", "-q", "--no-tags", "--no-recurse-submodules", "--no-auto-maintenance", "--", remote, f"+{ref}:{ref}"], cwd=scratch, env=fetch_env)
            if r.returncode != 0:
                raise try_failed()
            r = run_g(["-C", scratch, "rev-parse", "--verify", f"{ref}^{{commit}}"], t=15)
            sha = r.stdout.strip().lower() if r.returncode == 0 else ""
            if len(sha) != 40 or any(c not in "0123456789abcdef" for c in sha):
                raise try_failed()
            imp = run_g(["-C", repo_path, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "--no-auto-maintenance", "--", scratch, ref])
            if imp.returncode != 0 or run_g(["-C", repo_path, "cat-file", "-e", f"{sha}^{{commit}}"], t=15).returncode != 0:
                raise try_failed()
        return sha, branch

    def _entry_run_dir(self, journal=None):
        run_id = (journal.get("run") if isinstance(journal, dict) else None) or getattr(self, "_run", "")
        state_root = getattr(self, "_state_root", "")
        if state_root and isinstance(run_id, str) and run_id and Path(run_id).name == run_id and run_id not in (".", ".."):
            candidate = Path(state_root) / "entry" / run_id
            if journal is None or candidate.is_dir():
                return candidate
        if isinstance(journal, dict) and isinstance(journal.get("state_dir"), str) and journal["state_dir"]:
            return Path(journal["state_dir"]).parent
        return None

    def _record_base_branch(self, repo, sha, branch):
        from . import delivery, entry
        if not isinstance(branch, str) or not delivery.accept._is_valid_branch_name(branch):
            return
        cache = getattr(self, "_base_branches", None)
        if cache is None:
            cache = self._base_branches = {}
        cache[(repo, sha)] = branch
        run_dir = self._entry_run_dir()
        if run_dir is not None and not run_dir.is_symlink() and run_dir.is_dir():
            path = run_dir / "entry-base-branch.json"
            if not path.is_symlink():
                try:
                    entry._write_json(path, {"repo": repo, "base_sha": sha, "base_branch": branch})
                except OSError:
                    pass

    def _drive_base_branch(self, journal):
        from . import delivery
        is_valid = delivery.accept._is_valid_branch_name
        repo = journal.get("repo")
        base_sha = journal.get("base_sha")
        cache = getattr(self, "_base_branches", None)
        if isinstance(cache, dict):
            cached = cache.get((repo, base_sha))
            if isinstance(cached, str) and is_valid(cached):
                return cached
        run_dir = self._entry_run_dir(journal)
        if run_dir is not None and not run_dir.is_symlink() and run_dir.is_dir():
            path = run_dir / "entry-base-branch.json"
            try:
                if not path.is_symlink() and path.is_file():
                    doc = json.loads(path.read_text(encoding="utf-8"))
                    if (
                        isinstance(doc, dict)
                        and doc.get("repo") == repo
                        and doc.get("base_sha") == base_sha
                        and isinstance(doc.get("base_branch"), str)
                        and is_valid(doc["base_branch"])
                    ):
                        return doc["base_branch"]
            except (OSError, ValueError):
                pass
        explicit = journal.get("base_branch")
        if isinstance(explicit, str) and is_valid(explicit):
            return explicit
        return None

    def base_sha(self, repo):
        from . import delivery, dispatch as workro_dispatch, entry, plan_check as workro_plan_check
        sub = _cli_attr("subprocess")
        timeout_exc = getattr(sub, "TimeoutExpired", subprocess.TimeoutExpired)
        try_failed = _cli_attr("_GoBaseShaTryFailed")
        tries = _cli_attr("_GO_BASE_FETCH_TRIES")
        pauses = _cli_attr("_GO_BASE_FETCH_PAUSES_S")
        resume = self.resume_command()
        try:
            cfg = workro_dispatch.exec_local.load_local_exec_config(config_dir=_cli_attr("resolve_config_dir")())
            repo_path = self._checkout or cfg.repos.get(repo)
            if not repo_path or not os.path.isdir(repo_path):
                raise entry.PhaseRefused("missing_repo_checkout", resume)
            git, local_env = [cfg.git_cmd, "-c", "protocol.ext.allow=never", "-c", f"core.hooksPath={os.devnull}"], delivery.accept._clean_git_env()
            run_g = lambda args, *, cwd=None, env=local_env, t=60: sub.run([*git, *args], cwd=cwd, env=env, capture_output=True, text=True, check=False, timeout=t)
            push_url = cfg.repo_push_urls.get(repo)
            remote = push_url
            if not remote:
                got = run_g(["-C", repo_path, "remote", "get-url", "origin"], t=15)
                remote = got.stdout.strip() if got.returncode == 0 else ""
                if remote and not os.path.isabs(remote) and os.path.exists(os.path.join(repo_path, remote)):
                    remote = os.path.realpath(os.path.join(repo_path, remote))
            if not remote:
                raise entry.PhaseRefused("base_sha_unavailable", resume)
            if push_url:
                with tempfile.TemporaryDirectory(prefix="workro-go-base-cred-") as cred_tmp:
                    cred_scratch = os.path.realpath(cred_tmp)
                    _, _, cred_err = workro_plan_check.git_remote_opts(push_url, cfg.push_credential, {}, cred_scratch, (repo_path, cred_scratch))
                    if cred_err:
                        raise entry.PhaseRefused("base_sha_unavailable", resume)
            last_exc = None
            for attempt in range(1, tries + 1):
                try:
                    sha, branch = self._base_sha_try(cfg, repo_path, remote, push_url, resume)
                    self._record_base_branch(repo, sha, branch)
                    return sha
                except entry.PhaseRefused:
                    raise
                except (try_failed, timeout_exc, OSError) as exc:
                    last_exc = exc
                print(f"workro go: base_sha fetch try {attempt} failed", file=sys.stderr)
                if attempt < tries:
                    self.sleep(pauses[attempt - 1])
            raise entry.PhaseRefused("base_sha_unavailable", resume) from last_exc
        except workro_dispatch.exec_local.ExecLocalError as exc:
            raise entry.PhaseRefused(exc.code, resume) from exc
        except (OSError, timeout_exc) as exc:
            raise entry.PhaseRefused("base_sha_unavailable", resume) from exc

    def base_contains(self, repo, base_sha, commits):
        from . import delivery, dispatch as workro_dispatch, entry
        sub = _cli_attr("subprocess")
        timeout_exc = getattr(sub, "TimeoutExpired", subprocess.TimeoutExpired)
        valid = lambda sha: isinstance(sha, str) and len(sha) in (40, 64) and all(c in "0123456789abcdef" for c in sha)
        if not valid(base_sha) or any(not valid(c) for c in commits):
            return False
        try:
            cfg = workro_dispatch.exec_local.load_local_exec_config(config_dir=_cli_attr("resolve_config_dir")())
            repo_path = self._checkout or cfg.repos.get(repo)
            if not repo_path or not os.path.isdir(repo_path):
                raise entry.PhaseRefused("missing_repo_checkout", self.resume_command())
            git = [cfg.git_cmd, "-c", "protocol.ext.allow=never", "-c", f"core.hooksPath={os.devnull}"]
            local_env = delivery.accept._clean_git_env()
            for commit in commits:
                r = sub.run(
                    [*git, "-C", repo_path, "merge-base", "--is-ancestor", commit, base_sha],
                    env=local_env, capture_output=True, text=True, check=False, timeout=15,
                )
                if r.returncode != 0:
                    return False
            return True
        except workro_dispatch.exec_local.ExecLocalError as exc:
            raise entry.PhaseRefused(exc.code, self.resume_command()) from exc
        except (OSError, timeout_exc) as exc:
            raise entry.PhaseRefused("base_sha_unavailable", self.resume_command()) from exc

    def _read_specs(self, plan_dir, names):
        from . import entry
        return entry._read_specs(plan_dir, names)

    def split(self, goal_path, repo, checkout, base_sha, plan_dir, risk):
        from . import entry, intake_split, split_worker
        load_json = _cli_attr("_load_json")
        plan_dir, run_dir = Path(plan_dir), Path(goal_path).parent
        marker = plan_dir / intake_split.PLAN_MARKER
        manifest = run_dir / "entry-plan.json"
        retry = self.resume_command()
        order = None
        self.split_via = "model"
        try:
            # Once a model was asked, even a task named order belongs to its plan.
            if not os.path.lexists(manifest) and not os.path.lexists(run_dir / "split-workers"):
                goal = Path(goal_path).read_bytes()
                order = intake_split.parse_order(goal, repo_id=repo, risk=risk)
                if order is not None or (any(plan_dir.iterdir()) and intake_split.was_sizeless_order(goal, repo_id=repo, risk=risk)):
                    if intake_split.order_marker_readable(plan_dir):
                        self.split_via = "passed_through"
                    else:
                        intake_split.discard_order_files(plan_dir)
                if order is not None:
                    self.split_via = "passed_through"
            if marker.exists():  # Completion records from earlier runs list specs in execution order.
                doc = load_json(marker)
                if doc["base_sha"] != base_sha:
                    raise ValueError("wrong plan base")
                return self._read_specs(plan_dir, doc["specs"])
            previous = load_json(manifest) if manifest.exists() else {}
            if "refusal" in previous:
                raise entry.PhaseRefused(previous["refusal"], self.go_command(repo, risk))
            if any(plan_dir.iterdir()):
                ids = previous.get("tasks")
                if ids is None:  # An earlier version may have stopped before publishing its marker.
                    worker, = (run_dir / "split-workers").glob("*/state.json")
                    state = split_worker._load_state(worker.parent)
                    if state["status"] != "finished":
                        raise ValueError("no finished reply")
                    reply = split_worker._read_reply(worker.parent, Path(state["reply_path"]))
                    ids = [t["id"] for t in intake_split.parse_plan_reply(reply)["tasks"]]
                specs = self._read_specs(plan_dir, [f"{task}.json" for task in ids])
                by_id = {spec["id"]: spec for spec in specs}
                from . import plan_check as workro_plan_check
                return [by_id[task] for wave in workro_plan_check.group_waves(specs) for task in wave]
        except (OSError, ValueError, KeyError, TypeError, intake_split.SplitRefused) as exc:
            raise entry.PhaseRefused("plan_dir_incomplete", retry) from exc

        def _record_manifest(reply):
            tasks = intake_split.parse_plan_reply(reply)["tasks"]
            entry._write_json(manifest, {"tasks": [t.get("id") for t in tasks if isinstance(t, dict)]})

        def reply_source(*args):
            reply = source(*args)
            _record_manifest(reply)
            return reply

        def _recover_existing(brief, node):
            recover = getattr(source, "recover_existing", None)
            if not callable(recover):
                return False, None
            recovered, reply = recover(brief, node)
            if recovered:
                _record_manifest(reply)
                return True, reply
            return False, None

        reply_source.recover_existing = _recover_existing

        _, launch_env = self._prepare_launch(
            commit=self._wave_commit, allow_create=self._wave_commit is None, resume_cmd=retry,
        )
        try:
            with _cli_attr("_with_env")(launch_env):
                if order is not None:
                    paths = intake_split.publish_order(order, checkout, base_sha, plan_dir, repo_id=repo)
                    if paths is not None:
                        return self._read_specs(plan_dir, [p.name for p in paths])
                    self.split_via = "model"
                route_fn = self._split_route_fn or _cli_attr("_split_route_fn")(self._runner, self._gateway_runner)
                source = self._split_reply_source or _cli_attr("_split_worker_source")(run_dir, base_sha, self._runner, go_run=True)
                paths = intake_split.split_goal(
                    goal_path, checkout, base_sha, plan_dir, route_fn=route_fn,
                    reply_source=reply_source, risk=risk, repo_id=repo,
                )
        except intake_split.SplitRefused as exc:
            print(intake_split.render_refusal(exc)[0], file=sys.stderr)
            if exc.kind in _cli_attr("_PARSED_SPLIT_REFUSALS") or exc.message.startswith("plan_check:"):
                entry._write_json(manifest, {"refusal": exc.kind})
                raise entry.PhaseRefused(exc.kind, self.go_command(repo, risk)) from exc
            raise entry.PhaseRefused(exc.kind, retry) from exc
        return self._read_specs(plan_dir, [p.name for p in paths])

    def _children_from_ledger(self, run, specs, journal):
        ledger_cls = _cli_attr("Ledger")
        by_spec = {c.get("spec"): c for c in journal.get("children", ()) if isinstance(c, dict) and c.get("spec")}
        events_by_dir, children = {}, []
        for index, spec_path in enumerate(specs, 1):
            child_state_dir = (by_spec.get(spec_path) or {}).get("engine_state_dir") or journal["state_dir"]
            if child_state_dir not in events_by_dir:
                events_by_dir[child_state_dir] = ledger_cls(child_state_dir).read_events()
            events = events_by_dir[child_state_dir]
            child_run, impl_id = f"{run}-{index}", f"{run}-{index}-impl"
            pr_ev = next((ev for ev in reversed(events) if ev.get("type") == "pr_opened" and ev.get("node") == impl_id and ev.get("status") == "opened"
                          and ev.get("repo") == journal["repo"] and type(ev.get("pr_number")) is int and ev["pr_number"] > 0 and isinstance(ev.get("sha"), str) and ev["sha"]), None)
            subs = [ev for ev in events if ev.get("type") == "submit" and ev.get("node") == impl_id and ev.get("status") == "submitted"]
            base_sha = subs[0].get("sha") if subs else None
            if pr_ev is None or not isinstance(base_sha, str) or not base_sha:
                return None
            risk = subs[-1].get("risk") or subs[0].get("risk") or pr_ev.get("risk") or journal["risk"]
            try:
                task_id = json.loads(Path(spec_path).read_text(encoding="utf-8")).get("id") or Path(spec_path).stem
            except (OSError, ValueError):
                task_id = Path(spec_path).stem
            children.append(dict(task=task_id, child_run=child_run, spec=spec_path, pr=pr_ev["pr_number"], head=pr_ev["sha"], base_sha=base_sha, risk=risk, engine_state_dir=child_state_dir))
        return children

    def drive(self, run, specs, journal):
        from . import entry, intake_split
        self._bind(journal)
        if (existing := self._children_from_ledger(run, specs, journal)) is not None:
            return existing
        cfg_dir = _cli_attr("resolve_config_dir")()
        commit = journal.get("engine_commit") or None
        info, launch_env = self._prepare_launch(
            commit=commit, allow_create=not journal.get("engine_prepared"), resume_cmd=self.resume_command(journal),
        )
        try:
            data_level, _ = intake_split._derive_split_data_level(journal["repo"])
        except intake_split.SplitRefused as exc:
            raise entry.PhaseRefused(exc.kind, self.resume_command(journal)) from exc
        base_branch = self._drive_base_branch(journal)
        timeout_s = _cli_attr("DRIVE_TIMEOUT_SECONDS")
        cmd = [
            sys.executable, "-B", str(info.checkout / "bin" / "workro-run"), "--repo", journal["repo"],
            "--run-id", run, "--state-dir", journal["state_dir"], "--base-sha", journal["base_sha"],
            *(("--base-branch", base_branch) if base_branch and base_branch != "main" else ()),
            "--risk", journal["risk"], "--data-level", data_level, "--config-dir", str(cfg_dir),
            "--engine-pin", info.commit, "--timeout", str(timeout_s), "--no-auto-merge",
        ]
        for spec_path in specs:
            cmd.extend(["--task-spec", spec_path])
        drive_env = dict(
            launch_env, WORKRO_CI_OBSERVE="once",
            WORKRO_KNOWN_STOP="" if self.known_stop is None else str(self.known_stop),
        )
        if "WORKRO_EARLY_PR" in self.env:
            drive_env["WORKRO_EARLY_PR"] = self.env["WORKRO_EARLY_PR"]
        proc = _cli_attr("subprocess").run(cmd, cwd=str(info.checkout), env=drive_env, capture_output=True, text=True, check=False)
        children = self._children_from_ledger(run, specs, journal)
        if proc.stderr:
            sys.stderr.write(proc.stderr if proc.stderr.endswith("\n") else proc.stderr + "\n")
        if children is None:
            raise entry.PhaseRefused(
                _cli_attr("_drive_failure_reason")(proc.stderr, proc.returncode, timeout_s=timeout_s),
                self.resume_command(journal),
            )
        return children

    def pull(self, repo, pr):
        from . import entry, ship
        try:
            return ship.Hosted(repo).api(f"pulls/{pr}", reason="pr_unverified")
        except ship.Refused as exc:
            raise entry.PhaseRefused(str(exc), self.resume_command()) from exc

    def landing(self, repo, head):
        from . import entry, ship
        engine = self._checkout or os.environ.get("WORKRO_OPS_ENGINE", str(ship.ROOT))
        try:
            return ship.find_landing(ship.Hosted(repo), engine, head)
        except ship.Refused as exc:
            raise entry.PhaseRefused(str(exc), self.resume_command()) from exc

    def close_landed(self, repo, pr, head, batch):
        from . import entry_ship, ship
        entry_ship.close_landed(ship.Hosted(repo), pr, head, batch)

    def request_signature(self, repo, pr, head, risk):
        from . import ship, signature_request
        reply = signature_request.request_signature(repo, pr, head, risk, ship.Hosted(repo))
        if self.on_wait and reply.get("state") == "awaiting_signature":
            self.on_wait("awaiting_signature", pr)
        return reply

    def ship(self, argv):
        from . import ship
        if self.before_phase:
            self.before_phase()
        buf, extra = io.StringIO(), []
        if "--engine" not in argv and self._checkout:
            extra.extend(["--engine", self._checkout])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(buf):
            try:
                rc = ship.main([*argv, *extra])
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
        return rc, buf.getvalue()

    def deploy(self, repo, commit, record):
        deploy_hosts_mod = _cli_attr("_lazy_attr")("deploy_hosts")
        if self.before_phase:
            self.before_phase()
        try:
            hosts = deploy_hosts_mod.configured_hosts()
        except (OSError, ValueError, RecursionError):
            return "invalid_hosts"
        answer = deploy_hosts_mod.deploy_hosts(repo, commit, hosts, deploy_hosts_mod._run_bounded, record)
        if answer == "ok":
            try:
                self.base_sha(repo)
            except Exception as exc:
                print(getattr(exc, "reason", type(exc).__name__), file=sys.stderr)
        return answer

    def deploy_command(self, commit):
        from . import engine_checkout, entry
        root = engine_checkout.deploy_root(_cli_attr("resolve_config_dir")(), self.env)
        if root is None:
            raise entry.PhaseRefused("engine_deploy_root_unset", self.resume_command())
        return shlex.join([str(root / "scripts/deploy-host.sh"), "deploy", commit])

    def notify(self, run_dir, fields, origin, message_type):
        from . import entry_parts, notify
        if self.notified_wait and fields["state"] == "waiting" and fields["reason"] == self.notified_wait:
            return
        # A scan sends what the split order has not told for a while, even if that one still works.
        if not self.sweeping and entry_parts.hold_report(Path(run_dir), fields, origin):
            return "failed"
        env = self.session_env()
        if not env.get("ORCA_CLI_COMMAND") and (orca_cmd := _cli_attr("_resolve_local_orca_cmd")(None, env)) != "orca":
            env["ORCA_CLI_COMMAND"] = orca_cmd
        # Every message of a run ends a wait of its starter, and a status message wakes nobody.
        return notify.notify(
            run_dir, fields, origin, "handoff", env=env,
            same_session_to_stderr=self.sweeping,
            resumed_by_sweep=self.detached or bool(self.launch_session),
            timeout_s=5 if self.sweeping else notify.DEFAULT_TIMEOUT_S,
        )


def _go_journal(state_root, run_id):
    if not state_root or not run_id or Path(run_id).name != run_id or run_id == "..":
        return {}
    path = Path(state_root) / "entry" / run_id / "journal.json"
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        journal = json.loads(path.read_text(encoding="utf-8"))
        return journal if isinstance(journal, dict) else {}
    except (OSError, ValueError):
        return {}


def _go_deferred(state_root, run_id):
    deferred = _cli_attr("_go_journal")(state_root, run_id).get("deferred")
    return list(deferred) if isinstance(deferred, list) else []


_SCAN_LIMIT_S = 120
SCAN_LOCK_FILENAME = "go-scan.lock"


def _scan_soon(env):
    """Start a detached scan of all repos. A caller without a session or a registry starts none."""
    from . import entry_sweep, host_reservations
    try:
        orca_env = _cli_attr("ORCA_SESSION_ENV")
        if (any(not str(env.get(name) or "").strip() for name in orca_env)
                or not host_reservations.registry_path(_cli_attr("resolve_config_dir")(env=env)).exists()):
            return
        sub = _cli_attr("subprocess")
        devnull = getattr(sub, "DEVNULL", subprocess.DEVNULL)
        sub.Popen(
            [_cli_attr("_workro_bin")(), "go", "--sweep", "--detached"],
            env=entry_sweep.child_env(env),
            stdin=devnull, stdout=devnull, stderr=devnull, start_new_session=True,
        )
    except Exception:
        pass  # The next event or the scheduled scan sees the same state.


@contextlib.contextmanager
def _scan_lock():
    """Yield True if this is the only scan. The kernel frees the lock of a killed scan."""
    cfg_dir = _cli_attr("resolve_config_dir")()
    if not os.path.lexists(cfg_dir):
        os.makedirs(cfg_dir, mode=0o700, exist_ok=True)
    fd = os.open(
        cfg_dir / _cli_attr("SCAN_LOCK_FILENAME"),
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("the scan lock is not a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def _end_scan(signum, frame):
    raise SystemExit(f"workro go: sweep ended after {_cli_attr('_SCAN_LIMIT_S')} seconds")


def _has_default_entry_runs(default_entry):
    try:
        if os.path.islink(default_entry) or not os.path.isdir(default_entry):
            return False
        return any(p.is_dir() and not p.is_symlink() for p in default_entry.iterdir())
    except OSError:
        return False


def _run_sweep(args, deps):
    from . import entry_branches, entry_sweep, host_reservations
    emit = _cli_attr("_emit")
    cfg_dir = host_reservations._resolve_validated_config_dir(_cli_attr("resolve_config_dir")(), create=False)
    reg_path = host_reservations.registry_path(cfg_dir)
    reg_present = os.path.lexists(reg_path)
    if reg_present:
        try:
            reg_stat = os.lstat(reg_path)
        except OSError as exc:
            raise host_reservations.HostReservationError(
                f"cannot stat reservation registry: {exc}", code="registry_unreadable"
            ) from exc
        if stat.S_ISLNK(reg_stat.st_mode) or not stat.S_ISREG(reg_stat.st_mode):
            raise host_reservations.HostReservationError(
                "reservation registry must be a regular file", code="registry_unreadable"
            )
    peers_present = os.path.lexists(host_reservations.entry_peers_path(cfg_dir))
    if not reg_present and not peers_present and not _has_default_entry_runs(deps.default_entry_dir()):
        emit({})
        return 3 if args.check else 0
    if args.check:
        due = entry_sweep.check(deps)
        emit(due)
        return 0 if due else 3
    deps.sweeping, deps.detached = True, args.detached
    results = {}
    with _cli_attr("_scan_lock")() as alone:
        if alone:
            previous = signal.signal(signal.SIGALRM, _cli_attr("_end_scan"))
            signal.alarm(_cli_attr("_SCAN_LIMIT_S"))
            try:
                results = entry_sweep.sweep(args.repo, deps, _cli_attr("_workro_bin")(), _cli_attr("orca_session_env_error"))
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, previous)
    emit(results)
    if args.detached:
        # The scan lock is free and nobody waits for this process, so a slow deletion costs nothing.
        if sys.stdout is not None:
            sys.stdout.flush()
        entry_sweep.delete_scratch(deps)
        entry_branches.delete_branches(deps)
    return 0


def _run_go(args, split_reply_source, split_route_fn, runner, gateway_runner):
    # A run can take hours and a deploy can change the files under it: load all code before the first step.
    from . import delivery, entry, entry_bot_repo, entry_parts, entry_sweep
    _cli_attr("_load_command_modules")()
    deps = None
    state_root = None
    try:
        state_root = None if args.sweep else Path(args.state_dir or _cli_attr("_state_dir")()).resolve()
        deps = _cli_attr("_GoDeps")(args, state_root, split_reply_source, split_route_fn, runner, gateway_runner)
        if args.stop is not None:
            return _cli_attr("_emit_result")(*entry_sweep.stop(state_root, args.stop))
        if args.sweep:
            try:
                return _cli_attr("_run_sweep")(args, deps)
            except Exception as exc:
                print(f"workro go: sweep failed ({getattr(exc, 'code', type(exc).__name__)})", file=sys.stderr)
                _cli_attr("_emit")({"reason": "sweep_failed"})
                return 1
        if args.resume is not None:
            # Only split, drive and notifications borrow the sweeper's session.
            # Handoff must still see a caller outside the starter's session.
            if args.auto_resume is not None or args.part:
                deps.launch_session = {k: deps.env.pop(k) for k in _cli_attr("ORCA_SESSION_ENV") if k in deps.env}
            with _cli_attr("_with_env")({}, remove=deps.launch_session):
                result = entry.resume(args.resume, state_root=state_root, deps=deps, auto_repo=args.auto_resume, part=args.part)
        else:
            result = entry.start(args.requirement, args.repo, risk=args.risk, state_root=state_root, deps=deps)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        print(delivery.accept._redact_error_text(str(exc)), file=sys.stderr)
        result = entry._refused("handoff", "entry_state_unavailable")
    run_id = deps._run if deps else args.resume or ""
    # run.lock is free again. A refused automatic resume must not start the scan that would start it again.
    if deps and run_id and (args.auto_resume is None or result["status"] == "done"):
        _cli_attr("_scan_soon")(deps.session_env())
    journal = _cli_attr("_go_journal")(state_root, run_id)
    outcome = entry.outcome(journal, result)
    _cli_attr("_emit")({
        "run": run_id, **{k: result[k] for k in ("phase", "status", "reason", "next_command")},
        "deferred": _cli_attr("_go_deferred")(state_root, run_id),
        "prs": entry_bot_repo.pr_links(journal.get("repo"), entry_parts.children(journal)),
        **({"outcome": outcome} if outcome else {}),
    })
    return entry.exit_code(result)


_ORIG_EXPORTS = {
    "DRIVE_TIMEOUT_SECONDS": DRIVE_TIMEOUT_SECONDS,
    "Ledger": Ledger,
    "SCAN_LOCK_FILENAME": SCAN_LOCK_FILENAME,
    "_DefaultPollInterval": _DefaultPollInterval,
    "_GO_BASE_FETCH_PAUSES_S": _GO_BASE_FETCH_PAUSES_S,
    "_GO_BASE_FETCH_TRIES": _GO_BASE_FETCH_TRIES,
    "_GoBaseShaTryFailed": _GoBaseShaTryFailed,
    "_GoDeps": _GoDeps,
    "_GoRunLock": _GoRunLock,
    "_PARSED_SPLIT_REFUSALS": _PARSED_SPLIT_REFUSALS,
    "_SCAN_LIMIT_S": _SCAN_LIMIT_S,
    "_SLOT_CLEANUP_SUFFIX": _SLOT_CLEANUP_SUFFIX,
    "_drive_failure_reason": _drive_failure_reason,
    "_end_scan": _end_scan,
    "_format_timeout_limit": _format_timeout_limit,
    "_go_deferred": _go_deferred,
    "_go_journal": _go_journal,
    "_is_drive_timeout_reason": _is_drive_timeout_reason,
    "_run_go": _run_go,
    "_run_split": _run_split,
    "_run_sweep": _run_sweep,
    "_saved_go_revision": _saved_go_revision,
    "_scan_lock": _scan_lock,
    "_scan_soon": _scan_soon,
    "_split_route_fn": _split_route_fn,
    "_split_worker_source": _split_worker_source,
    "_with_env": _with_env,
    "_workro_bin": _workro_bin,
    "datetime": datetime,
    "resolve_config_dir": resolve_config_dir,
    "subprocess": subprocess,
    "time": time,
}
