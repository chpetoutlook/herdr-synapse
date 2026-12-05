"""Tests for synapse-kms Team Knowledge Base."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from herdr_team.kb import TeamKB, get_team_kb, KBError, KBNotFoundError, KBValidationError
from herdr_team.kb_schema import (
    Frontmatter,
    validate_frontmatter,
    validate_tags,
    today_iso,
    normalize_tag,
    extract_tag_category,
)


GIT_EXE = r"C:\Program Files\Git\cmd\git.exe"


class TestKBInit(unittest.TestCase):
    """Test KB initialization."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.kb_root = Path(self.tmpdir) / "kb"
        self.kb_root.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_init_creates_git_repo(self):
        kb = TeamKB(self.kb_root, "test")
        self.assertTrue((self.kb_root / ".git").exists())

    def test_init_creates_gitignore(self):
        kb = TeamKB(self.kb_root, "test")
        self.assertTrue((self.kb_root / ".gitignore").exists())

    def test_init_creates_search_index(self):
        kb = TeamKB(self.kb_root, "test")
        self.assertTrue((self.kb_root / ".search_index").exists())

    def test_get_repo_status(self):
        kb = TeamKB(self.kb_root, "test")
        status = kb.get_repo_status()
        self.assertTrue(status.get("initialized"))


class TestKBWriteRead(unittest.TestCase):
    """Test write and read operations."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.kb_root = Path(self.tmpdir) / "kb"
        self.kb_root.mkdir()
        self.kb = TeamKB(self.kb_root, "test")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_write_creates_file(self):
        commit = self.kb.write("plans/test.md", "# Test Plan", author="tester",
                               frontmatter={"title": "Test Plan", "tags": ["plan", "test"],
                                            "status": "active", "owner": "tester",
                                            "created": "2026-11-21", "updated": "2026-11-21"})
        self.assertTrue(commit)
        self.assertTrue((self.kb_root / "plans" / "test.md").exists())

    def test_write_returns_commit_hash(self):
        commit = self.kb.write("plans/test.md", "# Test Plan", author="tester",
                               frontmatter={"title": "Test Plan", "tags": ["plan", "test"],
                                            "status": "active", "owner": "tester",
                                            "created": "2026-11-21", "updated": "2026-11-21"})
        self.assertEqual(len(commit), 40)

    def test_write_creates_frontmatter(self):
        self.kb.write("plans/test.md", "# Test Plan", author="tester",
                      frontmatter={"title": "Test Plan", "tags": ["plan", "test"],
                                   "status": "active", "owner": "tester",
                                   "created": "2026-11-21", "updated": "2026-11-21"})
        body, fm = self.kb.read_raw("plans/test.md")
        self.assertEqual(fm.title, "Test Plan")
        self.assertEqual(fm.tags, ["plan", "test"])
        self.assertEqual(fm.status, "active")
        self.assertEqual(fm.owner, "tester")

    def test_read_returns_body(self):
        self.kb.write("plans/test.md", "# Test Plan\n\nContent here.", author="tester",
                      frontmatter={"title": "Test Plan", "tags": ["plan"],
                                   "status": "active", "owner": "tester",
                                   "created": "2026-11-21", "updated": "2026-11-21"})
        content = self.kb.read("plans/test.md")
        self.assertIn("Content here.", content)

    def test_read_raw_returns_tuple(self):
        self.kb.write("plans/test.md", "# Test Plan", author="tester",
                      frontmatter={"title": "Test Plan", "tags": ["plan"],
                                   "status": "active", "owner": "tester",
                                   "created": "2026-11-21", "updated": "2026-11-21"})
        body, fm = self.kb.read_raw("plans/test.md")
        self.assertIsInstance(body, str)
        self.assertIsInstance(fm, Frontmatter)

    def test_read_frontmatter(self):
        self.kb.write("plans/test.md", "# Test Plan", author="tester",
                      frontmatter={"title": "Test Plan", "tags": ["plan"],
                                   "status": "active", "owner": "tester",
                                   "created": "2026-11-21", "updated": "2026-11-21"})
        fm = self.kb.read_frontmatter("plans/test.md")
        self.assertEqual(fm.title, "Test Plan")

    def test_read_not_found(self):
        with self.assertRaises(KBNotFoundError):
            self.kb.read("nonexistent.md")

    def test_exists(self):
        self.kb.write("plans/test.md", "# Test", author="tester",
                      frontmatter={"title": "Test", "tags": [],
                                   "status": "active", "owner": "tester",
                                   "created": "2026-11-21", "updated": "2026-11-21"})
        self.assertTrue(self.kb.exists("plans/test.md"))
        self.assertFalse(self.kb.exists("nonexistent.md"))

    def test_write_validates_frontmatter(self):
        with self.assertRaises(KBValidationError):
            self.kb.write("plans/bad.md", "# Bad", author="tester",
                          frontmatter={"title": "Bad", "status": "invalid"})

    def test_write_auto_fills_frontmatter(self):
        commit = self.kb.write("plans/auto.md", "# Auto", author="tester")
        self.assertTrue(commit)
        body, fm = self.kb.read_raw("plans/auto.md")
        self.assertEqual(fm.owner, "tester")
        self.assertEqual(fm.status, "active")
        self.assertEqual(fm.created, today_iso())


class TestKBAppend(unittest.TestCase):
    """Test append operation."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.kb_root = Path(self.tmpdir) / "kb"
        self.kb_root.mkdir()
        self.kb = TeamKB(self.kb_root, "test")
        self.kb.write("plans/test.md", "# Test Plan", author="tester",
                      frontmatter={"title": "Test Plan", "tags": ["plan"],
                                   "status": "active", "owner": "tester",
                                   "created": "2026-11-21", "updated": "2026-11-21"})

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_append_adds_content(self):
        commit = self.kb.append("plans/test.md", "## Progress Update", author="tester")
        self.assertTrue(commit)
        content = self.kb.read("plans/test.md")
        self.assertIn("Progress Update", content)

    def test_append_updates_frontmatter(self):
        self.kb.append("plans/test.md", "## Progress", author="tester")
        fm = self.kb.read_frontmatter("plans/test.md")
        self.assertEqual(fm.updated, today_iso())

    def test_append_not_found(self):
        with self.assertRaises(KBNotFoundError):
            self.kb.append("nonexistent.md", "content", author="tester")


class TestKBDelete(unittest.TestCase):
    """Test delete operation."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.kb_root = Path(self.tmpdir) / "kb"
        self.kb_root.mkdir()
        self.kb = TeamKB(self.kb_root, "test")
        self.kb.write("plans/test.md", "# Test Plan", author="tester",
                      frontmatter={"title": "Test Plan", "tags": ["plan"],
                                   "status": "active", "owner": "tester",
                                   "created": "2026-11-21", "updated": "2026-11-21"})

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_delete_removes_file(self):
        commit = self.kb.delete("plans/test.md", author="tester")
        self.assertTrue(commit)
        self.assertFalse((self.kb_root / "plans" / "test.md").exists())

    def test_delete_not_found(self):
        with self.assertRaises(KBNotFoundError):
            self.kb.delete("nonexistent.md", author="tester")


class TestKBList(unittest.TestCase):
    """Test list operation."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.kb_root = Path(self.tmpdir) / "kb"
        self.kb_root.mkdir()
        self.kb = TeamKB(self.kb_root, "test")
        self.kb.write("plans/a.md", "# A", author="tester",
                      frontmatter={"title": "A", "tags": ["a"], "status": "active",
                                   "owner": "tester", "created": "2026-11-21", "updated": "2026-11-21"})
        self.kb.write("plans/b.md", "# B", author="tester",
                      frontmatter={"title": "B", "tags": ["b"], "status": "active",
                                   "owner": "tester", "created": "2026-11-21", "updated": "2026-11-21"})
        self.kb.write("decisions/adr1.md", "# ADR1", author="tester",
                      frontmatter={"title": "ADR1", "tags": ["decision"], "status": "active",
                                   "owner": "tester", "created": "2026-11-21", "updated": "2026-11-21"})

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_list_all(self):
        files = self.kb.list("")
        self.assertIn("plans\\a.md", files)
        self.assertIn("plans\\b.md", files)
        self.assertIn("decisions\\adr1.md", files)

    def test_list_dir(self):
        files = self.kb.list("plans")
        self.assertEqual(len(files), 2)
        self.assertIn("plans\\a.md", files)

    def test_list_empty_dir(self):
        files = self.kb.list("nonexistent")
        self.assertEqual(files, [])

    def test_mkdir(self):
        self.kb.mkdir("newdir")
        self.assertTrue((self.kb_root / "newdir").exists())


class TestKBSearch(unittest.TestCase):
    """Test search operations."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.kb_root = Path(self.tmpdir) / "kb"
        self.kb_root.mkdir()
        self.kb = TeamKB(self.kb_root, "test")
        self.kb.write("plans/tier3.md", "Content about tier3 migration and beads", author="tester",
                      frontmatter={"title": "Tier3 Plan", "tags": ["plan", "tier3"],
                                   "status": "active", "owner": "tester",
                                   "created": "2026-11-21", "updated": "2026-11-21"})
        self.kb.write("decisions/adr1.md", "Decision to use beads as primary store", author="tester",
                      frontmatter={"title": "ADR 001", "tags": ["decision", "beads"],
                                   "status": "active", "owner": "tester",
                                   "created": "2026-11-21", "updated": "2026-11-21"})

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_search_finds_content(self):
        self.kb._rebuild_search_index()
        results = self.kb.search("tier3")
        self.assertGreaterEqual(len(results), 1)
        self.assertTrue(any("tier3" in r.snippet.lower() for r in results))

    def test_search_no_results(self):
        results = self.kb.search("nonexistent_xyz")
        self.assertEqual(len(results), 0)

    def test_search_by_tag(self):
        results = self.kb.find_by_tag("decision")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].title, "ADR 001")

    def test_search_by_status(self):
        results = self.kb.find_by_status("active")
        self.assertEqual(len(results), 2)

    def test_search_limit(self):
        results = self.kb.search("tier3", limit=1)
        self.assertLessEqual(len(results), 1)

    def test_rebuild_index(self):
        self.kb._rebuild_search_index()
        results = self.kb.search("beads")
        self.assertGreaterEqual(len(results), 1)


class TestKBTags(unittest.TestCase):
    """Test tag management."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.kb_root = Path(self.tmpdir) / "kb"
        self.kb_root.mkdir()
        self.kb = TeamKB(self.kb_root, "test")
        self.kb.write("plans/test.md", "# Test", author="tester",
                      frontmatter={"title": "Test", "tags": ["plan", "active"],
                                   "status": "active", "owner": "tester",
                                   "created": "2026-11-21", "updated": "2026-11-21"})

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_add_tag(self):
        commit = self.kb.add_tag("plans/test.md", "priority:high")
        self.assertTrue(commit)
        tags = self.kb.get_tags("plans/test.md")
        self.assertIn("priority:high", tags)

    def test_add_duplicate_tag(self):
        self.kb.add_tag("plans/test.md", "plan")
        tags = self.kb.get_tags("plans/test.md")
        self.assertEqual(tags.count("plan"), 1)

    def test_remove_tag(self):
        commit = self.kb.remove_tag("plans/test.md", "active")
        self.assertTrue(commit)
        tags = self.kb.get_tags("plans/test.md")
        self.assertNotIn("active", tags)

    def test_get_tags(self):
        tags = self.kb.get_tags("plans/test.md")
        self.assertIn("plan", tags)
        self.assertIn("active", tags)


class TestKBHistory(unittest.TestCase):
    """Test history and versioning."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.kb_root = Path(self.tmpdir) / "kb"
        self.kb_root.mkdir()
        self.kb = TeamKB(self.kb_root, "test")
        self.kb.write("plans/test.md", "# Test", author="tester",
                      frontmatter={"title": "Test", "tags": ["plan"],
                                   "status": "active", "owner": "tester",
                                   "created": "2026-11-21", "updated": "2026-11-21"})

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_history_returns_commits(self):
        history = self.kb.history("plans/test.md")
        self.assertGreaterEqual(len(history), 1)
        self.assertTrue(all(hasattr(v, "commit_hash") for v in history))

    def test_history_after_append(self):
        self.kb.append("plans/test.md", "## Update", author="tester")
        history = self.kb.history("plans/test.md")
        self.assertGreaterEqual(len(history), 2)

    def test_diff(self):
        v1 = self.kb.history("plans/test.md")[-1].commit_hash
        self.kb.append("plans/test.md", "## New content", author="tester")
        v2 = self.kb.history("plans/test.md")[0].commit_hash
        diff = self.kb.diff("plans/test.md", v1, v2)
        self.assertIn("New content", diff)

    def test_blame(self):
        blame = self.kb.blame("plans/test.md")
        self.assertGreater(len(blame.lines), 0)


class TestKBIndex(unittest.TestCase):
    """Test index generation."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.kb_root = Path(self.tmpdir) / "kb"
        self.kb_root.mkdir()
        self.kb = TeamKB(self.kb_root, "test")
        self.kb.write("plans/test.md", "# Test Plan", author="tester",
                      frontmatter={"title": "Test Plan", "tags": ["plan"],
                                   "status": "active", "owner": "tester",
                                   "created": "2026-11-21", "updated": "2026-11-21"})

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_index_generates_markdown(self):
        index = self.kb.index()
        self.assertIn("# Team Knowledge Base", index)
        self.assertIn("Test Plan", index)

    def test_index_writes_file(self):
        self.kb.index()
        self.assertTrue((self.kb_root / "index.md").exists())

    def test_index_cached(self):
        idx1 = self.kb.index()
        idx2 = self.kb.get_index()
        self.assertEqual(idx1, idx2)

    def test_mark_index_stale(self):
        self.kb.index()
        self.kb.mark_index_stale()
        self.assertTrue(self.kb._index_stale)


class TestKBPathSecurity(unittest.TestCase):
    """Test path security (no escape from KB root)."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.kb_root = Path(self.tmpdir) / "kb"
        self.kb_root.mkdir()
        self.kb = TeamKB(self.kb_root, "test")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_path_escape_blocked(self):
        with self.assertRaises(KBError):
            self.kb._resolve_path("../../etc/passwd")

    def test_path_escape_blocked_write(self):
        with self.assertRaises(KBError):
            self.kb.write("../../evil.md", "content", author="tester")


class TestKBSchema(unittest.TestCase):
    """Test schema validation."""

    def test_validate_frontmatter_valid(self):
        fm = {"title": "Test", "tags": ["plan"], "status": "active",
              "owner": "test", "created": "2026-11-21", "updated": "2026-11-21"}
        valid, errors = validate_frontmatter(fm)
        self.assertTrue(valid)
        self.assertEqual(errors, [])

    def test_validate_frontmatter_missing_field(self):
        fm = {"title": "Test"}
        valid, errors = validate_frontmatter(fm)
        self.assertFalse(valid)
        self.assertTrue(any("missing" in e for e in errors))

    def test_validate_frontmatter_invalid_status(self):
        fm = {"title": "Test", "tags": [], "status": "invalid",
              "owner": "test", "created": "2026-11-21", "updated": "2026-11-21"}
        valid, errors = validate_frontmatter(fm)
        self.assertFalse(valid)
        self.assertTrue(any("status" in e for e in errors))

    def test_validate_frontmatter_invalid_date(self):
        fm = {"title": "Test", "tags": [], "status": "active",
              "owner": "test", "created": "not-a-date", "updated": "2026-11-21"}
        valid, errors = validate_frontmatter(fm)
        self.assertFalse(valid)
        self.assertTrue(any("date" in e for e in errors))

    def test_validate_tags_valid(self):
        valid, errors = validate_tags(["plan:tier3", "status:active", "domain:beads"])
        self.assertTrue(valid)

    def test_validate_tags_invalid_format(self):
        valid, errors = validate_tags(["invalid tag with spaces"])
        self.assertFalse(valid)

    def test_validate_tags_duplicate(self):
        valid, errors = validate_tags(["plan:tier3", "plan:tier3"])
        self.assertFalse(valid)

    def test_frontmatter_dataclass(self):
        fm = Frontmatter(title="Test", tags=["plan"], status="active",
                         owner="test", created="2026-11-21", updated="2026-11-21")
        self.assertEqual(fm.title, "Test")
        d = fm.to_dict()
        self.assertEqual(d["title"], "Test")
        self.assertEqual(d["tags"], ["plan"])

    def test_frontmatter_from_dict(self):
        data = {"title": "Test", "tags": ["plan"], "status": "active",
                "owner": "test", "created": "2026-11-21", "updated": "2026-11-21",
                "extra_field": "value"}
        fm = Frontmatter.from_dict(data)
        self.assertEqual(fm.title, "Test")
        self.assertEqual(fm.extra.get("extra_field"), "value")

    def test_today_iso(self):
        result = today_iso()
        self.assertRegex(result, r"^\d{4}-\d{2}-\d{2}$")

    def test_normalize_tag(self):
        self.assertEqual(normalize_tag("  Plan:Tier3  "), "plan:tier3")

    def test_extract_tag_category(self):
        self.assertEqual(extract_tag_category("plan:tier3"), "plan")
        self.assertIsNone(extract_tag_category("notagged"))


class TestKBFactory(unittest.TestCase):
    """Test factory methods."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_create_for_team(self):
        kb = TeamKB.create_for_team(self.tmpdir, "testteam")
        self.assertTrue((Path(self.tmpdir) / "kb").exists())
        self.assertEqual(kb.team_name, "testteam")


if __name__ == "__main__":
    unittest.main()