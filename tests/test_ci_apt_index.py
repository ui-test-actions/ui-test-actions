"""#122: CI workflows that run on push or pull_request must not depend on the runner image's package index.

When Ubuntu supersedes a package, the image's index still names the old .deb and `apt-get install` fails with 404.
Every automatic workflow step that installs with apt must refresh the index (before, or on failure and retry).
"""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
INSTALL = re.compile(r"apt-get\b[^\n]*\binstall\b|\$\{apt\[@\]\}\"?\s+install\b")
UPDATE = re.compile(r"apt-get\b[^\n]*\bupdate\b|\$\{apt\[@\]\}\"?\s+update\b")


STEP = re.compile(r"^\s*- (?:name|uses|run):", re.MULTILINE)


def automatic(text):
    """True when the workflow's top-level `on:` names push or pull_request (block or inline form)."""
    block = re.search(r"^on:(.*?)(?=^\S)", text, re.MULTILINE | re.DOTALL)
    return bool(block and re.search(r"\b(?:push|pull_request)\b", block.group(1)))


def steps(text):
    """The text of each step: from one step start to the next."""
    starts = [m.start() for m in STEP.finditer(text)] + [len(text)]
    return [text[a:b] for a, b in zip(starts, starts[1:])]


class AptIndexTest(unittest.TestCase):
    def test_automatic_workflows_refresh_the_apt_index_for_installs(self):
        offenders = []
        for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
            text = path.read_text(encoding="utf-8")
            if not automatic(text):
                continue
            for step in steps(text):
                if INSTALL.search(step) and not UPDATE.search(step):
                    offenders.append(f"{path.name}: {step.strip().splitlines()[0]}")
        self.assertEqual(offenders, [])

    def test_trigger_detection(self):
        self.assertTrue(automatic("name: x\non:\n  push:\n    paths: [a]\njobs: {}\n"))
        self.assertTrue(automatic("name: x\non: [pull_request, workflow_dispatch]\njobs: {}\n"))
        self.assertFalse(automatic("name: x\non:\n  workflow_dispatch:\njobs:\n  push: {}\n"))

    def test_the_patterns_tell_a_bare_install_from_a_refreshed_one(self):
        bare = "sudo apt-get -o DPkg::Lock::Timeout=60 install -y xvfb"
        refreshed = 'if ! "${apt[@]}" install -y xvfb; then\n  "${apt[@]}" update\nfi'
        self.assertTrue(INSTALL.search(bare) and not UPDATE.search(bare))
        self.assertTrue(INSTALL.search(refreshed) and UPDATE.search(refreshed))


if __name__ == "__main__":
    unittest.main()
