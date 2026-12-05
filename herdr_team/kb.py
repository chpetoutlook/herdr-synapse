"""Team Knowledge Base (TeamKB) - git-backed document store per team."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from herdr_team.platform_compat import no_window_creation_flags

# Windows: prevent git CLI (console subsystem) from flashing a visible console
# window on KB operations. Mirrors upstream opencode windowsHide fix (#52266).
_KB_CREATE_NO_WINDOW = no_window_creation_flags()


def _kb_run(*args, **kwargs):
    """subprocess.run wrapper that forces a hidden console on Windows."""
    kwargs.setdefault("creationflags", _KB_CREATE_NO_WINDOW)
    return subprocess.run(*args, **kwargs)
from typing import Any, Dict, List, Optional, Tuple, Union

# Third-party imports (with graceful fallback)
try:
    import git
    from git import Repo
    GITPYTHON_AVAILABLE = True
except ImportError:
    GITPYTHON_AVAILABLE = False

try:
    import frontmatter
    FRONTMATTER_AVAILABLE = True
except ImportError:
    FRONTMATTER_AVAILABLE = False

try:
    import yaml
    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False

from herdr_team.kb_schema import (
    Frontmatter,
    DocRef,
    SearchResult,
    Version,
    BlameResult,
    validate_frontmatter,
    validate_tags,
    today_iso,
    normalize_tag,
)


# ──────────────────────────────────────────────────────────────────────
# Exceptions
# ──────────────────────────────────────────────────────────────────────

class KBError(Exception):
    """Base KB exception."""
    pass


class KBNotInitializedError(KBError):
    """KB repository not initialized."""
    pass


class KBValidationError(KBError):
    """Frontmatter or content validation failed."""
    pass


class KBNotFoundError(KBError):
    """Document not found."""
    pass


class KBGitError(KBError):
    """Git operation failed."""
    pass


# ──────────────────────────────────────────────────────────────────────
# TeamKB - Main Interface
# ──────────────────────────────────────────────────────────────────────

class TeamKB:
    """Team Knowledge Base - git-backed document store per team.

    Provides read/write/search/list/history operations on a directory
    of markdown files with YAML frontmatter, with every write auto-committed to git.

    Directory structure:
        ~/.herdr/teams/<team>/kb/
        ├── plans/
        ├── decisions/
        ├── references/
        ├── runbooks/
        ├── onboarding/
        ├── archive/
        └── index.md (auto-generated)
    """

    def __init__(self, kb_root: Union[str, Path], team_name: str = ""):
        """Initialize TeamKB.

        Args:
            kb_root: Path to KB root directory (~/.herdr/teams/<team>/kb/)
            team_name: Team name (for commit authoring)
        """
        self.root = Path(kb_root).resolve()
        self.team_name = team_name
        self._repo: Optional[Repo] = None
        self._search_index_path = self.root / ".search_index"
        self._index_cache: Optional[str] = None
        self._index_stale = True

        # Ensure directory exists
        self.root.mkdir(parents=True, exist_ok=True)

        # Initialize git repo if needed
        self._init_repo()

        # Initialize search index
        self._init_search_index()

    # ──────────────────────────────────────────────────────────────────
    # Repository Management
    # ──────────────────────────────────────────────────────────────────

    def _init_repo(self) -> None:
        """Initialize git repository if not already initialized."""
        if not GITPYTHON_AVAILABLE:
            # Fallback: use git CLI
            self._init_git_cli()
            return

        git_dir = self.root / ".git"
        if not git_dir.exists():
            # Initialize new repo
            self._repo = Repo.init(self.root)
            # Configure git user for commits
            with self._repo.config_writer() as config:
                config.set_value("user", "name", f"kms-bot-{self.team_name}")
                config.set_value("user", "email", f"kms-bot-{self.team_name}@local")
            # Initial commit
            self._commit("kb: init knowledge base structure", "kms-bot")
        else:
            # Open existing repo
            self._repo = Repo(self.root)

        # Ensure .gitignore exists
        self._ensure_gitignore()

    def _ensure_gitignore(self) -> None:
        """Ensure .gitignore exists with standard patterns."""
        gitignore = self.root / ".gitignore"
        if not gitignore.exists():
            gitignore.write_text(
                "# KB temp files\n"
                "*.tmp\n"
                "*.swp\n"
                "*~\n"
                ".DS_Store\n"
                "Thumbs.db\n"
                "# Search index\n"
                ".search_index/\n",
                encoding="utf-8"
            )
            self._stage_and_commit_if_needed([".gitignore"], "kb: add .gitignore", "kms-bot")

    def _init_git_cli(self) -> None:
        """Initialize git repository using CLI (fallback when GitPython unavailable)."""
        git_dir = self.root / ".git"
        if not git_dir.exists():
            _kb_run(["git", "init"], cwd=self.root, capture_output=True, check=True)
            _kb_run(
                ["git", "config", "user.name", f"kms-bot-{self.team_name}"],
                cwd=self.root, capture_output=True, check=True
            )
            _kb_run(
                ["git", "config", "user.email", f"kms-bot-{self.team_name}@local"],
                cwd=self.root, capture_output=True, check=True
            )
            # Initial commit
            (self.root / ".gitignore").write_text("# KB temp files\n*.tmp\n*.swp\n*~\n.DS_Store\nThumbs.db\n.search_index/\n", encoding="utf-8")
            _kb_run(["git", "add", ".gitignore"], cwd=self.root, capture_output=True, check=True)
            _kb_run(["git", "commit", "-m", "kb: init knowledge base structure"], cwd=self.root, capture_output=True, check=True)

    def _commit(self, message: str, author: str) -> str:
        """Stage all changes and commit. Returns commit hash."""
        if not self._repo and not (self.root / ".git").exists():
            raise KBGitError("Git repository not initialized")

        # Use git CLI if GitPython not available
        if not GITPYTHON_AVAILABLE:
            return self._commit_cli(message, author)

        if not self._repo:
            raise KBGitError("Git repository not initialized")

        try:
            # Stage all changes
            self._repo.git.add(A=True)
            # Commit
            commit = self._repo.index.commit(
                message,
                author=git.Actor(author, f"{author}@local"),
                committer=git.Actor(f"kms-bot-{self.team_name}", f"kms-bot-{self.team_name}@local")
            )
            return commit.hexsha
        except Exception as e:
            raise KBGitError(f"Git commit failed: {e}")

    GIT_EXE = r"C:\Program Files\Git\cmd\git.exe"

    def _commit_cli(self, message: str, author: str) -> str:
        """Commit using git CLI (fallback)."""
        try:
            # Stage all changes
            _kb_run([self.GIT_EXE, "add", "-A"], cwd=self.root, capture_output=True, check=True)
            # Commit
            result = _kb_run(
                [self.GIT_EXE, "commit", "-m", message, "--author", f"{author} <{author}@local>"],
                cwd=self.root, capture_output=True, text=True
            )
            if result.returncode != 0:
                raise KBGitError(f"Git commit failed: {result.stderr or result.stdout}")
            # Get commit hash
            hash_result = _kb_run(
                [self.GIT_EXE, "rev-parse", "HEAD"],
                cwd=self.root, capture_output=True, text=True, check=True
            )
            return hash_result.stdout.strip()
        except subprocess.CalledProcessError as e:
            raise KBGitError(f"Git commit failed: {e.stderr}")

    def _init_git_cli(self) -> None:
        """Initialize git repository using CLI (fallback when GitPython unavailable)."""
        git_dir = self.root / ".git"
        if not git_dir.exists():
            _kb_run([self.GIT_EXE, "init"], cwd=self.root, capture_output=True, check=True)
            _kb_run(
                [self.GIT_EXE, "config", "user.name", f"kms-bot-{self.team_name}"],
                cwd=self.root, capture_output=True, check=True
            )
            _kb_run(
                [self.GIT_EXE, "config", "user.email", f"kms-bot-{self.team_name}@local"],
                cwd=self.root, capture_output=True, check=True
            )
            # Initial commit
            (self.root / ".gitignore").write_text("# KB temp files\n*.tmp\n*.swp\n*~\n.DS_Store\nThumbs.db\n.search_index/\n", encoding="utf-8")
            _kb_run([self.GIT_EXE, "add", ".gitignore"], cwd=self.root, capture_output=True, check=True)
            _kb_run([self.GIT_EXE, "commit", "-m", "kb: init knowledge base structure"], cwd=self.root, capture_output=True, check=True)

    def _stage_and_commit_if_needed(self, files: List[str], message: str, author: str) -> Optional[str]:
        """Stage specific files and commit if there are changes."""
        if not self._repo:
            return None
        try:
            for f in files:
                self._repo.git.add(f)
            if self._repo.index.diff("HEAD"):
                return self._commit(message, author)
        except Exception:
            pass
        return None

    def _run_git_cmd(self, args: List[str]) -> subprocess.CompletedProcess:
        """Run git command directly (fallback when GitPython unavailable)."""
        return _kb_run(
            ["git"] + args,
            cwd=self.root,
            capture_output=True,
            text=True,
            encoding="utf-8"
        )

    # ──────────────────────────────────────────────────────────────────
    # Frontmatter Parsing
    # ──────────────────────────────────────────────────────────────────

    def _parse_frontmatter(self, content: str) -> Tuple[str, Frontmatter]:
        """Parse markdown content with YAML frontmatter.

        Returns (content_without_frontmatter, Frontmatter).
        """
        if FRONTMATTER_AVAILABLE:
            post = frontmatter.loads(content)
            fm = Frontmatter.from_dict(post.metadata)
            return post.content, fm

        # Fallback: manual parsing
        if content.startswith("---"):
            parts = content.split("---", 2)
            if len(parts) >= 3:
                fm_yaml = parts[1].strip()
                body = parts[2].lstrip("\n")
                if YAML_AVAILABLE:
                    fm_dict = yaml.safe_load(fm_yaml) or {}
                else:
                    fm_dict = {}
                fm = Frontmatter.from_dict(fm_dict)
                return body, fm

        # No frontmatter
        return content, Frontmatter(title="", status="active")

    def _serialize_frontmatter(self, fm: Frontmatter) -> str:
        """Serialize Frontmatter to YAML string."""
        if YAML_AVAILABLE:
            return yaml.dump(fm.to_dict(), default_flow_style=False, sort_keys=False, allow_unicode=True)
        # Fallback: simple serialization
        lines = ["---"]
        for key, value in fm.to_dict().items():
            if isinstance(value, list):
                lines.append(f"{key}:")
                for item in value:
                    lines.append(f"  - {item}")
            else:
                lines.append(f"{key}: {value}")
        lines.append("---")
        return "\n".join(lines)

    # ==============================================================================
    # Path Helpers
    # ==============================================================================

    def _resolve_path(self, rel_path: str) -> Path:
        """Resolve relative path to absolute path within KB root."""
        # Normalize path
        rel_path = rel_path.lstrip("/")
        path = (self.root / rel_path).resolve()

        # Security: ensure path is within KB root
        try:
            path.relative_to(self.root)
        except ValueError:
            raise KBError(f"Path escapes KB root: {rel_path}")

        return path

    def _rel_path(self, path: Path) -> str:
        """Get relative path from KB root."""
        try:
            return str(path.relative_to(self.root))
        except ValueError:
            return str(path)

    # ──────────────────────────────────────────────────────────────────
    # Read Operations
    # ──────────────────────────────────────────────────────────────────

    def read(self, rel_path: str) -> str:
        """Read document content as string (markdown body only)."""
        _, fm = self.read_raw(rel_path)
        path = self._resolve_path(rel_path)
        if not path.exists():
            raise KBNotFoundError(f"Document not found: {rel_path}")
        content = path.read_text(encoding="utf-8")
        body, _ = self._parse_frontmatter(content)
        return body

    def read_frontmatter(self, rel_path: str) -> Frontmatter:
        """Read and parse frontmatter only."""
        _, fm = self.read_raw(rel_path)
        return fm

    def read_raw(self, rel_path: str) -> Tuple[str, Frontmatter]:
        """Read document and return (markdown_body, Frontmatter)."""
        path = self._resolve_path(rel_path)
        if not path.exists():
            raise KBNotFoundError(f"Document not found: {rel_path}")
        content = path.read_text(encoding="utf-8")
        return self._parse_frontmatter(content)

    def exists(self, rel_path: str) -> bool:
        """Check if document exists."""
        path = self._resolve_path(rel_path)
        return path.exists()

    # ──────────────────────────────────────────────────────────────────
    # Write Operations (Auto-git-commit)
    # ──────────────────────────────────────────────────────────────────

    def write(
        self,
        rel_path: str,
        content: str,
        author: str,
        frontmatter: Optional[Dict[str, Any]] = None,
        frontmatter_obj: Optional[Frontmatter] = None,
    ) -> str:
        """Create or overwrite document with auto-git-commit.

        Args:
            rel_path: Relative path within KB (e.g., "plans/MY_PLAN.md")
            content: Markdown body content
            author: Author name for commit
            frontmatter: Optional frontmatter dict (merged with frontmatter_obj)
            frontmatter_obj: Optional Frontmatter object (takes precedence)

        Returns:
            Commit hash (SHA1)
        """
        path = self._resolve_path(rel_path)
        path.parent.mkdir(parents=True, exist_ok=True)

        # Build frontmatter
        if frontmatter_obj:
            fm = frontmatter_obj
        else:
            fm_data = frontmatter or {}
            # Auto-fill required fields
            fm_data.setdefault("title", Path(rel_path).stem.replace("_", " ").title())
            fm_data.setdefault("tags", [])
            fm_data.setdefault("status", "active")
            fm_data.setdefault("owner", author)
            fm_data.setdefault("created", today_iso())
            fm_data["updated"] = today_iso()
            fm = Frontmatter.from_dict(fm_data)

        # Validate frontmatter
        valid, errors = fm.validate()
        if not valid:
            raise KBValidationError(f"Frontmatter validation failed: {', '.join(errors)}")

        # Serialize
        fm_yaml = self._serialize_frontmatter(fm)
        full_content = f"---\n{fm_yaml}---\n\n{content.strip()}\n"

        # Write file
        path.write_text(full_content, encoding="utf-8")

        # Git commit
        rel = self._rel_path(path)
        commit_msg = f"kb: write {rel} by {author}"
        return self._commit(commit_msg, author)

    def append(self, rel_path: str, content: str, author: str) -> str:
        """Append content to existing document with auto-git-commit.

        Args:
            rel_path: Relative path within KB
            content: Content to append (will be prefixed with newline if needed)
            author: Author name for commit

        Returns:
            Commit hash (SHA1)
        """
        path = self._resolve_path(rel_path)
        if not path.exists():
            raise KBNotFoundError(f"Document not found for append: {rel_path}")

        # Read existing content
        existing = path.read_text(encoding="utf-8")
        body, fm = self._parse_frontmatter(existing)

        # Update frontmatter updated date
        fm.updated = today_iso()

        # Append content
        if not body.endswith("\n"):
            body += "\n"
        body += f"\n{content.strip()}\n"

        # Serialize
        fm_yaml = self._serialize_frontmatter(fm)
        full_content = f"---\n{fm_yaml}---\n\n{body}"

        # Write file
        path.write_text(full_content, encoding="utf-8")

        # Git commit
        rel = self._rel_path(path)
        commit_msg = f"kb: append {rel} by {author}"
        return self._commit(commit_msg, author)

    def patch(self, rel_path: str, patch: str, author: str) -> str:
        """Apply unified diff patch to document with auto-git-commit.

        Args:
            rel_path: Relative path within KB
            patch: Unified diff patch string
            author: Author name for commit

        Returns:
            Commit hash (SHA1)
        """
        path = self._resolve_path(rel_path)
        if not path.exists():
            raise KBNotFoundError(f"Document not found for patch: {rel_path}")

        # Apply patch using git apply
        if self._repo:
            try:
                self._repo.git.apply("--whitespace=nowarn", "-", stdin=patch)
            except Exception as e:
                raise KBGitError(f"Patch apply failed: {e}")
        else:
            # Fallback: use git command
            result = self._run_git_cmd(["apply", "--whitespace=nowarn", "-"])
            if result.returncode != 0:
                raise KBGitError(f"Patch apply failed: {result.stderr}")

        # Update frontmatter updated date
        body, fm = self.read_raw(rel_path)
        fm.updated = today_iso()
        fm_yaml = self._serialize_frontmatter(fm)
        full_content = f"---\n{fm_yaml}---\n\n{body}"
        path.write_text(full_content, encoding="utf-8")

        # Git commit
        rel = self._rel_path(path)
        commit_msg = f"kb: patch {rel} by {author}"
        return self._commit(commit_msg, author)

    def delete(self, rel_path: str, author: str) -> str:
        """Delete document with auto-git-commit.

        Args:
            rel_path: Relative path within KB
            author: Author name for commit

        Returns:
            Commit hash (SHA1)
        """
        path = self._resolve_path(rel_path)
        if not path.exists():
            raise KBNotFoundError(f"Document not found for delete: {rel_path}")

        rel = self._rel_path(path)
        path.unlink()

        # Git commit
        commit_msg = f"kb: delete {rel} by {author}"
        return self._commit(commit_msg, author)

    # ──────────────────────────────────────────────────────────────────
    # Structure Operations
    # ──────────────────────────────────────────────────────────────────

    def list(self, rel_dir: str = "") -> List[str]:
        """List all markdown documents under directory (relative paths)."""
        dir_path = self._resolve_path(rel_dir) if rel_dir else self.root
        if not dir_path.exists():
            return []

        files: List[str] = []
        for path in dir_path.rglob("*.md"):
            # Skip search index and temp files
            if ".search_index" in path.parts:
                continue
            if path.name.startswith("."):
                continue
            files.append(self._rel_path(path))

        return sorted(files)

    def mkdir(self, rel_dir: str) -> None:
        """Create directory (auto-gitignored via .gitignore patterns)."""
        dir_path = self._resolve_path(rel_dir)
        dir_path.mkdir(parents=True, exist_ok=True)

    # ──────────────────────────────────────────────────────────────────
    # Search & Discovery
    # ──────────────────────────────────────────────────────────────────

    def search(self, query: str, limit: int = 20) -> List[SearchResult]:
        """Full-text search across all documents using SQLite FTS5.

        Falls back to simple grep if FTS5 not available.
        """
        # Try FTS5 first
        if self._fts5_available():
            return self._search_fts5(query, limit)

        # Fallback: simple grep
        return self._search_grep(query, limit)

    def _fts5_available(self) -> bool:
        """Check if SQLite FTS5 is available."""
        try:
            import sqlite3
            conn = sqlite3.connect(":memory:")
            conn.execute("CREATE VIRTUAL TABLE test USING fts5(content)")
            return True
        except Exception:
            return False

    def _init_search_index(self) -> None:
        """Initialize SQLite FTS5 search index."""
        if not self._fts5_available():
            return

        self._search_index_path.mkdir(exist_ok=True)
        db_path = self._search_index_path / "fts5.db"

        import sqlite3
        conn = sqlite3.connect(str(db_path))
        conn.execute("""
            CREATE TABLE IF NOT EXISTS docs (
                path TEXT PRIMARY KEY,
                title TEXT,
                content TEXT,
                tags TEXT,
                status TEXT,
                owner TEXT
            )
        """)
        conn.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(
                path, title, content, tags, status, owner,
                content='docs', content_rowid='rowid'
            )
        """)
        # Triggers to keep FTS in sync
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS docs_ai AFTER INSERT ON docs BEGIN
                INSERT INTO docs_fts(rowid, path, title, content, tags, status, owner)
                VALUES (new.rowid, new.path, new.title, new.content, new.tags, new.status, new.owner);
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS docs_ad AFTER DELETE ON docs BEGIN
                INSERT INTO docs_fts(docs_fts, rowid, path, title, content, tags, status, owner)
                VALUES ('delete', old.rowid, old.path, old.title, old.content, old.tags, old.status, old.owner);
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS docs_au AFTER UPDATE ON docs BEGIN
                INSERT INTO docs_fts(docs_fts, rowid, path, title, content, tags, status, owner)
                VALUES ('delete', old.rowid, old.path, old.title, old.content, old.tags, old.status, old.owner);
                INSERT INTO docs_fts(rowid, path, title, content, tags, status, owner)
                VALUES (new.rowid, new.path, new.title, new.content, new.tags, new.status, new.owner);
            END
        """)
        conn.commit()
        conn.close()

    def _rebuild_search_index(self) -> None:
        """Rebuild entire search index from documents."""
        if not self._fts5_available():
            return

        import sqlite3
        db_path = self._search_index_path / "fts5.db"
        conn = sqlite3.connect(str(db_path))

        # Clear existing
        conn.execute("DELETE FROM docs")
        conn.commit()

        # Re-index all documents
        for rel_path in self.list(""):
            try:
                body, fm = self.read_raw(rel_path)
                tags_str = " ".join(fm.tags)
                conn.execute(
                    "INSERT INTO docs (path, title, content, tags, status, owner) VALUES (?, ?, ?, ?, ?, ?)",
                    (rel_path, fm.title, body, tags_str, fm.status, fm.owner)
                )
            except Exception:
                continue

        conn.commit()
        conn.close()
        self._index_stale = False

    def _search_fts5(self, query: str, limit: int) -> List[SearchResult]:
        """Search using SQLite FTS5."""
        import sqlite3
        db_path = self._search_index_path / "fts5.db"
        if not db_path.exists():
            return []

        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row

        # Build FTS5 query (simple query string syntax)
        fts_query = " ".join(query.split())

        try:
            rows = conn.execute(
                """
                SELECT path, title, content, tags, status, owner,
                       bm25(docs_fts) as score
                FROM docs_fts
                WHERE docs_fts MATCH ?
                ORDER BY score
                LIMIT ?
                """,
                (fts_query, limit)
            ).fetchall()

            results = []
            for row in rows:
                # Generate snippet
                content = row["content"]
                snippet = self._make_snippet(content, query)
                results.append(SearchResult(
                    path=row["path"],
                    title=row["title"],
                    snippet=snippet,
                    score=row["score"],
                    tags=row["tags"].split() if row["tags"] else []
                ))

            return results
        except Exception:
            return []
        finally:
            conn.close()

    def _search_grep(self, query: str, limit: int) -> List[SearchResult]:
        """Fallback search using grep."""
        results: List[SearchResult] = []
        query_lower = query.lower()

        for rel_path in self.list(""):
            try:
                body, fm = self.read_raw(rel_path)
                if query_lower in body.lower() or query_lower in fm.title.lower():
                    snippet = self._make_snippet(body, query)
                    results.append(SearchResult(
                        path=rel_path,
                        title=fm.title,
                        snippet=snippet,
                        score=1.0,
                        tags=fm.tags
                    ))
            except Exception:
                continue

        return results[:limit]

    def _make_snippet(self, content: str, query: str, radius: int = 100) -> str:
        """Create a snippet around the first query match."""
        content_lower = content.lower()
        query_lower = query.lower()
        idx = content_lower.find(query_lower)
        if idx == -1:
            return content[:200] + ("..." if len(content) > 200 else "")

        start = max(0, idx - radius)
        end = min(len(content), idx + len(query) + radius)
        snippet = content[start:end]
        if start > 0:
            snippet = "..." + snippet
        if end < len(content):
            snippet = snippet + "..."
        return snippet

    def find_by_tag(self, tag: str) -> List[DocRef]:
        """Find documents by tag (from frontmatter)."""
        tag_lower = normalize_tag(tag)
        results: List[DocRef] = []

        for rel_path in self.list(""):
            try:
                fm = self.read_frontmatter(rel_path)
                if any(normalize_tag(t) == tag_lower for t in fm.tags):
                    results.append(DocRef(
                        path=rel_path,
                        title=fm.title,
                        tags=fm.tags,
                        status=fm.status,
                        owner=fm.owner
                    ))
            except Exception:
                continue

        return results

    def find_by_status(self, status: str) -> List[DocRef]:
        """Find documents by status (active/archived/draft)."""
        results: List[DocRef] = []

        for rel_path in self.list(""):
            try:
                fm = self.read_frontmatter(rel_path)
                if fm.status == status:
                    results.append(DocRef(
                        path=rel_path,
                        title=fm.title,
                        tags=fm.tags,
                        status=fm.status,
                        owner=fm.owner
                    ))
            except Exception:
                continue

        return results

    # ──────────────────────────────────────────────────────────────────
    # Tag Management
    # ──────────────────────────────────────────────────────────────────

    def add_tag(self, rel_path: str, tag: str, author: str = "kms-bot") -> str:
        """Add tag to document frontmatter."""
        body, fm = self.read_raw(rel_path)
        tag_norm = normalize_tag(tag)
        if tag_norm not in [normalize_tag(t) for t in fm.tags]:
            fm.tags.append(tag_norm)
            fm.updated = today_iso()
            return self.write(rel_path, body, author, frontmatter_obj=fm)
        return ""

    def remove_tag(self, rel_path: str, tag: str, author: str = "kms-bot") -> str:
        """Remove tag from document frontmatter."""
        body, fm = self.read_raw(rel_path)
        tag_norm = normalize_tag(tag)
        fm.tags = [t for t in fm.tags if normalize_tag(t) != tag_norm]
        fm.updated = today_iso()
        return self.write(rel_path, body, author, frontmatter_obj=fm)

    def get_tags(self, rel_path: str) -> List[str]:
        """Get all tags for document."""
        fm = self.read_frontmatter(rel_path)
        return fm.tags

    # ──────────────────────────────────────────────────────────────────
    # History & Versioning
    # ──────────────────────────────────────────────────────────────────

    def history(self, rel_path: str, limit: int = 50) -> List[Version]:
        """Get commit history for document."""
        rel = self._resolve_path(rel_path)
        rel_str = self._rel_path(rel)

        try:
            result = _kb_run(
                [self.GIT_EXE, "log", "--oneline", f"-{limit}", "--", rel_str],
                cwd=self.root, capture_output=True, text=True
            )
            if result.returncode != 0 or not result.stdout.strip():
                return []

            versions = []
            for line in result.stdout.strip().split("\n"):
                parts = line.split(" ", 1)
                if len(parts) >= 1:
                    commit_hash = parts[0]
                    message = parts[1] if len(parts) > 1 else ""

                    # Get author and date
                    detail_result = _kb_run(
                        [self.GIT_EXE, "show", "-s", "--format=%an|%ai", commit_hash],
                        cwd=self.root, capture_output=True, text=True
                    )
                    author = "unknown"
                    date = ""
                    if detail_result.returncode == 0:
                        detail_parts = detail_result.stdout.strip().split("|")
                        if len(detail_parts) >= 2:
                            author = detail_parts[0]
                            date = detail_parts[1]

                    versions.append(Version(
                        commit_hash=commit_hash,
                        author=author,
                        date=date,
                        message=message,
                        files=[rel_str]
                    ))
            return versions
        except Exception:
            return []

    def diff(self, rel_path: str, v1: str, v2: str) -> str:
        """Diff between two versions (commit hashes or 'HEAD')."""
        rel = self._resolve_path(rel_path)
        rel_str = self._rel_path(rel)

        try:
            result = _kb_run(
                [self.GIT_EXE, "diff", v1, v2, "--", rel_str],
                cwd=self.root, capture_output=True, text=True
            )
            if result.returncode != 0:
                return f"Diff failed: {result.stderr}"
            return result.stdout
        except Exception as e:
            return f"Diff failed: {e}"

    def blame(self, rel_path: str) -> BlameResult:
        """Line-by-line authorship attribution."""
        rel = self._resolve_path(rel_path)
        rel_str = self._rel_path(rel)

        try:
            blame_output = _kb_run(
                [self.GIT_EXE, "blame", "-l", rel_str],
                cwd=self.root, capture_output=True, text=True
            )
            if blame_output.returncode != 0 or not blame_output.stdout.strip():
                return BlameResult(path=rel_path, lines=[])

            lines = []
            for line in blame_output.stdout.split("\n"):
                if not line.strip():
                    continue
                # Format: commit_hash (author date line_num) content
                parts = line.split(")", 1)
                if len(parts) == 2:
                    header = parts[0] + ")"
                    content = parts[1].lstrip()
                    # Extract author from header
                    author_match = re.search(r"\((.*?)\s+\d{4}-\d{2}-\d{2}", header)
                    author = author_match.group(1) if author_match else "unknown"
                    lines.append((header, author, content))
            return BlameResult(path=rel_path, lines=lines)
        except Exception:
            return BlameResult(path=rel_path, lines=[])

    # ──────────────────────────────────────────────────────────────────
    # Index & Navigation
    # ──────────────────────────────────────────────────────────────────

    def index(self) -> str:
        """Generate auto-updated KB index (markdown)."""
        if not self._index_stale and self._index_cache:
            return self._index_cache

        lines = ["# Team Knowledge Base", ""]
        lines.append(f"**Team:** {self.team_name}")
        lines.append(f"**Generated:** {today_iso()}")
        lines.append("")

        # Categorize by directory
        categories = {
            "plans": "## Plans",
            "decisions": "## Decisions (ADRs)",
            "references": "## References",
            "runbooks": "## Runbooks",
            "onboarding": "## Onboarding",
            "archive": "## Archive",
            "charter": "## Charter",
        }

        for cat_dir, cat_title in categories.items():
            files = self.list(cat_dir)
            if not files:
                continue
            lines.append(cat_title)
            for f in files:
                try:
                    fm = self.read_frontmatter(f)
                    status_badge = f" *({fm.status})*"
                    lines.append(f"- [{fm.title}]({f}){status_badge}")
                except Exception:
                    lines.append(f"- [{f}]({f})")
            lines.append("")

        # Root-level files
        root_files = [f for f in self.list("") if "/" not in f]
        if root_files:
            lines.append("## Root")
            for f in root_files:
                try:
                    fm = self.read_frontmatter(f)
                    status_badge = f" *({fm.status})*"
                    lines.append(f"- [{fm.title}]({f}){status_badge}")
                except Exception:
                    lines.append(f"- [{f}]({f})")
            lines.append("")

        self._index_cache = "\n".join(lines)
        self._index_stale = False

        # Write index.md
        index_path = self.root / "index.md"
        index_path.write_text(self._index_cache, encoding="utf-8")

        return self._index_cache

    def get_index(self) -> str:
        """Get cached index (rebuilds if stale)."""
        return self.index()

    def mark_index_stale(self) -> None:
        """Mark index as stale (call after writes)."""
        self._index_stale = True
        self._index_cache = None

    # ──────────────────────────────────────────────────────────────────
    # Factory / Helpers
    # ──────────────────────────────────────────────────────────────────

    @staticmethod
    def create_for_team(team_root: Union[str, Path], team_name: str = "") -> "TeamKB":
        """Factory: create TeamKB for a team."""
        kb_root = Path(team_root) / "kb"
        return TeamKB(kb_root, team_name)

    def get_repo_status(self) -> Dict[str, Any]:
        """Get git repository status."""
        git_dir = self.root / ".git"
        if not git_dir.exists():
            return {"initialized": False}

        try:
            branch_result = _kb_run(
                [self.GIT_EXE, "branch", "--show-current"],
                cwd=self.root, capture_output=True, text=True
            )
            head_result = _kb_run(
                [self.GIT_EXE, "rev-parse", "--short", "HEAD"],
                cwd=self.root, capture_output=True, text=True
            )
            status_result = _kb_run(
                [self.GIT_EXE, "status", "--porcelain"],
                cwd=self.root, capture_output=True, text=True
            )
            return {
                "initialized": True,
                "branch": branch_result.stdout.strip(),
                "head": head_result.stdout.strip(),
                "dirty": bool(status_result.stdout.strip()),
                "untracked": len([l for l in status_result.stdout.strip().split("\n") if l.startswith("??")]),
            }
        except Exception as e:
            return {"initialized": True, "error": str(e)}


# ──────────────────────────────────────────────────────────────────────
# Module-level helpers for CLI integration
# ──────────────────────────────────────────────────────────────────────

def get_team_kb(team_name: str, session_root: Optional[Path] = None) -> TeamKB:
    """Get TeamKB instance for a team.

    Args:
        team_name: Team name (e.g., "synapse")
        session_root: Optional session root path (defaults to default session)

    Returns:
        TeamKB instance
    """
    from herdr_team import paths

    if session_root is None:
        # Use default session root from environment
        import os
        session_root = os.path.expanduser("~/.herdr/teams")

    kb_root = Path(session_root) / team_name / "kb"
    return TeamKB(kb_root, team_name)