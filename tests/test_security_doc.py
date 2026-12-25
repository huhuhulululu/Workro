"""Guard docs/SECURITY.md, its pointer in AGENTS.md and the paths it names."""

import re
import unittest

from tests.test_readme_paths import REPO_ROOT, collect_readme_paths, find_missing_readme_paths

PAGE = "docs/SECURITY.md"
# The collector also reads links and fenced blocks; only inline code counts here.
_INLINE_CODE_RE = re.compile(r"(?<![`\[])`([^`\n]+)`(?!`)")


class TestSecurityDoc(unittest.TestCase):
    def test_agents_file_names_the_page(self) -> None:
        self.assertIn(PAGE, (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8"))

    def test_page_names_existing_paths_as_inline_code(self) -> None:
        page = REPO_ROOT / PAGE
        self.assertTrue(page.is_file(), f"missing {PAGE}")
        spans = _INLINE_CODE_RE.findall(page.read_text(encoding="utf-8"))
        inline = "\n".join(f"`{span}`" for span in spans)
        self.assertTrue(collect_readme_paths(inline), f"{PAGE} names no repository path as inline code")
        self.assertEqual([], find_missing_readme_paths(inline))


if __name__ == "__main__":
    unittest.main()
