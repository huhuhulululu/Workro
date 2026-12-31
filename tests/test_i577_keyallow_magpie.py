"""Regression tests for Issue 577 Card 1: Magpie groups parser + doctor catalog parse check."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import unittest

from tests import config_test_dir
from tests._helpers_doctor import DoctorTestBase
from tests.test_keyallow import SAMPLE_LANES_CFG, _make_fake_runner, _write_config_dir

from workro import keyallow


class TestMagpieGroupsParserP0AndD2(unittest.TestCase):
    """P0-0 (note sub-lines/footers), D2-01 (paren-aware split), D2-02 (4 Magpie decorations)."""

    def test_p0_0_indented_note_sublines_and_footers_do_not_void_catalog(self) -> None:
        stdout = (
            "  Primary Pool   group/primary   order · stays turn   gw/codex/model-x\n"
            "    note: primary coding route for default tasks\n"
            "      extra wrapped continuation detail\n"
            "  Note Lower     group/lower     smart                gw/grok/model-y\n"
            "  note: two-space note sub-line\n"
            "  Backup Pool    auto/backup     fast · stays turn    gw/cursor/model-z\n"
            "\n"
            "  removed: auto-old, group/stale · magpie group restore <id> brings one back\n"
            '    (each is a {"hidden": true} record in providers.json that keeps it removed; deleting the record brings it back)\n'
            "  found groups are off · magpie group auto on brings them back\n"
        )
        catalog = keyallow.parse_groups_output(stdout)
        self.assertIsNotNone(catalog)
        assert catalog is not None
        self.assertEqual(len(catalog.groups), 3)
        self.assertEqual(
            catalog.status_map(),
            {
                ("gw", "codex", "model-x", None): True,
                ("gw", "grok", "model-y", None): True,
                ("gw", "cursor", "model-z", None): True,
            },
        )
        self.assertEqual(catalog.degraded_groups, ())
        self.assertEqual(catalog.degraded_routes, ())
        self.assertEqual(catalog.degraded_member_count, 0)

    def test_p0_0_footer_without_blank_line_is_skipped(self) -> None:
        stdout = (
            "  Primary Pool   group/primary   smart   gw/codex/model-x\n"
            "  found groups are off · magpie group auto on brings them back\n"
        )
        catalog = keyallow.parse_groups_output(stdout)
        self.assertIsNotNone(catalog)
        assert catalog is not None
        self.assertEqual(catalog.status_map(), {("gw", "codex", "model-x", None): True})

    def test_p0_0_guards_reject_leading_note_or_interior_blank_or_garbage(self) -> None:
        bad_cases = (
            "    note: orphan note before any group\n"
            "  Group A   group/a   smart   gw/codex/model-x\n",
            "  Group A   group/a   smart   gw/codex/model-x\n\n"
            "  Group B   group/b   smart   gw/grok/model-y\n",
            "  Group A   group/a   smart   gw/codex/model-x\n"
            "  unrecognized two-space garbage line\n",
            "  Group A   group/a   smart   gw/codex/model-x\n\n"
            "  unrecognized footer garbage\n",
        )
        for text in bad_cases:
            with self.subTest(text=text):
                self.assertIsNone(keyallow.parse_groups_output(text))

    def test_p0_0_group_named_note_prefix_contradiction_still_fails_closed(self) -> None:
        stdout = (
            "  Primary Pool   group/primary   smart   gw/codex/model-x\n"
            "  note: backup   group/backup    smart   gw/codex/model-x (not served: Provider is off)\n"
        )
        self.assertIsNone(keyallow.parse_groups_output(stdout))

    def test_p0_0_group_named_note_or_footer_prefix_with_unique_route_is_parsed(self) -> None:
        stdout = (
            "  Primary Pool   group/primary   smart   gw/codex/model-x\n"
            "  note: backup   group/backup    smart   gw/grok/model-y\n"
            "  removed: old   group/old       smart   gw/cursor/model-z\n"
            "    note: real indented note still skipped\n"
            "  note: two-space note still skipped\n"
            "\n"
            "  found groups are off · magpie group auto on brings them back\n"
        )
        catalog = keyallow.parse_groups_output(stdout)
        self.assertIsNotNone(catalog)
        assert catalog is not None
        self.assertEqual([g.display_name for g in catalog.groups], ["Primary Pool", "note: backup", "removed: old"])
        self.assertEqual([g.group_id for g in catalog.groups], ["group/primary", "group/backup", "group/old"])
        self.assertEqual(
            catalog.status_map(),
            {
                ("gw", "codex", "model-x", None): True,
                ("gw", "grok", "model-y", None): True,
                ("gw", "cursor", "model-z", None): True,
            },
        )
        self.assertEqual(catalog.degraded_groups, ())
        self.assertEqual(catalog.degraded_routes, ())
        self.assertEqual(catalog.degraded_member_count, 0)

    def test_p0_0_group_named_note_prefix_degraded_or_after_blank_not_silently_skipped(self) -> None:
        degraded_stdout = (
            "  Primary Pool   group/primary   smart   gw/codex/model-x\n"
            "  note: backup   group/backup    smart   gw/grok/model-y (future-flag)\n"
        )
        catalog = keyallow.parse_groups_output(degraded_stdout)
        self.assertIsNotNone(catalog)
        assert catalog is not None
        self.assertEqual(catalog.status_map(), {("gw", "codex", "model-x", None): True})
        self.assertEqual(catalog.degraded_groups, ("group/backup",))
        self.assertEqual(catalog.degraded_routes, (("gw", "grok", "model-y", None),))
        self.assertEqual(catalog.degraded_member_count, 1)

        post_blank_stdout = (
            "  Primary Pool   group/primary   smart   gw/codex/model-x\n"
            "\n"
            "  note: backup   group/backup    smart   gw/grok/model-y\n"
        )
        self.assertIsNone(keyallow.parse_groups_output(post_blank_stdout))

    def test_p0_0_four_space_table_shaped_row_rejected_and_never_allows_served(self) -> None:
        codex_repro = (
            "  Primary Pool   group/primary   smart   gw/codex/model-x\n"
            "    Backup   group/backup   smart   gw/codex/model-x (not served: Provider is off)\n"
        )
        self.assertIsNone(keyallow.parse_groups_output(codex_repro))

        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc={"gateway_cmd": "/opt/workro-example/bin/gw", "gateway_prefix": "gw"},
                map_doc={"lanes": {"codex": "codex"}},
            )
            rows = keyallow.collect_key_allow(
                [{"lane": "codex", "account": "acct-a1"}],
                lanes_cfg=SAMPLE_LANES_CFG,
                rated_models={"codex": ["model-x"]},
                config_dir=cfg_dir,
                runner=_make_fake_runner(rc=0, stdout=codex_repro),
            )
        self.assertEqual(
            rows,
            [{"key": "gateway", "account": "acct-a1", "model": "model-x", "allowed": None, "why": "unknown"}],
        )

        other_bad_indented_rows = (
            (
                "  Primary Pool   group/primary   smart   gw/codex/model-x\n"
                "      Backup   auto/backup   smart   gw/codex/model-x (not served: Provider is off)\n"
            ),
            (
                "  Primary Pool   group/primary   smart   gw/codex/model-x\n"
                "   note: backup   group/backup   smart   gw/codex/model-x (not served: Provider is off)\n"
            ),
            (
                "  Primary Pool   group/primary   smart   gw/codex/model-x\n"
                "    Backup   group/backup   smart   gw/codex/model-x   ← Codex\n"
            ),
            (
                "  Primary Pool   group/primary   smart   gw/codex/model-x\n"
                "    Backup   group/backup   smart   gw/codex/model-x   extra-col\n"
            ),
            (
                "  Primary Pool   group/primary   smart   gw/codex/model-x\n"
                "    Backup   group//bad   smart   gw/codex/model-x (not served: Provider is off)\n"
            ),
            (
                "  Primary Pool   group/primary   smart   gw/codex/model-x\n"
                "    Backup   group/backup   bad_mode 99x   gw/codex/model-x\n"
            ),
            (
                "  Primary Pool   group/primary   smart   gw/codex/model-x\n"
                "    Backup   group/backup   gw/codex/model-x (not served: Provider is off)\n"
            ),
            (
                "  Primary Pool   group/primary   smart   gw/codex/model-x\n"
                "\n"
                "    Backup   group/backup   smart   gw/codex/model-x (not served: Provider is off)\n"
            ),
            (
                "  Primary Pool   group/primary   smart   gw/codex/model-x\n"
                "  note: backup   group/backup   smart   gw/codex/model-x   extra-col\n"
            ),
        )
        for bad_stdout in other_bad_indented_rows:
            with self.subTest(bad_stdout=bad_stdout):
                self.assertIsNone(keyallow.parse_groups_output(bad_stdout))

    def test_p0_0_plain_four_space_note_continuations_still_parse_cleanly(self) -> None:
        stdout = (
            "  Primary Pool   group/primary   smart   gw/codex/model-x\n"
            "    note: see group/backup smart fallback for gw/codex/model-x details\n"
            "    plain continuation line without table columns\n"
            "      deeper wrapped note.  second sentence in prose.\n"
        )
        catalog = keyallow.parse_groups_output(stdout)
        self.assertIsNotNone(catalog)
        assert catalog is not None
        self.assertEqual(catalog.status_map(), {("gw", "codex", "model-x", None): True})
        self.assertEqual(catalog.degraded_groups, ())
        self.assertEqual(catalog.degraded_routes, ())
        self.assertEqual(catalog.degraded_member_count, 0)

    def test_d2_01_paren_aware_split_preserves_not_exposed_middle_dot(self) -> None:
        stdout = (
            "  Coding Pool   group/coding   order · stays turn   "
            "gw/codex/gpt-5.4 (not served: not exposed · magpie provider models codex +gpt-5.4) → "
            "gw/openai/gpt-5.4:high · "
            "gw/anthropic/claude-v (not served: Provider (a · b → c) is off)\n"
        )
        catalog = keyallow.parse_groups_output(stdout)
        self.assertIsNotNone(catalog)
        assert catalog is not None
        self.assertEqual(len(catalog.groups), 1)
        members = catalog.groups[0].members
        self.assertEqual(len(members), 3)
        self.assertEqual(members[0].provider, "codex")
        self.assertEqual(members[0].model, "gpt-5.4")
        self.assertFalse(members[0].served)
        self.assertEqual(
            members[0].not_served_reason,
            "not exposed · magpie provider models codex +gpt-5.4",
        )
        self.assertEqual(members[1].provider, "openai")
        self.assertTrue(members[1].served)
        self.assertEqual(members[2].provider, "anthropic")
        self.assertFalse(members[2].served)
        self.assertEqual(members[2].not_served_reason, "Provider (a · b → c) is off")
        self.assertEqual(
            catalog.status_map(),
            {
                ("gw", "codex", "gpt-5.4", None): False,
                ("gw", "openai", "gpt-5.4", None): True,
                ("gw", "anthropic", "claude-v", None): False,
            },
        )

    def test_d2_02_all_four_magpie_group_decorations(self) -> None:
        stdout = (
            "  Manual Pick   group/manual   manual · stays turn · 1 rule            "
            "● gw/codex/model-x@256k:xhigh · gw/openai/model-x   ← Codex, Claude Code\n"
            "  Rule Router   group/rules    order · stays session · 3 rules         "
            "gw/grok/model-y · codex/* (3) · or/*:free (matches nothing)   ← Cursor\n"
            "  Pattern Only  group/pat      smart · 2 rules no member ready         "
            "re:zen/(a|b)-free (matches nothing)\n"
            "  Empty Used    group/empty    order no member ready                   "
            "← Codex\n"
        )
        catalog = keyallow.parse_groups_output(stdout)
        self.assertIsNotNone(catalog)
        assert catalog is not None
        self.assertEqual(len(catalog.groups), 4)
        self.assertEqual(catalog.groups[0].mode, "manual · stays turn · 1 rule")
        self.assertEqual(catalog.groups[1].mode, "order · stays session · 3 rules")
        self.assertEqual(catalog.groups[2].mode, "smart · 2 rules no member ready")
        self.assertEqual(catalog.groups[2].members, ())
        self.assertEqual(catalog.groups[3].members, ())
        self.assertEqual(
            catalog.status_map(),
            {
                ("gw", "codex", "model-x", "256k"): True,
                ("gw", "openai", "model-x", None): True,
                ("gw", "grok", "model-y", None): True,
            },
        )
        self.assertEqual(catalog.degraded_groups, ())
        self.assertEqual(catalog.degraded_routes, ())
        self.assertEqual(catalog.degraded_member_count, 0)

    def test_d2_02_negative_invalid_decorations_still_rejected(self) -> None:
        bad_lines = (
            "  Group A   group/a   smart              gw/codex/model-x   extra-col\n",
            "  Group A   group/a   smart              gw/codex/model-x   ←\n",
            "  Group A   group/a   smart              gw/codex/model-x   ←  Codex\n",
            "  Group A   group/a   order · 0 rules    gw/codex/model-x\n",
            "  Group A   group/a   123mode            gw/codex/model-x\n",
            "  Group A   group/a   smart              ●  gw/codex/model-x\n",
            "  Group A   group/a   smart              ● \n",
            "  Group A   group/a   smart              pat (0)\n",
            "  Group A   group/a   smart              gw/codex/model-x (disabled)\n",
            "  Group A   group/a   smart              codex/* (matches nothing)\n",
        )
        for line in bad_lines:
            with self.subTest(line=line):
                self.assertIsNone(keyallow.parse_groups_output(line))


class TestPerMemberAndPerGroupDegradation(unittest.TestCase):
    """Unparseable single member/group degrades only itself to unknown without nulling whole catalog."""

    def test_unparseable_member_degrades_only_affected_route_to_unknown(self) -> None:
        stdout = (
            "  Group A   group/a   order · stays turn   "
            "gw/codex/model-x → gw/openai/model-x (future-flag)\n"
            "  Group B   group/b   smart                gw/grok/model-y\n"
        )
        catalog = keyallow.parse_groups_output(stdout)
        self.assertIsNotNone(catalog)
        assert catalog is not None
        self.assertEqual(
            catalog.status_map(),
            {
                ("gw", "codex", "model-x", None): True,
                ("gw", "grok", "model-y", None): True,
            },
        )
        self.assertEqual(catalog.degraded_routes, (("gw", "openai", "model-x", None),))
        self.assertEqual(catalog.degraded_member_count, 1)

        lane_keys = keyallow.extract_lane_keys(SAMPLE_LANES_CFG)
        rows = keyallow.evaluate_key_allow(
            [
                {"lane": "codex", "account": "acct-a1"},
                {"lane": "grok", "account": "acct-b1"},
                {"lane": "openai", "account": "acct-f1"},
            ],
            catalog=catalog,
            lane_to_provider={"codex": "codex", "grok": "grok", "openai": "openai"},
            lane_keys=lane_keys,
            rated_models={"codex": ["model-x"], "grok": ["model-y"], "openai": ["model-x"]},
            gateway_prefix="gw",
        )
        by_lane = {(r["account"], r["model"]): (r["allowed"], r["why"]) for r in rows}
        self.assertEqual(
            by_lane,
            {
                ("acct-a1", "model-x"): (True, "served"),
                ("acct-b1", "model-y"): (True, "served"),
                ("acct-f1", "model-x"): (None, "unknown"),
            },
        )

    def test_unparseable_group_mode_degrades_only_that_group(self) -> None:
        stdout = (
            "  Group A   group/a   smart              gw/codex/model-x\n"
            "  Group B   group/b   unknown_mode 99x   gw/grok/model-y\n"
        )
        catalog = keyallow.parse_groups_output(stdout)
        self.assertIsNotNone(catalog)
        assert catalog is not None
        self.assertEqual(catalog.status_map(), {("gw", "codex", "model-x", None): True})
        self.assertEqual(catalog.degraded_groups, ("group/b",))
        self.assertEqual(catalog.degraded_routes, (("gw", "grok", "model-y", None),))

        lane_keys = keyallow.extract_lane_keys(SAMPLE_LANES_CFG)
        rows = keyallow.evaluate_key_allow(
            [
                {"lane": "codex", "account": "acct-a1"},
                {"lane": "grok", "account": "acct-b1"},
            ],
            catalog=catalog,
            lane_to_provider={"codex": "codex", "grok": "grok"},
            lane_keys=lane_keys,
            rated_models={"codex": ["model-x"], "grok": ["model-y"]},
            gateway_prefix="gw",
        )
        by_acct = {(r["account"], r["model"]): (r["allowed"], r["why"]) for r in rows}
        self.assertEqual(by_acct[("acct-a1", "model-x")], (True, "served"))
        self.assertEqual(by_acct[("acct-b1", "model-y")], (None, "unknown"))

    def test_degraded_route_overrides_same_route_served_elsewhere_fail_closed(self) -> None:
        stdout = (
            "  Group A   group/a   smart   gw/codex/model-x · gw/grok/model-y\n"
            "  Group B   group/b   smart   gw/codex/model-x (unknown-flag)\n"
        )
        catalog = keyallow.parse_groups_output(stdout)
        self.assertIsNotNone(catalog)
        assert catalog is not None
        self.assertNotIn(("gw", "codex", "model-x", None), catalog.status_map())
        self.assertEqual(catalog.status_map(), {("gw", "grok", "model-y", None): True})
        self.assertIn(("gw", "codex", "model-x", None), catalog.degraded_routes)

    def test_malformed_effort_suffix_never_lets_served_route_win_allowed_true(self) -> None:
        cases = (
            (
                "empty_effort_with_other_route",
                (
                    "  Group A   group/a   smart   gw/codex/model-x · gw/grok/model-y\n"
                    "  Group B   group/b   smart   gw/codex/model-x: (not served: Provider is off)\n"
                ),
                ("gw", "codex", "model-x", None),
                True,
            ),
            (
                "empty_effort_only_route",
                (
                    "  Group A   group/a   smart   gw/codex/model-x\n"
                    "  Group B   group/b   smart   gw/codex/model-x: (not served: Provider is off)\n"
                ),
                ("gw", "codex", "model-x", None),
                False,
            ),
            (
                "empty_effort_with_ctx",
                (
                    "  Group A   group/a   smart   gw/codex/model-x@256k · gw/grok/model-y\n"
                    "  Group B   group/b   smart   gw/codex/model-x@256k: (not served: Provider is off)\n"
                ),
                ("gw", "codex", "model-x", "256k"),
                True,
            ),
            (
                "double_colon_effort",
                (
                    "  Group A   group/a   smart   gw/codex/model-x · gw/grok/model-y\n"
                    "  Group B   group/b   smart   gw/codex/model-x:high:extra (not served: Provider is off)\n"
                ),
                ("gw", "codex", "model-x", None),
                True,
            ),
        )
        lane_keys = keyallow.extract_lane_keys(SAMPLE_LANES_CFG)
        for label, stdout, route_key, expect_grok_served in cases:
            with self.subTest(case=label):
                catalog = keyallow.parse_groups_output(stdout)
                if expect_grok_served:
                    self.assertIsNotNone(catalog)
                    assert catalog is not None
                    self.assertNotIn(route_key, catalog.status_map())
                    self.assertIn(route_key, catalog.degraded_routes)
                    self.assertEqual(catalog.status_map(), {("gw", "grok", "model-y", None): True})
                else:
                    self.assertIsNone(catalog)

                model_id = route_key[2] if route_key[3] is None else f"{route_key[2]}@{route_key[3]}"
                rows = keyallow.evaluate_key_allow(
                    [
                        {"lane": "codex", "account": "acct-a1"},
                        {"lane": "grok", "account": "acct-b1"},
                    ],
                    catalog=catalog,
                    lane_to_provider={"codex": "codex", "grok": "grok"},
                    lane_keys=lane_keys,
                    rated_models={"codex": [model_id], "grok": ["model-y"]},
                    gateway_prefix="gw",
                )
                by_acct = {(r["account"], r["model"]): (r["allowed"], r["why"]) for r in rows}
                self.assertEqual(by_acct[("acct-a1", model_id)], (None, "unknown"))
                if expect_grok_served:
                    self.assertEqual(by_acct[("acct-b1", "model-y")], (True, "served"))
                else:
                    self.assertEqual(by_acct[("acct-b1", "model-y")], (None, "unknown"))

        # Unidentifiable degraded member (e.g. malformed @ctx or garbage token) fails closed
        # only for that single group; sibling healthy groups remain served and allowed.
        for bad_member in (
            "gw/codex/model-x@ (not served: Provider is off)",
            "??? (not served: Provider is off)",
        ):
            with self.subTest(bad_member=bad_member):
                stdout = (
                    "  Group A   group/a   smart   gw/codex/model-x\n"
                    f"  Group B   group/b   smart   {bad_member}\n"
                )
                catalog = keyallow.parse_groups_output(stdout)
                self.assertIsNotNone(catalog)
                assert catalog is not None
                self.assertEqual([g.group_id for g in catalog.groups], ["group/a"])
                self.assertEqual(catalog.degraded_groups, ("group/b",))
                self.assertGreaterEqual(catalog.degraded_member_count, 1)
                self.assertEqual(catalog.status_map(), {("gw", "codex", "model-x", None): True})
                rows = keyallow.evaluate_key_allow(
                    [{"lane": "codex", "account": "acct-a1"}],
                    catalog=catalog,
                    lane_to_provider={"codex": "codex"},
                    lane_keys=lane_keys,
                    rated_models={"codex": ["model-x"]},
                    gateway_prefix="gw",
                )
                self.assertEqual(
                    rows,
                    [{"key": "gateway", "account": "acct-a1", "model": "model-x", "allowed": True, "why": "served"}],
                )
                # When the bad group is the only group in stdout, no healthy routes remain => None.
                only_bad = f"  Group B   group/b   smart   {bad_member}\n"
                self.assertIsNone(keyallow.parse_groups_output(only_bad))

    def test_unidentifiable_member_degrades_only_single_group_not_60_siblings(self) -> None:
        healthy_lines = [
            f"  Healthy {i:02d}   group/h-{i:02d}   smart   gw/codex/model-{i:02d}"
            for i in range(60)
        ]
        # Positive: one bad group with an unidentifiable member + an identifiable route
        # does not nuke the 60 healthy sibling groups, while failing closed on group/bad
        # and on any route identified on group/bad's row (even if also listed in healthy group).
        stdout = "\n".join(
            healthy_lines
            + [
                "  Bad Pool     group/bad    smart   gw/codex/model-00 · gw/grok/model-y · ??? (not served: off)",
            ]
        ) + "\n"
        catalog = keyallow.parse_groups_output(stdout)
        self.assertIsNotNone(catalog)
        assert catalog is not None
        self.assertEqual(len(catalog.groups), 60)
        self.assertNotIn("group/bad", [g.group_id for g in catalog.groups])
        self.assertEqual(catalog.degraded_groups, ("group/bad",))
        self.assertEqual(catalog.degraded_member_count, 1)
        self.assertIn(("gw", "codex", "model-00", None), catalog.degraded_routes)
        self.assertIn(("gw", "grok", "model-y", None), catalog.degraded_routes)
        status_map = catalog.status_map()
        self.assertNotIn(("gw", "codex", "model-00", None), status_map)
        self.assertNotIn(("gw", "grok", "model-y", None), status_map)
        for i in range(1, 60):
            self.assertIs(status_map[("gw", "codex", f"model-{i:02d}", None)], True)

        lane_keys = keyallow.extract_lane_keys(SAMPLE_LANES_CFG)
        rows = keyallow.evaluate_key_allow(
            [
                {"lane": "codex", "account": "acct-a1"},
                {"lane": "grok", "account": "acct-b1"},
            ],
            catalog=catalog,
            lane_to_provider={"codex": "codex", "grok": "grok"},
            lane_keys=lane_keys,
            rated_models={"codex": ["model-00", "model-01", "model-59"], "grok": ["model-y"]},
            gateway_prefix="gw",
        )
        by_model = {(r["account"], r["model"]): (r["allowed"], r["why"]) for r in rows}
        self.assertEqual(by_model[("acct-a1", "model-00")], (None, "unknown"))
        self.assertEqual(by_model[("acct-b1", "model-y")], (None, "unknown"))
        self.assertEqual(by_model[("acct-a1", "model-01")], (True, "served"))
        self.assertEqual(by_model[("acct-a1", "model-59")], (True, "served"))

        # Also covers unknown mode + unidentifiable member and unbalanced parens + unidentifiable member.
        for label, bad_line in (
            ("unknown_mode_unidentifiable", "  Bad Mode     group/bad-mode   unknown_mode 99x   gw/grok/model-y · ???"),
            ("unbalanced_parens_unidentifiable", "  Bad Parens   group/bad-par    smart              gw/grok/model-y · ??? (unbalanced"),
        ):
            with self.subTest(case=label):
                cat = keyallow.parse_groups_output("\n".join(healthy_lines + [bad_line]) + "\n")
                self.assertIsNotNone(cat)
                assert cat is not None
                self.assertEqual(len(cat.groups), 60)
                self.assertEqual(len(cat.degraded_groups), 1)
                self.assertGreaterEqual(cat.degraded_member_count, 1)
                self.assertIn(("gw", "grok", "model-y", None), cat.degraded_routes)

        # Negative: structural corruption still fails closed for the entire 60-group catalog (None).
        structural_bad_lines = (
            ("bad_indent", "    Bad Indent   group/bad   smart   gw/grok/model-y"),
            ("extra_col", "  Bad Cols     group/bad   smart   gw/grok/model-y   extra-col"),
            ("bad_group_id", "  Bad Id       group//bad  smart   gw/grok/model-y"),
            ("dup_group_id", "  Dup Group    group/h-01  smart   gw/grok/model-y"),
            ("contradiction", "  Conflict     group/bad   smart   gw/codex/model-01 (not served: off)"),
            ("garbage_line", "  totally unrecognized garbage line"),
        )
        for label, bad_line in structural_bad_lines:
            with self.subTest(structural=label):
                self.assertIsNone(keyallow.parse_groups_output("\n".join(healthy_lines + [bad_line]) + "\n"))

    def test_contradiction_still_fails_closed_for_entire_catalog(self) -> None:
        stdout = (
            "  Group A   group/a   smart   gw/codex/model-x\n"
            "  Group B   group/b   smart   gw/codex/model-x (not served: Codex is off) · gw/openai/model-u (future-flag)\n"
            "  Group C   group/c   smart   gw/grok/model-y\n"
        )
        self.assertIsNone(keyallow.parse_groups_output(stdout))

    def test_invalid_or_overlapping_degraded_routes_in_catalog_fail_closed(self) -> None:
        lane_keys = keyallow.extract_lane_keys(SAMPLE_LANES_CFG)
        bad_catalogs = (
            keyallow.GatewayCatalog(
                groups=(),
                status_by_route=((("gw", "codex", "model-x", None), True),),
                degraded_routes=(("gw", "codex", "model-x", None),),
            ),
            keyallow.GatewayCatalog(
                groups=(),
                status_by_route=((("gw", "codex", "model-x", None), True),),
                degraded_routes=((" gw", "grok", "model-y", None),),
            ),
            keyallow.GatewayCatalog(
                groups=(),
                status_by_route=((("gw", "codex", "model-x", None), True),),
                degraded_routes=(
                    ("gw", "grok", "model-y", None),
                    ("gw", "grok", "model-y", None),
                ),
            ),
        )
        for bad_cat in bad_catalogs:
            rows = keyallow.evaluate_key_allow(
                [{"lane": "codex", "account": "acct-a1"}],
                catalog=bad_cat,
                lane_to_provider={"codex": "codex"},
                lane_keys=lane_keys,
                rated_models={"codex": ["model-x"]},
                gateway_prefix="gw",
            )
            self.assertEqual(
                rows,
                [{"key": "gateway", "account": "acct-a1", "model": "model-x", "allowed": None, "why": "unknown"}],
            )

    def test_collect_key_allow_with_full_magpie_output_end_to_end(self) -> None:
        stdout = (
            "  主组 Coding   group/coding   order · stays turn · 2 rules   "
            "● gw/codex/model-x@256k:xhigh → "
            "gw/openai/model-x (not served: not exposed · magpie provider models openai +model-x) → "
            "codex/* (3)   ← Codex, Claude Code\n"
            "    note: primary pool\n"
            "  Grok Pool     auto/grok      smart                          gw/grok/model-y\n"
            "\n"
            "  removed: auto-old · magpie group restore <id> brings one back\n"
            "  found groups are off · magpie group auto on brings them back\n"
        )
        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc={"gateway_cmd": "/opt/workro-example/bin/gw", "gateway_prefix": "gw"},
                map_doc={"lanes": {"codex": "codex", "grok": "grok", "openai": "openai"}},
            )
            rows = keyallow.collect_key_allow(
                [
                    {"lane": "codex", "account": "acct-a1"},
                    {"lane": "grok", "account": "acct-b1"},
                    {"lane": "openai", "account": "acct-f1"},
                ],
                lanes_cfg=SAMPLE_LANES_CFG,
                rated_models={"codex": ["model-x@256k"], "grok": ["model-y"], "openai": ["model-x"]},
                config_dir=cfg_dir,
                runner=_make_fake_runner(rc=0, stdout=stdout),
            )
        by_triple = {(r["key"], r["account"], r["model"]): (r["allowed"], r["why"]) for r in rows}
        self.assertEqual(
            by_triple,
            {
                ("gateway", "acct-a1", "model-x@256k"): (True, "served"),
                ("gateway", "acct-b1", "model-y"): (True, "served"),
                ("key-paid", "acct-f1", "model-x"): (False, "not_served"),
            },
        )


class TestDoctorCatalogParseFailed(DoctorTestBase):
    """Doctor --gateway must emit error finding catalog_parse_failed on empty/unparsable/degraded catalog."""

    def test_doctor_gateway_parse_failures_emit_error_finding_and_exit_1(self) -> None:
        self._write_clean_base(with_gateway=True)
        bad_outputs = (
            ("empty", ""),
            ("whitespace", "   \n"),
            ("unparsable", "not a valid gateway catalog line\n"),
            (
                "contradictory",
                "  Group A   group/a   smart   gw/codex/gpt-5.4\n"
                "  Group B   group/b   smart   gw/codex/gpt-5.4 (not served: Codex is off)\n",
            ),
            (
                "partially_degraded_member",
                "  Group A   group/a   smart   gw/codex/gpt-5.4 · gw/anthropic/claude-sonnet-4-6 (future-flag)\n",
            ),
            (
                "partially_degraded_group",
                "  Group A   group/a   smart          gw/codex/gpt-5.4\n"
                "  Group B   group/b   bad_mode 99x   gw/anthropic/claude-sonnet-4-6\n",
            ),
            (
                "four_space_indented_table_row",
                "  Group A   group/a        smart   gw/codex/gpt-5.4\n"
                "    Backup   group/backup   smart   gw/codex/gpt-5.4 (not served: Provider is off)\n",
            ),
        )
        for label, bad_stdout in bad_outputs:
            with self.subTest(case=label):
                def _runner(argv, timeout=None, env=None, out=bad_stdout):
                    return 0, out

                code, stdout, stderr = self._invoke("--gateway", gateway_runner=_runner)
                self.assertEqual(code, 1)
                self.assertEqual(stderr, "")
                payload = json.loads(stdout)
                self.assertFalse(payload["ok"])
                checks = [(f["check"], f["severity"]) for f in payload["findings"]]
                self.assertIn(("catalog_parse_failed", "error"), checks)
                self.assertNotIn("/opt/workro-example/bin/gw", stdout)

    def test_doctor_gateway_clean_on_decorated_magpie_output(self) -> None:
        self._write_clean_base(with_gateway=True)
        magpie_out = (
            "  Primary   group/primary   order · stays turn · 2 rules   "
            "● gw/codex/gpt-5.4:high · gw/anthropic/claude-sonnet-4-6:high · codex/* (2)   ← Codex, Claude Code\n"
            "    note: active routing group\n"
            "\n"
            "  removed: auto-old · magpie group restore <id> brings one back\n"
            "  found groups are off · magpie group auto on brings them back\n"
        )

        def _runner(argv, timeout=None, env=None):
            return 0, magpie_out

        code, stdout, stderr = self._invoke("--gateway", gateway_runner=_runner)
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(json.loads(stdout), {"ok": True, "findings": []})

    def test_doctor_gateway_command_failures_stay_warn_unavailable(self) -> None:
        self._write_clean_base(with_gateway=True)

        def _timeout(argv, timeout=None, env=None):
            raise subprocess.TimeoutExpired(argv, timeout or 1.0)

        def _nonzero(argv, timeout=None, env=None):
            return 1, "error"

        for label, runner in (("timeout", _timeout), ("nonzero", _nonzero)):
            with self.subTest(case=label):
                code, stdout, stderr = self._invoke("--gateway", gateway_runner=runner)
                self.assertEqual(code, 0)
                self.assertEqual(stderr, "")
                payload = json.loads(stdout)
                self.assertTrue(payload["ok"])
                self.assertEqual(
                    [(f["check"], f["severity"]) for f in payload["findings"]],
                    [("gateway_catalog_unavailable", "warn")],
                )


if __name__ == "__main__":
    unittest.main()
