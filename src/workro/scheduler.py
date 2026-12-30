"""Deterministic task-graph validation and durable ledger-backed scheduler."""

from .ledger import Ledger
from .scheduler_graph import *
from .scheduler_graph import _compute_ancestors, _resolve_claimed_and_model
from .scheduler_runtime import Scheduler as _LedgerScheduler


class Scheduler(_LedgerScheduler):
    """Ledger scheduler that also honours a dependency batch's declared order.

    Each handover node is built with empty hard_deps, so the batch's validated
    depends_on edges (run-metadata ``node_dependency_edges``) are applied here:
    they order overlap checks and readiness without changing the node dicts that
    delivery reads. Nodes the batch marked failed or skipped no longer own their
    files for overlap checks unless they still hold a live claim.
    """

    def __init__(self, nodes, ledger, **kwargs):
        declared, terminal, events = {}, frozenset(), None
        if isinstance(ledger, Ledger) and isinstance(nodes, (list, tuple)):
            from .plan_check import declared_node_order

            events = ledger.read_events()
            declared, terminal = declared_node_order(ledger.state_dir, events)
        ids = {node.get("id") for node in nodes if isinstance(node, dict)} if declared else set()
        in_graph = {
            child: tuple(parent for parent in parents if parent in ids and parent != child)
            for child, parents in declared.items() if child in ids
        }
        self._declared_deps = {child: parents for child, parents in in_graph.items() if parents}
        self._batch_terminal = terminal
        original = {}
        if self._declared_deps:
            ordered = []
            for node in nodes:
                extra = self._declared_deps.get(node.get("id")) if isinstance(node, dict) else None
                deps = node.get("hard_deps") if extra else None
                if extra and (deps is None or isinstance(deps, list)):
                    original[node["id"]] = deps
                    node = {**node, "hard_deps": [*(deps or ()), *(dep for dep in extra if dep not in (deps or ()))]}
                ordered.append(node)
            nodes = ordered
        self._init_events = events
        super().__init__(nodes, ledger, **kwargs)
        for nid, deps in original.items():
            if deps is None:
                self.nodes[nid].pop("hard_deps", None)
            else:
                self.nodes[nid]["hard_deps"] = list(deps)

    def _unowned(self, snapshot):
        unowned = _LedgerScheduler._unowned(snapshot)
        live = {nid for nid, st in snapshot["states"].items() if st["active"] and not st["done"]}
        return unowned | ((self._batch_terminal & snapshot["states"].keys()) - live)

    def _compute_ready_and_blocked(self, snap, actual_errors=None):
        ready, blocked = super()._compute_ready_and_blocked(snap, actual_errors)
        states = snap["states"]
        ready = [node for node in ready
                 if all(states[dep]["done"] for dep in self._declared_deps.get(node["id"], ()))]
        return ready, blocked
