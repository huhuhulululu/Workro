VERDICT: APPROVE
REVIEWED: f88abcfbcc8b72ce2d5c9bd413366b76423f77dd

Older version = dd941d35. No SERIOUS finding was confirmed; there are 7 MINOR findings and 1 note.
Each script takes a checkout as its first argument (default: this one) and exits 1 when it shows the wrong result.
All were run twice, by the agent that tried to refute the finding and by the main reviewer, on both versions.
They need Python 3.12 with pytest 8.4.2 and pytest-xdist 3.8.0. GitHub, Orca, signatures and hosts are fakes.

## Confirmed findings

1. MINOR - .github/workflows/ci.yml:115 (#698 in #700) - a failure that exists only on Python 3.12 no longer returns to the writer
   Path: (1) a remote writer with an early pull request changes a module that selects tests/test_s1b_go.py and adds a test that fails only on 3.12; (2) the 3.12 plan replaces the selection by 12 fixed targets, so both required checks are green; (3) review and signature follow; (4) the merge gate is red four times and the run ends for a person.
   Command: python review/f01_py312_selection.py
   Output: "changed test planned: False", "accepted=True"; "run ends with 'ship_refused: workro-ship: gate_failed' after 4 ship calls"
   New (older version: "changed test planned: True", "accepted=False reason=verify_failed").
   Why not SERIOUS: nothing wrong merges, the smaller selection is deliberate, and a failure only on 3.12 is rare. It does end in a run that needs a person.
   Repair: keep the test files that the pull request adds or changes next to the 12 fixed targets.

2. MINOR - .github/workflows/ci.yml:115 with src/workro/red_ci.py:66 (#698 against #693) - the first red costs a full CI rerun again
   Path: (1) the selection contains tests/test_s1b_go.py and a selected test outside the 12 targets fails, or cannot be loaded, on every version; (2) only 3.9 runs it; (3) red_ci wants the same name from two versions and requests a rerun; (4) only the second red returns to the writer. #693 promises the first red. This is likely in normal use, but costs only time.
   Command: PY39=<python3.9> PY312=<python3.12> python review/f02_first_red_agreement.py . fail
   Output: "py3.12 selected 12 targets, broken file NOT included"; "full CI reruns 1 (promised 0), then verify_failed"
   New (older version: 0 reruns for a failing test; the case of a file that cannot be loaded had 0 only between #693 and #700).
   Repair: let red_ci accept a first red from 3.9 alone when the 3.12 selection was reduced.

3. MINOR - src/workro/entry_ship.py:114 (#703) - a stop can leave a merge without its deployment
   Path: (1) an old run started by waves, with two signed pull requests in one wave, is resumed by hand; (2) a stop arrives while the first one merges; (3) the next turn ends with stop_requested before the deployment. docs/go.md:93 promises that such a run still deploys. A resume by hand repairs it; new split orders have one pull request for each part and are not affected.
   Command: python review/f03_stop_leaves_merge_undeployed.py
   Output: "two pull requests, stop during the first merge: refused stop_requested, merged [7], deployment of the merge of []"
   New (older version: "merged [7, 8], deployment of the merge of [8]").
   Repair: deploy a merge recorded in this process before the phase ends with stop_requested.

4. MINOR - src/workro/entry.py:302 (#697) - the outcome asks for a merge of pull requests that are not open
   Path: (1) a product order has two parts; (2) the pull request of one is closed or merged with another head, the other is merged as handed in; (3) the order takes its last look. Every note other than "landed" counts as an open pull request. The line of the part in the report names the true state.
   Command: python review/f04_outcome_text.py
   Output: "recorded note 'pull request closed'; outcome key: handed in, NOT merged: the bot of this repository must check and merge the open pull requests"
   New (older version: no outcome text).
   Repair: use this text only when a recorded note says that a pull request is open.

5. MINOR - src/workro/entry_sweep.py:678 (#705) - "go --sweep --check" says nothing to do although the scan has work
   Path: (1) a finished local worker keeps its seat after a failed release; (2) the person was already told; (3) the check ends with 3 and an empty result; (4) the scan on the same state starts a release. Nothing in the repository starts the scan only after this check.
   Command: python review/f05_check_misses_release.py
   Output: "check: exit 3 {}; the scan right after it started: [['release', 'review-1', '--verify-stopped']]"
   New (older version: the scan started nothing either).
   Repair: let check() and sweep() use one helper that names the seats to release.

6. MINOR - src/workro/ship.py:1561 (#703) - a stop just before ship reads the stop file is taken for an old one
   Path: (1) a run by hand looks for a stop and finds none; (2) the stop is written; (3) ship reads it as its own known stop; (4) the gate runs, the pull request merges and is deployed. The window was about 0.7 ms in the test setup; the script places the stop there on purpose.
   Command: python review/f07_stop_before_ship_reads.py
   Output: "stop before ship looks (gates started by then: [0]): done ok, merges 1, deploys 1"; control during the gate: "refused stop_requested, merges 0, deploys 0"
   Already in the older version, which ignored every stop in this phase; the promise is new.
   Repair: let the driver hand its own known stop to ship.

7. MINOR - src/workro/ship.py:1407 (#703) - a stop during the checks of merge-pr.sh does not stop the merge
   Path: (1) a run by hand passes the last look at the stop file; (2) scripts/ops/merge-pr.sh does its own checks; (3) the stop is written; (4) the script sends the merge request and the run deploys. docs/go.md:93 exempts only a stop that comes after the request. The length of this window with real answers was not measured. The merged change had passed every check and signature.
   Command: python review/f08_stop_inside_merge_script.py
   Output: "stop in script: run ends done ok; merge request sent: True, stop file at that time: present; deployments: 1"
   Already in the older version, as in 6.
   Repair: look for a new stop in the script directly before the merge request, or state this limit in docs/go.md.

Note - tests/test_ci_macos_scope.py:429 (#695) - the schedule test reads test names from the source, not from pytest, and misses 188 inherited cases of 5328. The gate itself is right. Command: python review/f06_schedule_test_ids.py. Repair: use the real collection, as the deleted test did.

## Proofs asked for

- Test division: 5310 cases before, 5328 now, the same on 3.9 and 3.12. 31 names vanished: 30 tested removed scripts (one goes on under a new name), 1 was replaced in #708. In a real run of the 8 parts the 5328 planned and the 5328 executed cases are equal, each once. In a pull request 3.12 runs less (finding 1); the merge gate runs all.
- Red parts: failing, skipped, not loadable, missing, repeated, foreign, cancelled and leak-red parts never ended green in small repositories with 3 parts. A crashed xdist worker hangs until the job limit, as before.
- Removals: no tracked file that stays names a removed script, and the entries that stay give the same output on both versions up to their early refusals.

## REFUTED

- Finding 1 as SERIOUS: refuted by its fresh agent for the reasons given there.
- 24 red cases in the local gate run: all pass as an ordinary user with rsync and a parent that reaps orphans; none is a defect.
- The early stop on a refused base ends orders that went through before: the older version refused the orders tried at acceptance.

## NOT LOOKED AT

- Real Orca, real cloud programs and real GitHub answers, artifacts and branch protection.
- A macOS machine: the 75 minute limit, the lock probe, the mount check. Hosted run times and the measured weights.
- An old and a new engine working at the same time, and most old state files: judged by reading only.
- Whether the sandboxes of local agents may write to the new folders for temporary files.
- Configuration of an operator outside the repository that may name a removed script.
