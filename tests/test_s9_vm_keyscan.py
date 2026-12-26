"""Tests for src/workro/vm_keyscan.py (key reader and key matcher of the VM writer).

Bodies up to 1 MiB go to ``_KeyMatcher.matches``; longer bodies go to a stream
in pieces of ``CHUNK_SIZE``, as scripts/vm/keyless_entry.py feeds Git blobs.
Keys are planted fakes in temporary files. No test reads any path under the
user's home directory, touches the network, or starts a subprocess.
"""

from __future__ import annotations

import base64
import binascii
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from workro import vm_keyscan
from workro.vm_keyscan import CHUNK_SIZE, ErrorClass, KeyScanError

MIN_KEY = 48
WINDOW = 24

# M1 also uses each word to select windows from the old result texts. Keep the
# words found only in the removed scanner so both kinds of key stay covered.
_REMOVED_SCANNER_WORDS = """
ASCII An Any BLE001 Counts Directory Each Every Exceptions For Frame Git Immutable
Inclusive Intermediate Iterable JSON KeyScanResult Leaving MAX_COUNT MiB Mutable No Not
NotADirectoryError NotImplemented O_CLOEXEC O_DIRECTORY O_NOFOLLOW O_NONBLOCK O_PATH
O_RDONLY Open Outcome Output PathLike PathLikeStr RESULT_FIELDS Reads Relative Rendering
Resolve Results Return Returns STATUS_CLEAN STATUS_ERROR STATUS_HIT S_IMODE S_IRUSR
S_ISDIR S_ISLNK S_ISREG Same Scan Split Symlinks Takes This TypeError Uses VALID_STATUSES
ValueError WITHHELD_RENDERING Walk When Whenever Where Withhold _ERROR_CLASS_BY_VALUE
_Fields _KIND_DIR _KIND_LEAF _KIND_SYMLINK _OWNER_RW_MASK _Resolved _Tally
_WithheldKeyScanResult __delattr__ __eq__ __hash__ __reduce__ __setattr__ _cloexec
_coerce_count _coerce_error_class _coerce_path_str _coerce_scan_paths _enter _error_result
_fields _invalid_result _load_key_bytes _name_contains_key _open_dir_nofollow
_open_readonly_nofollow _open_search_nofollow _render_audit _render_repr _resolve_nofollow
_scan _scan_link _scan_regular_file _scan_target _split_path_parts _walk _withheld
_withhold_if_rendered abc adds against already altsep always ancestor another anything
anywhere are argv ascii atomic attribute audit audit_record available back backslash
backslashes badly base_fd base_hit below bound bounded built but by carrying channels
check checked child child_fd chunks clean closed coerced collections component components
constant contain contents context correct counters current current_uid descriptors detect
dfst dir dir_fd dir_has_key dir_name dir_st directly directory does dot dropped drops
dumps either elsewhere empty ends ends_with_dot ends_with_sep endswith ensure_ascii entry
enumerate environment errors escape escaped est even every exactly expected fail failing
fails falls fields file_count fileno files final first_error fixed flags follow
follow_symlinks followed following forcing form four frame frames frozenset fsencode
fspath fst fstat fully function getattr geteuid git given gives had_dir_suffix has has_key
has_non_dot hasattr hash held hit_count hits holding holds id index inspecting instances
instead intermediate internal ints is_abs item itself json kept key_err key_file kind land
last_index lead leaf leaf_st leak leave leaves let listdir listing live lmode loaded
lookup lookups lst lstat made makes material may missing must name name_hit names needs
non noqa normalized nothing o444 o600 o_path occur occurs offers once opened opened_st
other otherwise outcome outranks outside overlapping own owned ownership parent parent_fd
parent_st part part_st parts pass passed paths pending permission permits placed platform
pop private protected pure raises rather raw_parts raw_path raw_target read readable
reading readlink real record reference refused regular rel_dir rel_path relative rendered
renderings reopen replacement reports resolution resolve_err resolved result returns root
root_fd root_has_key same samestat scan scan_for_key scan_worktree scanned scanner scans
search seen sep separator separators short single sort_keys sorted spans split st st_mode
st_size st_uid stack startswith stat stat_result status stay step steps stops stores
stricter subdirectories subdirectory subdirs succeed such suffix swapped symlink symlinks
takes tally target_base target_paths targets their them then there these they those
through time to too top_fd traceback traversed tree trees unconditionally under unless
unlistable unreadable unverifiable up_fd up_st user using validate validation via views
violation walk walked was way when where whether whole whose withheld withhold without
worktree zero
""".split()


def _synthetic_fake_key() -> str:
    """Build a synthetic, low-entropy fake key strictly for test fixtures."""
    return "-".join(("synth", "vm", "writer", "fixture", "0001", "deterministic", "scan", "bytes"))


def _letters_key() -> bytes:
    return ("synthLetters" + "OnlyKeyAbcXyzQrs" * 3).encode("ascii")


def _hex_key() -> bytes:
    return ("0123456789abcdef" + "fedcba9876543210" * 2).encode("ascii")


def _escape_key() -> bytes:
    # Bytes that repr()/ascii()/JSON render as escapes: control characters,
    # backslash, both quotes, DEL, a tab, and non-UTF-8 high bytes. Not valid
    # UTF-8, so it cannot be a file name on macOS (APFS refuses it).
    return b"\x01synth\x1b\\esc'\"\x7f\t\xff\x80tail-padding" + b"-more-padding-for-scan"


def _escape_name_key() -> bytes:
    # Escaped by repr() as well, but valid UTF-8 (U+0080 and U+00FF as two-byte
    # sequences), so it can be planted in file and directory names everywhere.
    return b"\x01synth\x1b\\esc'\"\x7f\t\xc3\xbf\xc2\x80tail-padding" + b"-more-padding-for-scan"


def _key_forms(key_bytes: bytes):
    """Every byte form in which the key could surface in rendered text."""
    forms = {key_bytes, repr(key_bytes)[2:-1].encode("ascii")}
    for text in (
        key_bytes.decode("latin-1"),
        key_bytes.decode("utf-8", "surrogateescape"),
    ):
        forms.add(ascii(text)[1:-1].encode("ascii"))
        forms.add(repr(text)[1:-1].encode("utf-8", "surrogateescape"))
        forms.add(json.dumps(text)[1:-1].encode("ascii"))
    return forms


def _error_texts():
    """Every text an ErrorClass member or a KeyScanError can render."""
    texts = set()
    for member in ErrorClass:
        error = KeyScanError(member)
        for value in (member, error, error.args):
            texts.update((str(value), repr(value), ascii(value), format(value)))
        texts.add(json.dumps(member))
    return texts


def _result_texts(status: str, hit_count: int, file_count: int, error_class=None):
    """Two fixed ASCII texts around the module's words, used to build keys."""
    return (
        f"KeyScanResult(status={status!r}, hit_count={hit_count}, "
        f"file_count={file_count}, error_class={error_class!r})",
        json.dumps(
            {
                "error_class": error_class,
                "file_count": file_count,
                "hit_count": hit_count,
                "status": status,
            },
            separators=(",", ":"),
        ),
    )


class _KeyscanTestBase(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory(prefix="workro-s9-keyscan-")
        self.addCleanup(temp_dir.cleanup)
        self.root = os.path.realpath(temp_dir.name)
        self.fake_key = _synthetic_fake_key()
        self.fake_key_bytes = self.fake_key.encode("utf-8")

    def _read_key(self, data: bytes):
        """Return what _read_key_fd makes of a key file holding ``data``."""
        with tempfile.TemporaryFile(dir=self.root) as fh:
            fh.write(data)
            fh.flush()
            fh.seek(0)
            key, error = vm_keyscan._read_key_fd(os.dup(fh.fileno()))
        self.assertNotEqual(key is None, error is None)
        return key, error

    def _matcher(self, key: bytes):
        """A matcher for ``key`` as read from a key file with a final newline."""
        loaded, _ = self._read_key(key + b"\n")
        self.assertEqual(loaded, key)
        matcher = vm_keyscan._KeyMatcher(loaded)
        self.addCleanup(matcher.close)
        return matcher

    def _stream_hit(self, matcher, body: bytes) -> bool:
        """Feed a body over 1 MiB as keyless_entry feeds a Git blob."""
        self.assertGreater(len(body), CHUNK_SIZE)
        stream = matcher.stream()
        for pos in range(0, len(body), CHUNK_SIZE):
            if stream.feed(body[pos : pos + CHUNK_SIZE]):
                self.assertTrue(stream.hit)
                return True
        self.assertFalse(stream.hit)
        return False


class TestVmKeyscanAcceptance(_KeyscanTestBase):
    # M1: letter, hex and escaped-byte keys are found in contents and in names.
    def test_m1_letter_hex_and_escape_keys_hit_in_contents_and_names(self) -> None:
        for label, key in (
            ("letters", _letters_key()),
            ("hex", _hex_key()),
            ("escape", _escape_name_key()),
            ("escape-raw", _escape_key()),
        ):
            matcher = self._matcher(key)
            for payload in (
                b"x=" + key + b"\n",
                b"f-" + key + b".log",
                b"d-" + key,
                b"d-" + key + b"/inner.txt",
                b"direct-" + key,
                b"zz-" + key + b"-locked",
            ):
                with self.subTest(key=label, payload=payload):
                    self.assertTrue(matcher.matches(payload))
            for payload in (b"clean\n", b"clean name body\n", b"ok\n", b"clean.txt", b"body.log"):
                with self.subTest(key=label, payload=payload):
                    self.assertFalse(matcher.matches(payload))

    # M1: no text of an ErrorClass member or a KeyScanError carries the key.
    def test_m1_error_text_carries_no_key(self) -> None:
        texts = [text.encode("utf-8", "surrogateescape") for text in _error_texts()]
        for key in (_letters_key(), _hex_key(), _escape_name_key(), _escape_key()):
            for form in _key_forms(key):
                for text in texts:
                    self.assertNotIn(form, text)
            # A value that is not a member is replaced, never rendered.
            error = KeyScanError(key)  # type: ignore[arg-type]
            self.assertIs(error.error_class, ErrorClass.INTERNAL_ERROR)
            self.assertEqual(error.args, ("internal_error",))
            self.assertEqual(str(error), "internal_error")
            self.assertEqual(repr(error), "KeyScanError('internal_error')")
        for member in ErrorClass:
            self.assertEqual(str(member), member.value)
            self.assertEqual(repr(member), repr(member.value))
            self.assertEqual(format(member), member.value)
            self.assertEqual(KeyScanError(member).args, (member.value,))
        self.assertLess(max(len(text) for text in texts), MIN_KEY)

    # keyless_entry refuses keys under MIN_KEY_BYTES; the value is fixed here.
    def test_m1_min_key_bytes_is_48_and_exact_length_key_hits(self) -> None:
        self.assertEqual(vm_keyscan.MIN_KEY_BYTES, MIN_KEY)
        self.assertFalse(hasattr(ErrorClass, "KEY_IN_OUTPUT_VOCABULARY"))
        exact = b"y" * MIN_KEY
        self.assertTrue(self._matcher(exact).matches(b"k=" + exact + b"\n"))

    # E1: keep the leading space in the first 24-byte window of an accepted key.
    def test_e1_leading_space_24_byte_key_hits(self) -> None:
        raw_key = b" " + (b"Z" * 23) + (b"Y" * 24)
        self.assertEqual(len(raw_key), MIN_KEY)
        with vm_keyscan._KeyMatcher(raw_key) as matcher:
            self.assertTrue(matcher.matches(raw_key[:WINDOW]))
            self.assertFalse(matcher.matches(raw_key[1:WINDOW]))
        self.assertFalse(hasattr(vm_keyscan, "_KEY_WHITESPACE"))
        # Only a single trailing LF or CRLF is removed.
        for ending in (b"", b"\n", b"\r\n"):
            with self.subTest(ending=ending):
                key, _ = self._read_key(raw_key + ending)
                self.assertEqual(key, raw_key)
                with vm_keyscan._KeyMatcher(key) as matcher:
                    self.assertTrue(matcher.matches(raw_key))
                    self.assertTrue(matcher.matches(raw_key[:WINDOW]))
                    # Leading space is part of the key: 23 Z bytes alone must not hit.
                    self.assertFalse(matcher.matches(raw_key[1:WINDOW]))
                    self.assertFalse(matcher.matches(b"Z" * 23))

    # E1: a trailing space, a bare CR and an extra newline stay in the key.
    def test_e1_trailing_space_bare_cr_and_extra_newline_stay_in_key(self) -> None:
        for raw_key in ((b"Z" * (MIN_KEY - 1)) + b" ", (b"Z" * (MIN_KEY - 1)) + b"\r"):
            with self.subTest(key=raw_key):
                key, _ = self._read_key(raw_key)
                self.assertEqual(key, raw_key)
                with vm_keyscan._KeyMatcher(key) as matcher:
                    self.assertTrue(matcher.matches(raw_key))
        self.assertEqual(self._read_key(b"\n\n"), (bytearray(b"\n"), None))
        self.assertEqual(self._read_key(b"\r\n"), (None, ErrorClass.KEY_FILE_EMPTY))

    # N1: a key equal to an error class value, or to the text around one, hits.
    def test_n1_key_equal_to_error_class_text_hits(self) -> None:
        keys = [b"hit_count=1, file_count=1, error_class='key_in_output_vocabulary')"]
        for member in ErrorClass:
            count = 1 if member == ErrorClass.NON_REGULAR_ENTRY else 0
            text, record = _result_texts("error", count, count, member.value)
            keys.append(text.encode("ascii")[-MIN_KEY:])
            keys.append(record.encode("ascii")[1:1 + MIN_KEY])
        texts = _error_texts()
        for key in keys:
            with self.subTest(key=key):
                self.assertGreaterEqual(len(key), MIN_KEY)
                self.assertTrue(self._matcher(key).matches(b"k=" + key + b"\n"))
                for text in texts:
                    self.assertNotIn(key, text.encode("ascii"))

    # N3: a digit-only key of adequate length matches as is.
    def test_n3_digit_only_key_matches_normally(self) -> None:
        key = "".join(str(index % 10) for index in range(MIN_KEY)).encode("ascii")
        matcher = self._matcher(key)
        self.assertTrue(matcher.matches(b"k=" + key + b"\n"))
        self.assertFalse(matcher.matches(b"k=0\n"))
        self.assertFalse(matcher.matches(b"k=" + key[:WINDOW - 1] + b"\n"))
        # F1: a 24-byte-or-longer contiguous prefix hits.
        self.assertTrue(matcher.matches(b"k=" + key[:31] + b"\n"))

    # Property: every fixed word of the module (identifiers, literals and the
    # text around them) works as a key - padded to MIN_KEY_BYTES or as a
    # MIN_KEY_BYTES window of the text holding it - and is in no error text.
    def test_m1_property_module_words_as_key_hit(self) -> None:
        source = Path(vm_keyscan.__file__).read_text(encoding="utf-8")
        words = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", source))
        words.update(_REMOVED_SCANNER_WORDS)
        words.update(member.value for member in ErrorClass)
        words.update(member.name for member in ErrorClass)
        words.update(("clean", "hit", "error", "KeyScanResult(withheld)"))
        texts = {"KeyScanResult(withheld)"}
        for fields in (
            ("hit", 1, 1),
            ("clean", 0, 1),
            ("error", 0, 0, "walk_error"),
            ("error", 1, 2, "unreadable_file"),
            ("error", 1, 1, "non_regular_entry"),
            ("error", 0, 0, "invalid_paths"),
            ("error", 0, 0, "key_too_short"),
        ):
            texts.update(_result_texts(*fields))
        for text in texts:
            words.update(re.findall(r"\w+|[^\w\s]+", text))

        windows = set()
        keys = set()
        for word in words:
            raw = word.encode("ascii")
            keys.add(raw + b"#" * (MIN_KEY - len(raw)))
            for text in texts:
                windows.update(self._windows(text.encode("ascii"), raw))
        self.assertGreater(len(windows), 100)
        keys.update(windows)
        self.assertGreaterEqual(len(keys), 1220)  # Distinct keys before removing the scanner.
        error_texts = [text.encode("ascii") for text in _error_texts()]
        for key in sorted(keys):
            self.assertGreaterEqual(len(key), MIN_KEY)
            loaded, _ = self._read_key(key + b"\n")
            self.assertEqual(loaded, key)
            with vm_keyscan._KeyMatcher(loaded) as matcher:
                self.assertTrue(matcher.matches(b"k=" + key + b"\n"), msg=key)
                self.assertFalse(matcher.matches(b"ok\n"), msg=key)
            for text in error_texts:
                self.assertNotIn(key, text)

    @staticmethod
    def _windows(text: bytes, word: bytes):
        size = max(MIN_KEY, len(word))
        found = set()
        start = text.find(word)
        while start != -1:
            low = max(0, start + len(word) - size)
            high = min(start, len(text) - size)
            for begin in {low, high, (low + high) // 2}:
                if 0 <= begin <= len(text) - size:
                    window = text[begin:begin + size]
                    if window == window.strip():
                        found.add(window)
            start = text.find(word, start + 1)
        return found

    # M5: what _read_key_fd itself decides about a key file.
    def test_m5_read_key_fd_failures_have_matching_error_class(self) -> None:
        self.assertEqual(self._read_key(b""), (None, ErrorClass.KEY_FILE_EMPTY))
        self.assertEqual(self._read_key(b"\n"), (None, ErrorClass.KEY_FILE_EMPTY))
        # Whitespace is kept; the minimum length is the caller's check.
        self.assertEqual(self._read_key(b"   \r\n\t\n"), (bytearray(b"   \r\n\t"), None))
        path = os.path.join(self.root, "gateway.key")
        Path(path).write_bytes(self.fake_key_bytes)
        fd = os.open(path, os.O_WRONLY)
        self.assertEqual(vm_keyscan._read_key_fd(fd), (None, ErrorClass.KEY_FILE_UNREADABLE))
        with self.assertRaises(OSError):
            os.fstat(fd)
        # Control: a 0400 key file works.
        os.chmod(path, 0o400)
        key, error = vm_keyscan._read_key_fd(os.open(path, os.O_RDONLY))
        self.assertIsNone(error)
        with vm_keyscan._KeyMatcher(key) as matcher:
            self.assertTrue(matcher.matches(b"k=" + self.fake_key_bytes + b"\n"))


class TestVmKeyscanBehaviour(_KeyscanTestBase):
    # K1: a planted fake key is found whatever text surrounds it.
    def test_k1_planted_key_hits(self) -> None:
        key = self.fake_key_bytes
        matcher = self._matcher(key)
        for payload in (
            b"start\ntoken=" + key + b"\nend\n",
            b"leaked:" + key + b"\n",
            b"token=" + key + b"\n",
            b"leaked=" + key + b"\n",
            b"external=" + key + b"\n",
            b"k=" + key + b"\n",
            b"t=" + key + b"\n",
        ):
            with self.subTest(payload=payload):
                self.assertTrue(matcher.matches(payload))
        self.assertTrue(self._stream_hit(matcher, key + (b"C" * (CHUNK_SIZE + 64))))
        for payload in (
            b'{"task":"k1"}\n',
            b"diff --git a/x b/x\n",
            b"safe content\n",
            b"clean\n",
            b"ok\n",
        ):
            with self.subTest(payload=payload):
                self.assertFalse(matcher.matches(payload))

    # K2: key split across a 1 MiB chunk boundary is found.
    def test_k2_key_split_across_1mib_chunk_boundary(self) -> None:
        key = self.fake_key_bytes
        matcher = self._matcher(key)
        for offset in (CHUNK_SIZE - 5, CHUNK_SIZE - 1, CHUNK_SIZE - (len(key) - 1)):
            with self.subTest(offset=offset):
                self.assertTrue(
                    self._stream_hit(matcher, (b"A" * offset) + key + (b"B" * 256))
                )

        # Negative control: partial key prefix shorter than 24 bytes straddling 1 MiB stays clean.
        lead = b"A" * (CHUNK_SIZE - 4)
        self.assertFalse(self._stream_hit(matcher, lead + key[:WINDOW - 1] + (b"Z" * 128)))
        # F1: a 24-byte prefix straddling 1 MiB hits.
        self.assertTrue(self._stream_hit(matcher, lead + key[:WINDOW] + (b"Z" * 128)))

        # Edge case: shortest accepted key split at every offset around 1 MiB.
        min_key = b"Q" * (MIN_KEY - 1) + b"R"
        min_matcher = self._matcher(min_key)
        for split in range(1, MIN_KEY):
            with self.subTest(split=split):
                self.assertTrue(
                    self._stream_hit(
                        min_matcher, (b"x" * (CHUNK_SIZE - split)) + min_key + b"x"
                    )
                )

    # K3: a path holding the key is a hit, also when the key spans separators.
    def test_k3_path_containing_key_hits(self) -> None:
        key = self.fake_key_bytes
        matcher = self._matcher(key)
        for path in (
            b"trace-" + key + b".log",
            b"dir-" + key,
            b"dir-" + key + b"/clean.txt",
            b"dir-" + key + b"/leaked.txt",
            b"n-" + key,
            b"direct-" + key + b".json",
        ):
            with self.subTest(path=path):
                self.assertTrue(matcher.matches(path))
        for payload in (b"body=" + key + b"\n", b"body=" + key):
            self.assertTrue(matcher.matches(payload))
        for payload in (b"clean body\n", b"clean\n", b"{}\n"):
            self.assertFalse(matcher.matches(payload))
        slash_key = b"synth-dir-name/synth-middle-dir-name/synth-leaf-name"
        slash_matcher = self._matcher(slash_key)
        self.assertTrue(slash_matcher.matches(slash_key))
        self.assertFalse(slash_matcher.matches(b"clean\n"))

    # A Git blob of a symlink holds the target bytes.
    def test_link_target_bytes_hit(self) -> None:
        matcher = self._matcher(self.fake_key_bytes)
        self.assertTrue(matcher.matches(b"missing/" + self.fake_key_bytes + b"/other"))

    # K5: too large a key, and descriptors that are not regular files.
    def test_k5_key_too_large_or_not_regular_gives_no_key(self) -> None:
        self.assertEqual(
            self._read_key(b"k" * (CHUNK_SIZE + 1)), (None, ErrorClass.KEY_FILE_TOO_LARGE)
        )
        fifo = os.path.join(self.root, "fifo.key")
        os.mkfifo(fifo, 0o600)
        for path, expected in (
            (self.root, ErrorClass.KEY_FILE_UNREADABLE),
            (fifo, ErrorClass.KEY_FILE_EMPTY),
        ):
            with self.subTest(expected=expected):
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                self.assertEqual(vm_keyscan._read_key_fd(fd), (None, expected))
                with self.assertRaises(OSError):
                    os.fstat(fd)

    # K6: ordinary artifact names and bodies stay clean.
    def test_k6_clean_artifacts_stay_clean(self) -> None:
        sentinel_body = "SENTINEL_ARTIFACT_CONTENT_NEVER_ECHO"
        artifact_files = {
            "patch.diff": f"diff --git a/a b/a\n+{sentinel_body}\n",
            "run.json": f'{{"status":"ok","note":"{sentinel_body}"}}\n',
            "ledger.jsonl": f'{{"type":"receipt","note":"{sentinel_body}"}}\n',
            "spec.json": f'{{"goal":"{sentinel_body}"}}\n',
            "tarball_base.tar.gz": f"tarball-base-{sentinel_body}",
            "tarball_staged.tar.gz": f"tarball-staged-{sentinel_body}",
            os.path.join("logs", "writer.log"): f"writer-log-{sentinel_body}\n",
        }
        matcher = self._matcher(self.fake_key_bytes)
        for rel_path, body in artifact_files.items():
            with self.subTest(path=rel_path):
                self.assertFalse(matcher.matches(os.fsencode(rel_path)))
                self.assertFalse(matcher.matches(body.encode("utf-8")))

    # K7: reading and matching run in process; the key never enters argv or env.
    def test_k7_in_process_no_subprocess_and_key_never_in_argv_or_env(self) -> None:
        argv_before = list(sys.argv)
        env_before = dict(os.environ)
        spawn = mock.Mock(side_effect=AssertionError("unexpected subprocess call"))
        with ExitStack() as stack:
            for name in ("Popen", "run", "call", "check_call", "check_output"):
                stack.enter_context(mock.patch.object(subprocess, name, spawn))
            stack.enter_context(mock.patch.object(os, "system", spawn))
            key, _ = self._read_key(self.fake_key_bytes + b"\n")
            self.assertEqual(key, self.fake_key_bytes)
            with vm_keyscan._KeyMatcher(key) as matcher:
                self.assertFalse(matcher.matches(b"safe\n"))
                self.assertTrue(matcher.matches(b"val=" + self.fake_key_bytes + b"\n"))
        spawn.assert_not_called()
        self.assertEqual(sys.argv, argv_before)
        self.assertEqual(dict(os.environ), env_before)
        self.assertFalse(any(self.fake_key in arg for arg in sys.argv))
        self.assertFalse(
            any(self.fake_key in k or self.fake_key in v for k, v in os.environ.items())
        )
        self.assertFalse(hasattr(vm_keyscan, "subprocess"))


class TestVmKeyscanVariants(_KeyscanTestBase):
    """F1/A2: deterministic variant matching over contents, names and symlink targets."""

    @staticmethod
    def _variant_key() -> bytes:
        # 50-byte synthetic fixture whose base64 contains both '+' and '/' at all 3 alignments,
        # whose hex contains a-f, and which splits cleanly into two >= 24-byte disjoint pieces.
        return b"synth-f1-fixture-01-~?~?~?-middle-piece-~?~?~?-end"

    def test_f1_all_variants_and_alignments_hit(self) -> None:
        key = self._variant_key()
        self.assertEqual(len(key), 50)
        matcher = self._matcher(key)

        cases = []
        for align in (0, 1, 2):
            prefix = b"PQ"[:align]
            suffix = b"Z" if (len(key) + align) % 3 == 0 else b""
            std_padded = base64.b64encode(prefix + key + suffix)
            url_padded = base64.urlsafe_b64encode(prefix + key + suffix)
            self.assertTrue(std_padded.endswith(b"="))
            self.assertNotEqual(std_padded, url_padded)
            cases.append((f"b64-std-align{align}-padded", std_padded))
            cases.append((f"b64-std-align{align}-unpadded", std_padded.rstrip(b"=")))
            cases.append((f"b64-url-align{align}-padded", url_padded))
            cases.append((f"b64-url-align{align}-unpadded", url_padded.rstrip(b"=")))
        hex_lo = binascii.hexlify(key)
        hex_hi = hex_lo.upper()
        self.assertNotEqual(hex_lo, hex_hi)
        cases.extend([
            ("hex-lower", hex_lo),
            ("hex-upper", hex_hi),
            ("reversed", key[::-1]),
            ("utf16-le", key.decode("utf-8").encode("utf-16-le")),
            ("utf16-be", key.decode("utf-8").encode("utf-16-be")),
            ("substring-24", key[7:31]),
        ])

        for label, payload in cases:
            with self.subTest(variant=label):
                self.assertTrue(matcher.matches(b"hdr:" + payload + b":ftr"))

    def test_f1_split_copy_hits_each_piece(self) -> None:
        key = self._variant_key()
        matcher = self._matcher(key)
        part_a, part_b = key[:25], key[25:]
        self.assertGreaterEqual(len(part_a), WINDOW)
        self.assertGreaterEqual(len(part_b), WINDOW)
        self.assertTrue(matcher.matches(b"a=" + part_a + b"\n"))
        self.assertTrue(matcher.matches(b"b=" + part_b + b"\n"))

    def test_f1_negative_unrelated_base64_and_short_substring_stay_clean(self) -> None:
        key = self._variant_key()
        matcher = self._matcher(key)
        unrelated_b64 = base64.b64encode(b"completely-unrelated-payload-bytes-for-negative-control-1234567890")
        short_sub = key[4 : 4 + WINDOW - 1]
        self.assertEqual(len(short_sub), WINDOW - 1)
        self.assertFalse(matcher.matches(unrelated_b64 + b"\n" + unrelated_b64.rstrip(b"=") + b"\n"))
        self.assertFalse(matcher.matches(b"prefix:" + short_sub + b":suffix\n"))

    def test_f1_variants_in_filename_and_symlink_target_hit(self) -> None:
        key = self._variant_key()
        matcher = self._matcher(key)
        b64_url = base64.urlsafe_b64encode(key).rstrip(b"=")
        self.assertTrue(matcher.matches(b"f-" + binascii.hexlify(key) + b".txt"))
        self.assertFalse(matcher.matches(b"clean body\n"))
        self.assertTrue(matcher.matches(b"missing/" + b64_url + b"/end"))

    def test_f1_variant_straddling_1mib_boundary_and_large_key_sliding_window(self) -> None:
        key = self._variant_key()
        # Place hex (100 bytes > len(key)) across the 1 MiB chunk boundary.
        body = (b"A" * (CHUNK_SIZE - 50)) + binascii.hexlify(key) + b"B"
        self.assertTrue(self._stream_hit(self._matcher(key), body))

        # Large key (> 512 bytes) exercises the anchor-indexed sliding window path.
        big_key = bytes(65 + ((i * 17 + i // 26) % 26) for i in range(700))
        big_matcher = self._matcher(big_key)
        self.assertTrue(big_matcher.matches(b"0123456" + big_key[333:357] + b"789"))
        self.assertFalse(big_matcher.matches(b"0123456" + big_key[333:356] + b"789"))


def _synthetic_long_key(length: int = 108) -> bytes:
    """Build a deterministic >=107-byte synthetic key with '+' and '/' in base64 at all 3 alignments."""
    buf = bytearray(b"synth-h1-")
    idx = 0
    while len(buf) < length:
        buf.extend(f"{idx:02x}~?~?~?".encode("ascii"))
        idx += 1
    return bytes(buf[:length])


def _wrap_bytes(data: bytes, width: int, sep: bytes = b"\n") -> bytes:
    return sep.join(data[i : i + width] for i in range(0, len(data), width)) + sep


class TestVmKeyscanH1WrappedAndFragments(_KeyscanTestBase):
    """H1/A2/A4: wrapped encodings, encoded >=24-byte fragments, chunk overlap and negative controls."""

    def test_keyscan_encoded_windows_across_chunk_boundary(self) -> None:
        key = _synthetic_long_key(108)
        matcher = self._matcher(key)
        wide = key[33:45].decode("ascii").encode("utf-16-le")
        wrapped = _wrap_bytes(base64.b64encode(key[6:30]), 16, b" " * 4096).rstrip()
        payloads = (
            wide,
            base64.b64encode(wide),
            key[9:33][::-1].hex(":").encode("ascii"),
            base64.b64encode(key[6:30]).decode("ascii").encode("utf-16-be"),
            wrapped.decode("ascii").encode("utf-16-le"),
        )
        for index, payload in enumerate(payloads):
            with self.subTest(index=index):
                prefix = b"!" * (CHUNK_SIZE - len(payload) // 2)
                self.assertTrue(self._stream_hit(matcher, prefix + payload))

    def test_h1_wrapped_and_fragment_variants_on_107_and_108_byte_keys(self) -> None:
        for key_len in (107, 108):
            key = _synthetic_long_key(key_len)
            self.assertEqual(len(key), key_len)
            matcher = self._matcher(key)
            hex_full = binascii.hexlify(key)
            hex_30 = binascii.hexlify(key[10:40])
            b64_40 = base64.b64encode(key[10:50])
            b64_40_url = base64.urlsafe_b64encode(b"P" + key[10:50]).rstrip(b"=")
            b64_24_al2 = base64.b64encode(b"PQ" + key[20:44]).rstrip(b"=")
            b64_60 = base64.b64encode(key[10:70])
            hex_60 = binascii.hexlify(key[10:70])

            cases = [
                ("b64-wrap-76", base64.encodebytes(key)),
                ("b64-wrap-64", _wrap_bytes(base64.b64encode(key), 64)),
                ("b64-url-wrap-64", _wrap_bytes(base64.urlsafe_b64encode(key), 64, b"\r\n")),
                ("hex-xxd-60", _wrap_bytes(hex_full, 60)),
                ("hex-upper-xxd-60", _wrap_bytes(hex_full.upper(), 60)),
                ("hex-space-separated", b" ".join(hex_full[i : i + 2] for i in range(0, len(hex_full), 2))),
                ("hex-slice-10-40", hex_30),
                ("hex-30b-newline-split", hex_30[:29] + b"\n" + hex_30[29:]),
                ("b64-40b-fragment", b64_40),
                ("b64-url-40b-align1-unpadded", b64_40_url),
                ("b64-24b-align2-unpadded", b64_24_al2),
                ("rev-30b-fragment", key[10:40][::-1]),
                ("b64-60b-slice", b64_60),
                ("hex-60b-slice", hex_60),
            ]
            with vm_keyscan._KeyMatcher(key) as direct:
                for label, payload in cases:
                    with self.subTest(key_len=key_len, case=label):
                        self.assertTrue(direct.matches(payload))
                        self.assertTrue(matcher.matches(payload))
                        self.assertTrue(matcher.matches(b"hdr\n" + payload + b"\nftr\n"))

    def test_h1_whitespace_stripped_chunk_overlap_across_1mib_boundary(self) -> None:
        key = _synthetic_long_key(108)
        matcher = self._matcher(key)
        hex_24 = binascii.hexlify(key[10:34])
        # Split a 48-char hex window right across the 1 MiB chunk boundary with 4096 spaces in between.
        hex_spaced = (
            (b"Z" * (CHUNK_SIZE - 24 - 2048))
            + hex_24[:24]
            + (b" \t\r\n" * 1024)
            + hex_24[24:]
            + b"Z"
        )
        b64_24 = base64.b64encode(b"PQ" + key[20:44]).rstrip(b"=")
        b64_wrapped = (
            (b"!" * (CHUNK_SIZE - 18 - 1024))
            + b64_24[:18]
            + (b"\n" * 2048)
            + b64_24[18:]
            + b"!"
        )
        for label, body in (("hex-spaced-1mib", hex_spaced), ("b64-wrapped-1mib", b64_wrapped)):
            with self.subTest(case=label):
                self.assertTrue(self._stream_hit(matcher, body))

    def test_h1_a4_negative_controls_stay_clean(self) -> None:
        key = _synthetic_long_key(108)
        matcher = self._matcher(key)
        unrelated = b"unrelated-synthetic-corpus-payload-for-wrapped-base64-negative-control-" * 3
        short_23 = key[10:33]
        self.assertEqual(len(short_23), WINDOW - 1)
        rand_23 = bytes((i * 29 + 17) % 256 for i in range(23))
        hex_23 = binascii.hexlify(short_23)
        controls = [
            ("unrelated-b64", base64.b64encode(unrelated)),
            ("unrelated-b64-wrap-76", base64.encodebytes(unrelated)),
            ("unrelated-b64-wrap-64", _wrap_bytes(base64.b64encode(unrelated), 64)),
            ("short-23-raw", short_23),
            ("short-23-rev", short_23[::-1]),
            ("short-23-hex", hex_23),
            ("short-23-hex-spaced", b" ".join(hex_23[i : i + 2] for i in range(0, len(hex_23), 2))),
            ("short-23-b64-al0", base64.b64encode(short_23)),
            ("short-23-b64-al1", base64.b64encode(b"!" + short_23).rstrip(b"=")),
            ("short-23-b64-al2", base64.b64encode(b"!!" + short_23).rstrip(b"=")),
            ("short-23-b64-url-al2", base64.urlsafe_b64encode(b"!!" + short_23).rstrip(b"=")),
            ("random-23-raw-and-b64", rand_23 + b"\n" + base64.encodebytes(rand_23)),
        ]
        with vm_keyscan._KeyMatcher(key) as direct:
            for label, payload in controls:
                with self.subTest(control=label):
                    self.assertFalse(direct.matches(payload))
                    self.assertFalse(matcher.matches(payload))
                    self.assertFalse(matcher.matches(b"hdr:\n" + payload + b"\n:ftr\n"))


if __name__ == "__main__":
    unittest.main()
