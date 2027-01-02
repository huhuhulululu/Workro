"""CI failure red classification (Plan §3.2 rule 7, §14.2 case R3)."""

from collections.abc import Mapping
import re

VALID_RED_CLASSES = frozenset({"infra_red", "test_red"})

# Token-boundary patterns avoid substring false positives such as "snapshot",
# "adapter", "capture", "test_apt_parser", "my-apt-mock", "tests/apt.py", or "4040".
_APT_TOKEN_RE = re.compile(r"(?<![a-z0-9_-])apt(?:-get)?(?![a-z0-9_-]|\.[a-z0-9])")
_APT_GET_TOKEN_RE = re.compile(r"(?<![a-z0-9_-])apt-get(?![a-z0-9_-]|\.[a-z0-9])")
_APT_CMD_RE = re.compile(
    r"(?<![a-z0-9_-])apt(?:-get)?(?:\s+(?:-[otc]\s+\S+|--?[a-z0-9][a-z0-9_.:=-]*)){0,8}\s+"
    r"(?:update|install|upgrade|dist-upgrade|full-upgrade|build-dep)(?![a-z0-9_-])"
)
_APT_CMD_FAIL_RE = re.compile(
    r"(?<![a-z0-9_-])(?:404|fail(?:ed|ure)?|error|unable|could\s+not|timed\s+out|timeout|dpkg|exit[\s_]+code)(?![a-z0-9_-])"
    r"|(?:^|[\s\n])e:\s"
)
_APT_ERROR_SIGNAL_RE = re.compile(
    r"(?<![a-z0-9_-])(?:"
    r"404\s+not\s+found"
    r"|failed\s+to\s+fetch"
    r"|unable\s+to\s+(?:fetch|locate\s+package|correct\s+problems)"
    r"|temporary\s+failure\s+resolving"
    r"|could\s+not\s+(?:resolve|get\s+lock)"
    r"|hash\s+sum\s+mismatch"
    r"|does\s+not\s+have\s+a\s+release\s+file"
    r"|package[\s-]+index"
    r"|dpkg"
    r")(?![a-z0-9_-])"
    r"|(?:^|[\s\n])e:\s"
)
_PACKAGE_INDEX_RE = re.compile(r"(?<![a-z0-9_-])package[\s-]+index(?![a-z0-9_-])")
_PACKAGE_404_RE = re.compile(
    r"(?<![a-z0-9_-])package(?:[\s-]+index)?[\s:_-]+404(?![a-z0-9_-])"
)
_BARE_404_RE = re.compile(r"(?<![a-z0-9_-])404(?![a-z0-9_-])")

_DEPENDENCY_INSTALL_RE = re.compile(
    r"(?<![a-z0-9_-])dependency[\s-]+install(?:ation)?(?![a-z0-9_-])"
)
_QUOTA_EXHAUSTED_RE = re.compile(
    r"(?<![a-z0-9_-])(?:(?:ci|runner|billing|rate|api)[\s-]+)?quota[\s-]+(?:exhausted|exceeded)(?![a-z0-9_-])"
)
_RUNNER_OFFLINE_RE = re.compile(
    r"(?<![a-z0-9_-])runner[\s-]+(?:offline|disconnected|lost|unavailable)(?![a-z0-9_-])"
)


def _match_apt_package_404(text):
    if _APT_CMD_RE.search(text) and _APT_CMD_FAIL_RE.search(text):
        return True
    if _APT_GET_TOKEN_RE.search(text) and _BARE_404_RE.search(text):
        return True
    if _APT_TOKEN_RE.search(text) and _APT_ERROR_SIGNAL_RE.search(text):
        return True
    if _PACKAGE_404_RE.search(text):
        return True
    if _PACKAGE_INDEX_RE.search(text) and (
        _BARE_404_RE.search(text)
        or re.search(r"(?<![a-z0-9_-])(?:stale|expired|fail(?:ed|ure)?|error)(?![a-z0-9_-])", text)
    ):
        return True
    return False


INFRA_RULES = (
    ("apt_package_404", _match_apt_package_404),
    ("dependency_install", lambda text: bool(_DEPENDENCY_INSTALL_RE.search(text))),
    ("quota_exhausted", lambda text: bool(_QUOTA_EXHAUSTED_RE.search(text))),
    ("runner_offline", lambda text: bool(_RUNNER_OFFLINE_RE.search(text))),
)


def classify_failure(summary, *, disabled_rules=()):
    """Classify a failed CI job summary {step, exit_reason} as infra_red or test_red."""
    if not isinstance(summary, Mapping):
        raise TypeError("summary must be a mapping with 'step' and 'exit_reason'")
    step = summary.get("step")
    reason = summary.get("exit_reason")
    step_text = "" if step is None else str(step)
    reason_text = "" if reason is None else str(reason)
    combined = f"{step_text} {reason_text}".lower()

    disabled = set(disabled_rules)
    for rule_name, matcher in INFRA_RULES:
        if rule_name in disabled:
            continue
        if matcher(combined):
            return "infra_red"
    return "test_red"
