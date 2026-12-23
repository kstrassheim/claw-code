"""AGENTS.md carries the tools docs exactly once, and the agent's notes survive.

openclaw stopped loading TOOLS.md, and doctor imports one by adding it to
AGENTS.md. Each edit to builder/tools-md/ therefore left another full copy,
until the file was well past the bootstrap cap and its old copy contradicted
its new one. sync-agents-md owns one marked block instead.

The other half of the contract matters more: AGENTS.md is where the agent
keeps its own notes, so anything that is not provably ours has to stay.
"""

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader

from harness import BUILDER

SCRIPT = os.path.join(BUILDER, "sync-agents-md")


def load():
    loader = SourceFileLoader("sync_agents_md", SCRIPT)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    cached, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = cached
    return module


sync = load()

HEAD = "# AGENTS.md\n\n## Tools\n\n### Local notes\n\nmy own note\n\n"
TAIL = "## Heartbeats\n\nmore of my own notes\n"
OLD = "<!--\n  " + sync.IMPORTED + "\n-->\n\n# docs v1\n"
OLDER = "<!--\n  " + sync.IMPORTED + "\n-->\n\n# docs v0\n"
IMPORTED = HEAD + sync.IMPORT_HEADING + "\n\n" + OLD + "\n\n" + OLDER + "\n" + TAIL
NEW = "# docs v2\n\ntext\n"
BLOCK = f"{sync.BEGIN}\n{NEW.strip()}\n{sync.END}"


class DropImported(unittest.TestCase):
    def test_nothing_to_drop(self):
        self.assertEqual(sync.drop_imported(HEAD, [OLD]), (HEAD, None))

    def test_the_agents_text_is_all_that_is_left(self):
        for originals in ([OLD, OLDER], [OLDER, OLD]):
            with self.subTest(first=originals[0][-3:]):
                text, spot = sync.drop_imported(IMPORTED, originals)
                self.assertEqual(text, HEAD + TAIL)
                self.assertEqual(text[spot:], TAIL)


class Merge(unittest.TestCase):
    def test_imported_copies_become_one_block(self):
        self.assertEqual(sync.merge(IMPORTED, NEW, [OLD, OLDER]),
                         HEAD + BLOCK + "\n\n" + TAIL)

    def test_a_second_run_changes_nothing(self):
        once = sync.merge(IMPORTED, NEW, [OLD, OLDER])
        self.assertEqual(sync.merge(once, NEW, [OLD, OLDER]), once)

    def test_an_edit_replaces_the_block(self):
        once = sync.merge(IMPORTED, NEW, [OLD, OLDER])
        twice = sync.merge(once, "# docs v3", [OLD, OLDER])
        self.assertEqual(twice, once.replace(NEW.strip(), "# docs v3"))

    def test_a_copy_the_agent_edited_is_kept(self):
        edited = IMPORTED.replace("# docs v0", "# docs v0, corrected")
        merged = sync.merge(edited, NEW, [OLD, OLDER])
        self.assertIn("# docs v0, corrected", merged)
        self.assertNotIn("# docs v1", merged)

    def test_without_a_copy_the_block_is_appended(self):
        self.assertEqual(sync.merge(HEAD, NEW, []),
                         HEAD.rstrip("\n") + "\n\n" + BLOCK + "\n")

    def test_damaged_markers_and_empty_documents_are_refused(self):
        for text, document in ((HEAD + sync.BEGIN, NEW), (HEAD, "  \n"),
                               (HEAD, sync.END)):
            with self.subTest(document=document), self.assertRaises(ValueError):
                sync.merge(text, document, [])


class Main(unittest.TestCase):
    def run_it(self, agents):
        with tempfile.TemporaryDirectory() as d:
            target, doc = os.path.join(d, "AGENTS.md"), os.path.join(d, "doc")
            os.mkdir(os.path.join(d, "archive"))
            for name, text in (("a.md", OLD), ("b.md", OLDER)):
                with open(os.path.join(d, "archive", name), "w") as f:
                    f.write(text)
            with open(doc, "w") as f:
                f.write(NEW)
            if agents is not None:
                with open(target, "w") as f:
                    f.write(agents)
            done = subprocess.run(
                [sys.executable, SCRIPT, target, doc, os.path.join(d, "archive")],
                capture_output=True, text=True)
            result = None
            if os.path.exists(target):
                with open(target) as f:
                    result = f.read()
            return done, result

    def test_it_rewrites_the_file(self):
        done, result = self.run_it(IMPORTED)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(result, HEAD + BLOCK + "\n\n" + TAIL)
        self.assertEqual(done.stderr, "")

    def test_an_unknown_copy_is_reported(self):
        done, _ = self.run_it(IMPORTED.replace("# docs v0", "# edited"))
        self.assertIn("matches no archive", done.stderr)

    def test_a_missing_file_is_exit_3_and_stays_missing(self):
        # render-config takes 3 to mean a fresh workspace.
        done, result = self.run_it(None)
        self.assertEqual((done.returncode, result), (3, None))

    def test_a_refusal_leaves_the_file_alone(self):
        done, result = self.run_it(HEAD + sync.BEGIN)
        self.assertEqual((done.returncode, result), (1, HEAD + sync.BEGIN))


class RenderConfigRunsIt(unittest.TestCase):
    def test_the_init_container_has_the_script(self):
        path = os.path.join(os.path.dirname(BUILDER), "k8s", "020-deployment.yaml")
        with open(path, encoding="utf-8") as f:
            src = f.read()
        block = src[src.index("- name: render-config\n"):
                    src.index("- name: migrate-state\n")]
        self.assertIn("mountPath: /opt/claw-scripts", block)


if __name__ == "__main__":
    unittest.main()
