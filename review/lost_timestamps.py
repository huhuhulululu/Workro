"""usage: lost_timestamps.py <worktree> <all|none|accept|handover|submit> [test names...]

Makes an own copy of the given version, lets Ledger.append_many lose 'timestamp' on the chosen rows
(accept/review, handover/implement, submit/vm_accept), runs the tests and says whether they notice.
"""
import os, re, subprocess, sys, tempfile
tree, which, tests = os.path.abspath(sys.argv[1]), sys.argv[2], sys.argv[3:] or ["tests.test_w4_regate"]
PAIRS = {"accept": ("accept", "review"), "handover": ("handover", "implement"), "submit": ("submit", "vm_accept")}
pairs = list(PAIRS.values()) if which == "all" else [] if which == "none" else [PAIRS[which]]
ANCHOR = "        for ev in events:\n            validate_event(ev)\n            lines.append("
with tempfile.TemporaryDirectory() as tmp:
    wt, log = os.path.join(tmp, "wt"), os.path.join(tmp, "hits")
    subprocess.run(["git", "-C", tree, "worktree", "add", "-q", "--detach", wt, "HEAD"], check=True)
    try:
        path = os.path.join(wt, "src", "workro", "ledger.py")
        text = open(path, encoding="utf-8").read()
        assert text.count(ANCHOR) == 1
        lose = (f"        lost = [(e.get('type'), e.get('node_type')) in {pairs!r} and 'timestamp' in e for e in events]\n"
                "        events = [{k: v for k, v in e.items() if k != 'timestamp'} if x else e for e, x in zip(events, lost)]\n"
                f"        with open({log!r}, 'a') as hits: hits.write('x' * sum(lost))\n")
        open(path, "w", encoding="utf-8").write(text.replace(ANCHOR, lose + ANCHOR))
        run = subprocess.run([sys.executable, "-B", "-m", "unittest", *tests], cwd=wt, text=True,
                             capture_output=True, env=dict(os.environ, PYTHONPATH="src"))
        hits = os.path.getsize(log) if os.path.exists(log) else 0
        failed = sorted(set(re.findall(r"^(?:FAIL|ERROR): (\S+)", run.stderr, re.M)))
        errs = sorted(set(re.findall(r"^\w*Error: .{0,90}", run.stderr, re.M)))[:3]
        print(f"lost={which} rows={hits} tests={','.join(tests)}: {'NOTICED' if run.returncode else 'NOT NOTICED'} "
              f"({run.stderr.strip().splitlines()[-1]}) {failed[:12]} {errs}")
    finally:
        subprocess.run(["git", "-C", tree, "worktree", "remove", "--force", wt], check=False)
