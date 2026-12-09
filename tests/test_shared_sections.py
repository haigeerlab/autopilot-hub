"""Checks that CLAUDE.md and AGENTS.md keep identical shared sections and active docs have no broken links."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHARED_RE = re.compile(r"^<!-- shared:begin -->\r?\n(.*?)^<!-- shared:end -->[ \t]*$", re.MULTILINE | re.DOTALL)
LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
ACTIVE_DOCS = (
    "README.md",
    "README.en.md",
    "docs/boundaries-and-auth.md",
    "docs/plugin-standard.md",
    "docs/archive/spec/slice-1.md",
    "docs/archive/spec/slice-3.md",
)


class SharedSectionsAndDocLinksTest(unittest.TestCase):
    def test_shared_sections_match_verbatim(self):
        blocks = {}
        for name in ("CLAUDE.md", "AGENTS.md"):
            path = os.path.join(ROOT, name)
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            blocks[name] = SHARED_RE.findall(text)
            self.assertTrue(blocks[name], f"{name} is missing a line-anchored shared section")
        self.assertEqual(blocks["CLAUDE.md"], blocks["AGENTS.md"])

    def test_active_docs_have_no_broken_relative_links(self):
        broken = []
        for rel in ACTIVE_DOCS:
            doc_path = os.path.join(ROOT, rel)
            doc_dir = os.path.dirname(doc_path)
            with open(doc_path, encoding="utf-8") as fh:
                text = fh.read()
            for raw_target in LINK_RE.findall(text):
                target = raw_target.strip().split()[0]
                if not target or target.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                clean = target.split("#", 1)[0]
                if not clean:
                    continue
                resolved = os.path.normpath(os.path.join(doc_dir, clean))
                if not os.path.exists(resolved):
                    broken.append(f"{rel} -> {target}")
        self.assertEqual(broken, [], f"Broken relative links found: {broken}")


if __name__ == "__main__":
    unittest.main()
