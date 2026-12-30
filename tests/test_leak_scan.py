"""Exercise the scanner CLI against real, isolated Git indexes."""

import os
import base64
import contextlib
import importlib.util
import io
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import time
import unittest

from tests.synthetic_shapes import (
    linux_home_path,
    macos_home_path,
    mail_address,
    private_host,
    private_ipv4,
    tailnet_host,
    tailnet_suffix,
)


SCANNER = Path(__file__).resolve().parents[1] / "scripts" / "leak_scan.py"


def _load_scanner_module():
    spec = importlib.util.spec_from_file_location("_leak_scan_under_test", SCANNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LeakScanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.scratch = Path(os.path.realpath(self.temp.name))
        self.repo = self.scratch / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.env = os.environ.copy()
        self.env.pop("WORKRO_LEAK_WORDS_FILE", None)

    def write(self, path, text, tracked=True):
        return self.write_bytes(path, text.encode("utf-8"), tracked)

    def write_bytes(self, path, data, tracked=True):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if tracked:
            subprocess.run(["git", "add", "--", path], cwd=self.repo, check=True)
        return target

    def scan(self, *args):
        return subprocess.run(
            [sys.executable, str(SCANNER), *args], cwd=self.repo,
            env=self.env, capture_output=True, text=True, timeout=30,
        )

    def test_each_detector_rejects_its_shape_and_masks_output(self):
        # Construct synthetic values through the shared helper so the test source itself stays clean.
        samples = [
            ("email", mail_address("someone", "example.org")),
            ("private-host", tailnet_host("worker", "")),
            ("private-host", private_host("worker", "local")),
            ("private-host", private_host("worker", "internal")),
            ("private-host", private_host("worker", "lan")),
            ("home-path", macos_home_path("sample", "")),
            ("home-path", linux_home_path("sample", "")),
            ("private-ip", private_ipv4(10, 20, 30, 40)),
            ("private-ip", private_ipv4(172, 16, 5, 9, port=8080)),
            ("private-ip", private_ipv4(192, 168, 1, 25, port=22)),
            ("entropy-token", "aB3dE6gH9jK2mN5p" + "Q8sT1vW4yZ7cF0iL"),
        ]
        for kind, value in samples:
            with self.subTest(kind=kind, value_index=samples.index((kind, value))):
                self.write("probe.txt", "clean\n" + value + "\n")
                result = self.scan()
                self.assertEqual(1, result.returncode, result.stderr)
                self.assertIn("probe.txt:2:" + kind + ":", result.stdout)
                self.assertIn("***", result.stdout)
                self.assertNotIn(value, result.stdout + result.stderr)

    def test_clean_and_untracked_files(self):
        self.write("clean.txt", "ordinary text\n" + "a1" * 40 + "\n")
        self.write("untracked.txt", mail_address("person", "example.org"), tracked=False)
        result = self.scan()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("", result.stdout)

    def test_entropy_length_classes_and_padding(self):
        token = "aB3dE6gH9jK2mN5p" + "Q8sT1vW4yZ7cF0iL"
        self.write("probe.txt", token[:31] + "\n" + "abcdefghijklmnopqrstuvwxyzabcdef\n")
        self.assertEqual(0, self.scan().returncode)
        self.write("probe.txt", token + "==\n")
        result = self.scan()
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("probe.txt:1:entropy-token:", result.stdout)

    def test_tracked_binary_bytes_are_scanned(self):
        value = mail_address("person", "example.org")
        self.write_bytes("blob.bin", b"\xff\x00" + value.encode("ascii"))
        result = self.scan()
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("blob.bin:1:email:", result.stdout)
        self.assertNotIn(value, result.stdout)

    def test_attributes_cannot_hide_stored_denylist_matches(self):
        self.write(
            ".gitattributes",
            "encoded.txt working-tree-encoding=UTF-16LE\nfiltered.txt filter=fixture\n",
        )
        subprocess.run(
            ["git", "config", "filter.fixture.smudge", "sed 's/.*/ordinary checkout text/'"],
            cwd=self.repo, check=True,
        )
        words = self.scratch / "words.txt"
        self.env["WORKRO_LEAK_WORDS_FILE"] = str(words)
        for name, word, encoding in (
            ("encoded.txt", "synthetic encoded marker", "utf-16-le"),
            ("filtered.txt", "synthetic filtered marker", "utf-8"),
        ):
            with self.subTest(name=name):
                words.write_text(word + "\n", encoding="utf-8")
                target = self.write_bytes(name, (word + "\n").encode(encoding))
                target.unlink()
                subprocess.run(["git", "checkout-index", "--", name], cwd=self.repo, check=True)
                self.assertNotIn(word.encode("utf-8"), target.read_bytes())
                result = self.scan()
                self.assertIn(f"{name}:1:denylist:", result.stdout)
                self.assertEqual(1, result.returncode, result.stderr)

    def test_unstaged_edits_do_not_change_scan(self):
        self.write("probe.txt", "clean\n")
        self.write("probe.txt", mail_address("person", "example.org"), tracked=False)
        result = self.scan()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("", result.stdout)

    def test_denylist_requires_environment_and_is_literal_case_insensitive(self):
        word = "Synthetic.Word+"
        self.write("probe.txt", "synthetic.word+\nSyntheticXWordddd\n")
        words = self.scratch / "words.txt"
        words.write_text("\n" + word + "\n", encoding="utf-8")
        self.assertEqual(0, self.scan().returncode)
        self.env["WORKRO_LEAK_WORDS_FILE"] = str(words)
        result = self.scan()
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("probe.txt:1:denylist:", result.stdout)
        self.assertNotIn("probe.txt:2:", result.stdout)
        self.assertNotIn(word.lower(), result.stdout.lower())

    def test_allowlist_is_scoped_to_path_and_match(self):
        value = mail_address("person", "example.org")
        other = mail_address("another", "example.org")
        self.write("allowed.txt", value + " " + other)
        self.write("blocked.txt", value)
        self.write(".leakscan-allow", "# Synthetic fixture exception.\nallowed.txt:person@examp[l]e[.]org\n")
        result = self.scan()
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("blocked.txt:1:email:", result.stdout)
        self.assertEqual(1, result.stdout.count("allowed.txt:1:email:"))
        self.write("allowed.txt", value)
        self.write("blocked.txt", "clean")
        self.assertEqual(0, self.scan().returncode)

    def test_tracked_allowlist_uses_stored_bytes(self):
        self.write(".gitattributes", ".leakscan-allow working-tree-encoding=UTF-16LE\n")
        value = mail_address("person", "example.org")
        self.write("allowed.txt", value)
        self.write("blocked.txt", value)
        rule = "allowed.txt:person@examp[l]e[.]org\n"
        self.write_bytes(".leakscan-allow", rule.encode("utf-16-le"))
        result = self.scan()
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("blocked.txt:1:email:", result.stdout)
        self.assertNotIn("allowed.txt:1:email:", result.stdout)

    def test_usage_errors_are_safe(self):
        self.write("clean.txt", "clean")
        self.assertEqual(2, self.scan("--unknown").returncode)
        self.env["WORKRO_LEAK_WORDS_FILE"] = str(self.scratch / "missing")
        result = self.scan()
        self.assertEqual(2, result.returncode)
        self.assertNotIn(str(self.scratch), result.stderr)
        self.env.pop("WORKRO_LEAK_WORDS_FILE")
        self.write(".leakscan-allow", "# Bad regex must fail closed.\nclean.txt:[\n")
        self.assertEqual(2, self.scan().returncode)

    def test_symlink_never_reads_external_target(self):
        external = self.scratch / "external.txt"
        external.write_text("outside", encoding="utf-8")
        (self.repo / "link").symlink_to(external)
        subprocess.run(["git", "add", "link"], cwd=self.repo, check=True)
        self.assertEqual(2, self.scan().returncode)

    def test_missing_tracked_file_fails_closed(self):
        self.write("missing.txt", "clean").unlink()
        self.assertEqual(2, self.scan().returncode)

    def test_ascii_boundaries(self):
        values = [
            "联系" + mail_address("alice", "example.com") + "即可",
            "访问" + tailnet_host("macbook", ""),
            private_host("box", "local") + "已上线",
            tailnet_host("my_server", ""),
            "连到" + private_ipv4(10, 20, 30, 40, port=8080) + "即可",
        ]
        self.write("probe.txt", "\n".join(values))
        result = self.scan()
        for line, kind in enumerate(["email", "private-host", "private-host", "private-host", "private-ip"], 1):
            self.assertIn("probe.txt:{}:{}:".format(line, kind), result.stdout)

    def test_entropy_calibration_padding_and_url_segments(self):
        rng = random.Random(174)
        values = [base64.urlsafe_b64encode(bytes(rng.getrandbits(8) for _ in range(24))).decode()
                  for _ in range(1000)]
        padded = base64.urlsafe_b64encode(bytes(range(23))).decode()
        self.write("probe.txt", "\n".join(values + [padded, "https://host/" + "a" * 20 + "/" + "B" * 20]))
        result = self.scan()
        detections = [line for line in result.stdout.splitlines() if ":entropy-token:" in line]
        self.assertGreaterEqual(sum(int(line.split(":")[1]) <= 1000 for line in detections), 990)
        self.assertIn("probe.txt:1001:entropy-token:", result.stdout)
        self.assertNotIn("probe.txt:1002:entropy-token:", result.stdout)

    def test_hex_only_digest_is_not_a_token(self):
        self.write("probe.txt", "abcdefABCDEF0123456789" * 3)
        self.assertEqual(0, self.scan().returncode)

    def test_long_lines_complete_promptly(self):
        scanner = _load_scanner_module()
        for value in ("A" * 200000, "a." * 100000, "10." * 100000, '"a" + ' * 40000):
            with self.subTest(prefix=value[:6]):
                self.write("probe.txt", value)
                # The CLI entry point still accepts the long line.
                result = self.scan()
                self.assertEqual(0, result.returncode, result.stderr)
                # Time the scanner in-process so interpreter and git startup on a
                # loaded runner do not count against the bound. Linear scanning
                # takes well under a second; catastrophic backtracking on these
                # inputs takes over a minute, so this cap still catches it.
                output = io.StringIO()
                start = time.perf_counter()
                with contextlib.redirect_stdout(output):
                    code = scanner.scan(self.repo, ["probe.txt"], {}, [])
                self.assertLess(time.perf_counter() - start, 5.0)
                self.assertEqual(0, code, output.getvalue())

    def test_invalid_allowlists_fail_closed(self):
        self.write("probe.txt", "clean")
        path = self.repo / ".leakscan-allow"
        path.symlink_to(self.repo / "missing")
        self.assertEqual(2, self.scan().returncode)
        path.unlink()
        path.mkdir()
        self.assertEqual(2, self.scan().returncode)
        path.rmdir()
        os.mkfifo(path)
        self.assertEqual(2, self.scan().returncode)
        path.unlink()
        for expression in (".*", "a*", ".+", ".{1,}", r"[\s\S]+"):
            self.write(".leakscan-allow", "probe.txt:" + expression + "\n")
            self.assertEqual(2, self.scan().returncode)

    def test_parent_symlink_cannot_escape_repository(self):
        self.write("dir/file.txt", "clean")
        (self.repo / "dir" / "file.txt").unlink()
        (self.repo / "dir").rmdir()
        outside = self.scratch / "outside"
        outside.mkdir()
        (outside / "file.txt").write_text("clean")
        (self.repo / "dir").symlink_to(outside, target_is_directory=True)
        self.assertEqual(2, self.scan().returncode)

    def test_allowlist_fullmatch_and_denylist(self):
        value = mail_address("person", "example.org")
        self.write("probe.txt", value + " " + mail_address("otherperson", "example.org") + "\n")
        self.write(".leakscan-allow", "probe.txt:person@examp[l]e[.]org\n")
        words = self.scratch / "words"
        words.write_text(value)
        self.env["WORKRO_LEAK_WORDS_FILE"] = str(words)
        result = self.scan()
        self.assertEqual(1, result.stdout.count(":email:"))
        self.assertEqual(2, result.stdout.count(":denylist:"))

    def test_bare_home_whitespace_denylist_and_utf16(self):
        self.write("probe.txt", macos_home_path("alice") + "\n" + linux_home_path("bob") + "\n  \t\n")
        words = self.scratch / "words"
        words.write_text("  \n\t\n")
        self.env["WORKRO_LEAK_WORDS_FILE"] = str(words)
        result = self.scan()
        self.assertEqual(2, result.stdout.count(":home-path:"))
        self.assertNotIn(":denylist:", result.stdout)
        self.write_bytes("probe.txt", mail_address("person", "example.org").encode("utf-16"))
        self.assertIn(":email:", self.scan().stdout)

    def test_tailnet_suffix_literal_even_when_split_in_source(self):
        suffix = tailnet_suffix()
        self.write("probe.txt", '"box.tail7" + "' + suffix + '"\n"box.tail7" + "' + suffix.upper() + '"\n')
        result = self.scan()
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("probe.txt:1:tailnet-suffix:", result.stdout)
        self.assertIn("probe.txt:2:tailnet-suffix:", result.stdout)
        self.assertNotIn(suffix, result.stdout.lower() + result.stderr.lower())

        # Adjacent concatenated string literals on the SAME line in a non-exempt file must also be flagged.
        dot, label_a, label_b = ".", suffix[1:3], suffix[4:]
        split_lines = [
            f'host = "mac-mini.tail1234{dot}" + "{label_a}" + "{dot}{label_b}"',
            f'_TS_NET_HOST = "host-placeholder{dot}" + "{label_a}{dot}" + "{label_b}"',
            f'host = "box.tail7" + "{dot}{label_a}" + "{dot}{label_b}"',
            f'host = "box.tail7{dot}" "{label_a}" "{dot}{label_b}"',
            f"host = 'box.tail7{dot}' + '{label_a}' + '{dot}{label_b}'",
            f'host = ("box.tail7{dot}" + ("{label_a}" + "{dot}{label_b}"))',
            f'host = "box.tail7{dot}" + "{label_a.upper()}" + "{dot}{label_b.upper()}"',
        ]
        self.write("tests/other_helper.py", "\n".join(split_lines) + "\n")
        self.write("probe.txt", "clean\n")
        split_result = self.scan()
        self.assertEqual(1, split_result.returncode, split_result.stderr)
        for line_no in range(1, len(split_lines) + 1):
            self.assertIn(f"tests/other_helper.py:{line_no}:tailnet-suffix:", split_result.stdout)
        self.assertNotIn(suffix, split_result.stdout.lower() + split_result.stderr.lower())

        # The exact same split-label lines inside the exempt helper path stay allowed.
        self.write("tests/other_helper.py", "clean\n")
        self.write("tests/synthetic_shapes.py", "\n".join(split_lines) + "\n")
        exempt_result = self.scan()
        self.assertEqual(0, exempt_result.returncode, exempt_result.stdout + exempt_result.stderr)
        self.assertEqual("", exempt_result.stdout)

        # Regex definitions, non-adjacent tuples, and multi-line splits stay out of scope.
        non_matching = "\n".join([
            f'_TS_NET_SUFFIX = r"\\." + "{label_a}" + r"\\." + "{label_b}"',
            f'_TAILNET_LABELS = ("{label_a}", "{label_b}")',
            f'multi = ("box.tail7{dot}"\n+ "{label_a}"\n+ "{dot}{label_b}")',
        ]) + "\n"
        self.write("tests/other_helper.py", non_matching)
        clean_result = self.scan()
        self.assertEqual(0, clean_result.returncode, clean_result.stdout + clean_result.stderr)
        self.assertEqual("", clean_result.stdout)

    def test_private_ipv4_ranges_ports_and_non_private_boundaries(self):
        private_samples = [
            private_ipv4(10, 0, 0, 1),
            private_ipv4(10, 255, 255, 255, port=22),
            private_ipv4(172, 16, 0, 1),
            private_ipv4(172, 31, 255, 254, port=8080),
            private_ipv4(192, 168, 0, 1),
            private_ipv4(192, 168, 255, 254, port=443),
            "http://" + private_ipv4(10, 20, 30, 40, port=8080) + "/api",
        ]
        self.write("probe.txt", "\n".join(private_samples) + "\n")
        result = self.scan()
        self.assertEqual(1, result.returncode, result.stderr)
        for line_no, sample in enumerate(private_samples, 1):
            self.assertIn(f"probe.txt:{line_no}:private-ip:", result.stdout)
            bare = sample.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
            self.assertNotIn(bare, result.stdout + result.stderr)

        non_private_samples = [
            "127.0.0.1",
            "127.0.0.1:8080",
            "172.15.255.255",
            "172.32.0.1",
            "192.167.1.1",
            "192.169.1.1",
            "11.0.0.1",
            "110.20.30.40",
            "10.256.0.1",
            private_ipv4(10, 20, 30, 40) + ".50",
            "1." + private_ipv4(10, 20, 30, 40),
            "v" + private_ipv4(10, 20, 30, 40),
        ]
        self.write("probe.txt", "\n".join(non_private_samples) + "\n")
        clean_result = self.scan()
        self.assertEqual(0, clean_result.returncode, clean_result.stdout + clean_result.stderr)
        self.assertEqual("", clean_result.stdout)

    def test_synthetic_shapes_helper_path_exemption_is_exact_and_scoped(self):
        helper_samples = "\n".join([
            mail_address("synth-op", "example.invalid"),
            '"box.tail7" + "' + tailnet_suffix() + '"',
            tailnet_host("box", "tail7"),
            private_host("macbook", "local"),
            macos_home_path("synth-op", "repo"),
            linux_home_path("synth-op", "work"),
            private_ipv4(10, 20, 30, 40),
            private_ipv4(192, 168, 1, 20, port=8080),
        ]) + "\n"
        self.write("tests/synthetic_shapes.py", helper_samples)
        allowed_result = self.scan()
        self.assertEqual(0, allowed_result.returncode, allowed_result.stdout + allowed_result.stderr)
        self.assertEqual("", allowed_result.stdout)

        # The exact same shapes anywhere else — including lookalike paths — must still be flagged.
        for other_path in (
            "tests/other_helper.py",
            "sub/tests/synthetic_shapes.py",
            "tests/synthetic_shapes.py.bak",
            "probe.txt",
        ):
            with self.subTest(other_path=other_path):
                self.write(other_path, helper_samples)
                flagged = self.scan()
                self.assertEqual(1, flagged.returncode, flagged.stderr)
                out_lines = flagged.stdout.splitlines()
                self.assertFalse(any(line.startswith("tests/synthetic_shapes.py:") for line in out_lines))
                for line_no, expected_kind in (
                    (1, "email"),
                    (2, "tailnet-suffix"),
                    (3, "private-host"),
                    (4, "private-host"),
                    (5, "home-path"),
                    (6, "home-path"),
                    (7, "private-ip"),
                    (8, "private-ip"),
                ):
                    self.assertTrue(
                        any(line.startswith(f"{other_path}:{line_no}:{expected_kind}:") for line in out_lines),
                        flagged.stdout,
                    )
                self.write(other_path, "clean\n")

        # High-entropy tokens and denylist words inside tests/synthetic_shapes.py are NEVER exempted.
        token = "aB3dE6gH9jK2mN5p" + "Q8sT1vW4yZ7cF0iL"
        deny_word = "SyntheticDenyNeedle"
        words = self.scratch / "deny_words.txt"
        words.write_text(deny_word + "\n", encoding="utf-8")
        self.env["WORKRO_LEAK_WORDS_FILE"] = str(words)
        self.write("tests/synthetic_shapes.py", helper_samples + token + "\n" + deny_word + "\n")
        strict_result = self.scan()
        self.assertEqual(1, strict_result.returncode, strict_result.stderr)
        self.assertIn("tests/synthetic_shapes.py:9:entropy-token:", strict_result.stdout)
        self.assertIn("tests/synthetic_shapes.py:10:denylist:", strict_result.stdout)
        for exempted_kind in ("email", "tailnet-suffix", "private-host", "home-path", "private-ip"):
            self.assertNotIn(f":{exempted_kind}:", strict_result.stdout)

    def test_prefixed_hosts_and_email_suffix(self):
        self.write(
            "probe",
            "*." + tailnet_host("x", "") + "\n." + private_host("mybox", "local") + "\n" + mail_address("alice", "example.com-backup"),
        )
        result = self.scan()
        self.assertEqual(2, result.stdout.count(":private-host:"))
        self.assertIn("probe:3:email:", result.stdout)

    def test_invalid_labels_and_identifier(self):
        self.write("probe", "foo" + "@..py\n-." + "local\nTestMigrationV2" + "HandlerForWorkflow")
        self.assertEqual(0, self.scan().returncode)

    def test_bom_prefixed_ascii(self):
        self.write_bytes("probe", b"\xff\xfe" + mail_address("alice", "example.com").encode("ascii") + b"\n")
        self.assertIn("probe:1:email:", self.scan().stdout)

    def test_denylist_regex_is_case_sensitive_and_ignores_its_source(self):
        words = self.scratch / "words.txt"
        self.env["WORKRO_LEAK_WORDS_FILE"] = str(words)
        words.write_text("  re:ab+c  \n", encoding="utf-8")
        self.write("probe.txt", "\n".join(["abbc", "ab+c", "re:ab+c", "ABBC", "ac"]))
        result = self.scan()
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertEqual(["probe.txt:1:denylist:a***c"], result.stdout.splitlines())
        self.assertNotIn("ab+c", result.stdout + result.stderr)
        self.write(".leakscan-allow", "probe.txt:abbc\n")
        allowed = self.scan()
        self.assertIn("probe.txt:1:denylist:a***c", allowed.stdout)
        self.assertEqual(1, allowed.returncode, allowed.stderr)
        words.write_text("\tre:AbC\n", encoding="utf-8")
        self.write("probe.txt", "\n".join(["AbC", "abc", "ABC"]))
        cased = self.scan()
        self.assertEqual(1, cased.returncode, cased.stderr)
        self.assertEqual(["probe.txt:1:denylist:A***C"], cased.stdout.splitlines())
        self.assertNotIn("abc", cased.stdout + cased.stderr)

    def test_denylist_literal_metacharacters_stay_literal(self):
        words = self.scratch / "words.txt"
        words.write_text("  a.b+  \n", encoding="utf-8")
        self.env["WORKRO_LEAK_WORDS_FILE"] = str(words)
        self.write("probe.txt", "\n".join(["a.b+", "A.B+", "axb+", "a.bb"]))
        result = self.scan()
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertEqual(
            ["probe.txt:1:denylist:a***+", "probe.txt:2:denylist:A***+"],
            result.stdout.splitlines(),
        )
        self.assertNotIn("axb+", result.stdout + result.stderr)
        self.assertNotIn("a.bb", result.stdout + result.stderr)

    def test_denylist_blank_and_comment_lines_do_not_hit(self):
        words = self.scratch / "words.txt"
        words.write_text(" \n\t\n  # QuiltComment\nQuiltLiteral\n", encoding="utf-8")
        self.env["WORKRO_LEAK_WORDS_FILE"] = str(words)
        self.write("probe.txt", "\n".join([" ", "  # QuiltComment", "# QuiltComment", "QuiltComment", "QuiltLiteral"]))
        result = self.scan()
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertEqual(["probe.txt:5:denylist:Q***l"], result.stdout.splitlines())
        self.assertNotIn("QuiltComment", result.stdout + result.stderr)

    def test_denylist_regex_load_errors_hide_the_line(self):
        message = "leak-scan: cannot load repository files or scanner configuration\n"
        marker = "QuiltMarker"
        # A star after a bare word does not match empty text; the grouped form does.
        for line in ("re:" + marker + "[", "re:", "re:(?:" + marker + ")*"):
            with self.subTest(line=line):
                words = self.scratch / "words.txt"
                words.write_text(line + "\n", encoding="utf-8")
                self.env["WORKRO_LEAK_WORDS_FILE"] = str(words)
                self.write("probe.txt", marker + "\n" + line + "\n")
                result = self.scan()
                self.assertEqual(2, result.returncode)
                self.assertEqual(message, result.stderr)
                self.assertEqual("", result.stdout)
                self.assertNotIn(marker, result.stderr)
                self.assertNotIn(line, result.stderr)

    def test_denylist_regex_with_optional_secret_named_group_keeps_full_match(self):
        words = self.scratch / "words.txt"
        words.write_text("re:(?P<secret>prefix)?needle\n", encoding="utf-8")
        self.env["WORKRO_LEAK_WORDS_FILE"] = str(words)
        self.write("probe.txt", "needle\nprefixneedle\n")
        result = self.scan()
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertEqual(
            ["probe.txt:1:denylist:n***e", "probe.txt:2:denylist:p***e"],
            result.stdout.splitlines(),
        )
        self.assertNotIn("needle", result.stdout + result.stderr)
        self.assertNotIn("prefix", result.stdout + result.stderr)

    def test_url_and_slash_base64(self):
        token = base64.urlsafe_b64encode(bytes(range(24))).decode()
        self.write("probe", "https://hooks.example/services/T00000000/B00000000/" + token + "\n" + token[:16] + "/" + token[16:])
        result = self.scan()
        self.assertIn("probe:1:entropy-token:" + token[0] + "***" + token[-1], result.stdout)
        self.assertIn("probe:2:entropy-token:", result.stdout)

    def test_deterministic_secret_rules_detect_low_entropy_and_mask_output(self):
        # Construct all synthetic secrets via concatenation so this test file stays clean.
        pem_begin = "-" * 5 + "BE" + "GIN "
        pem_priv = "PRI" + "VATE " + "KE" + "Y"
        pem_end = "-" * 5
        hex40 = "3f9a1c7b" * 5
        samples = [
            ("secret-sk", "sk" + "-" + "3f9a1c7b" * 4),
            ("secret-sk", "sk" + "-proj-" + "a1b2c3d4" * 4),
            ("secret-akia", "AK" + "IA" + "Q7W2E9R4T6Y1U3I5"),
            ("secret-github", "gh" + "p_" + "a1b2c3d4" * 4 + "e5f6"),
            ("secret-github", "gh" + "o_" + "1a2b3c4d" * 4 + "5e6f"),
            ("secret-github", "gh" + "s_" + "9f8e7d6c" * 4 + "5b4a"),
            ("secret-github", "gh" + "u_" + "0a1b2c3d" * 4 + "4e5f"),
            ("secret-github", "gh" + "r_" + "f0e1d2c3" * 4 + "b4a5"),
            ("secret-github", "github_" + "pat_" + "11a2b3c4d5e6" + "_" + "f7g8h9i0j1k2l3m4"),
            ("secret-private-key", pem_begin + pem_priv + pem_end),
            ("secret-private-key", pem_begin + "RSA " + pem_priv + pem_end),
            ("secret-private-key", pem_begin + "EC " + pem_priv + pem_end),
            ("secret-private-key", pem_begin + "OPENSSH " + pem_priv + pem_end),
            ("secret-private-key", pem_begin + "ENCRYPTED " + pem_priv + pem_end),
            ("secret-private-key", pem_begin + "PGP " + pem_priv + " BLOCK" + pem_end),
            ("secret-hex-pat", "GITHUB_" + "TOKEN" + "=" + hex40),
            ("secret-hex-pat", "api_" + "token" + ' = "' + hex40 + '"'),
            ("secret-hex-pat", '"access_' + 'token": "' + hex40 + '"'),
            ("secret-hex-pat", "client_" + "secret" + " = '" + hex40 + "'"),
            ("secret-hex-pat", "GITHUB_" + "PAT" + '="' + hex40 + '"'),
            ("secret-hex-pat", "Authorization: " + "Bearer " + hex40),
            ("secret-hex-pat", "Authorization: " + "token " + hex40),
            ("secret-hex-pat", "api" + "Token" + ' = "' + hex40.upper() + '"'),
        ]
        for idx, (kind, line_text) in enumerate(samples):
            with self.subTest(kind=kind, idx=idx):
                self.write("probe.txt", "clean\n" + line_text + "\n")
                result = self.scan()
                self.assertEqual(1, result.returncode, result.stderr)
                self.assertIn("probe.txt:2:" + kind + ":", result.stdout)
                self.assertIn("***", result.stdout)
                self.assertNotIn(hex40, result.stdout + result.stderr)
                self.assertNotIn(hex40.upper(), result.stdout + result.stderr)
                self.assertNotIn(line_text, result.stdout + result.stderr)

    def test_deterministic_secret_rules_avoid_sha_and_benign_false_positives(self):
        hex40 = "3f9a1c7b" * 5
        hex64 = "445b43a342c87811" * 4
        pem_begin = "-" * 5 + "BE" + "GIN "
        pem_end = "-" * 5
        benign_lines = [
            hex40,
            'base_sha = "' + hex40 + '"',
            '"tip_sha": "' + hex40 + '"',
            'commit = "' + hex40 + '"',
            "git diff " + hex40 + ".." + ("a1b2c3d4" * 5),
            'token_sha = "' + hex40 + '"',
            'secret_digest = "' + hex40 + '"',
            'sha256 = "' + hex64 + '"',
            'GITHUB_' + 'TOKEN = "' + hex64 + '"',
            '"vendor/scripts/agy-dispatch.sh": "' + hex64 + '"',
            'TASK = "task-' + "3f9a1c7b" * 4 + '"',
            'DISK = "disk-' + "3f9a1c7b" * 4 + '"',
            'X' + 'AK' + 'IA' + 'Q7W2E9R4T6Y1U3I5',
            'AK' + 'IA' + 'Q7W2E9R4T6Y1U3I',
            'AK' + 'IA' + 'Q7W2E9R4T6Y1U3I5Z',
            pem_begin + "PUBLIC KEY" + pem_end,
            pem_begin + "CERTIFICATE" + pem_end,
        ]
        self.write("clean.txt", "\n".join(benign_lines) + "\n")
        result = self.scan()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual("", result.stdout)

    def test_deterministic_secrets_never_exempted_in_synthetic_shapes(self):
        sk_key = "sk" + "-" + "3f9a1c7b" * 4
        self.write("tests/synthetic_shapes.py", sk_key + "\n")
        result = self.scan()
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("tests/synthetic_shapes.py:1:secret-sk:", result.stdout)
        self.assertNotIn(sk_key, result.stdout + result.stderr)

    def test_allowlist_breadth_probe_rejects_overly_broad_regexes_and_keeps_narrow_rules(self):
        self.write("app.py", "clean\n")
        broad_expressions = (
            "(?s).{2,}",
            ".{2,}",
            ".{10,}",
            ".{32,}",
            "[a-z0-9-]+",
            "[a-z0-9_-]+",
            "[A-Za-z0-9_-]+",
            "[0-9a-f]{40}",
            r"\S+",
            "sk" + "-.*",
            "sk" + "-[a-z0-9]+",
            "AK" + "IA[0-9A-Z]{16}",
            "gh" + "p_[A-Za-z0-9]+",
            "github_" + "pat_[A-Za-z0-9_]+",
            ".*@.*",
            "/" + "Us" + "ers/.*",
            "/" + "Us" + "ers/[^/]+",
            r"10\..*",
            r".*\.local",
        )
        for expression in broad_expressions:
            with self.subTest(expression=expression):
                self.write(".leakscan-allow", "app.py:" + expression + "\n")
                result = self.scan()
                self.assertEqual(2, result.returncode, f"expected rejection for {expression!r}")

        # Narrow, concrete allowlist entries remain accepted.
        narrow_rules = (
            "app.py:git" + "@" + "github[.]com",
            "app.py:person" + "@" + "examp[l]e[.]org",
            "app.py:" + r"10\.20\.30\.40",
            "app.py:" + r"demo-box\.local",
        )
        self.write(".leakscan-allow", "\n".join(narrow_rules) + "\n")
        ok_result = self.scan()
        self.assertEqual(0, ok_result.returncode, ok_result.stdout + ok_result.stderr)


if __name__ == "__main__":
    unittest.main()
