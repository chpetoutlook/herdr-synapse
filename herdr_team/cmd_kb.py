"""CLI commands for synapse-kms Team Knowledge Base."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from herdr_team.kb import TeamKB, get_team_kb, KBError, KBNotFoundError, KBValidationError
from herdr_team.kb_schema import Frontmatter, validate_frontmatter
from herdr_team.cli import Command, HerdrTeamError, EXIT_OK, EXIT_USAGE
from herdr_team import paths


# ──────────────────────────────────────────────────────────────────────
# Command: kb read
# ──────────────────────────────────────────────────────────────────────

def _add_read_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path", help="Document path (e.g., plans/TIER3_PLAN.md)")
    parser.add_argument("--frontmatter", action="store_true", help="Include frontmatter in output")
    parser.add_argument("--raw", action="store_true", help="Output raw markdown (no formatting)")


def _run_read(args: argparse.Namespace) -> int:
    kb = get_team_kb(args.team)
    try:
        if args.frontmatter:
            body, fm = kb.read_raw(args.path)
            if args.raw:
                print(body)
            else:
                if getattr(args, "json", False):
                    print(json.dumps({"path": args.path, "frontmatter": fm.to_dict(), "content": body}))
                else:
                    print(f"--- {args.path} ---")
                    print(f"Title: {fm.title}")
                    print(f"Status: {fm.status}")
                    print(f"Owner: {fm.owner}")
                    print(f"Tags: {', '.join(fm.tags)}")
                    print(f"Created: {fm.created}")
                    print(f"Updated: {fm.updated}")
                    print()
                    print(body)
        else:
            content = kb.read(args.path)
            if args.raw:
                print(content)
            else:
                if getattr(args, "json", False):
                    print(json.dumps({"path": args.path, "content": content}))
                else:
                    print(content)
    except KBNotFoundError as e:
        raise HerdrTeamError("kb_not_found", str(e))
    except KBError as e:
        raise HerdrTeamError("kb_error", str(e))
    return EXIT_OK


CMD_KB_READ = Command(
    name="kb-read",
    help="Read a KB document",
    add_arguments=_add_read_args,
    run=_run_read,
)


# ──────────────────────────────────────────────────────────────────────
# Command: kb write
# ──────────────────────────────────────────────────────────────────────

def _add_write_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path", help="Document path (e.g., plans/MY_PLAN.md)")
    parser.add_argument("--content", help="Markdown content (or read from stdin with -)")
    parser.add_argument("--frontmatter", help="Frontmatter as JSON string")
    parser.add_argument("--file", help="Read content from file")
    parser.add_argument("--title", help="Document title (auto-generated from path if omitted)")
    parser.add_argument("--tags", help="Comma-separated tags (e.g., plan,tier3,active)")
    parser.add_argument("--status", choices=["active", "archived", "draft"], default="active")
    parser.add_argument("--owner", help="Document owner (defaults to current user)")


def _run_write(args: argparse.Namespace) -> int:
    # Get content
    if args.file:
        content = Path(args.file).read_text(encoding="utf-8")
    elif args.content == "-":
        content = sys.stdin.read()
    elif args.content:
        content = args.content
    else:
        raise HerdrTeamError("kb_no_content", "provide --content, --content -, or --file")

    # Parse frontmatter
    fm_data: Dict[str, Any] = {}
    if args.frontmatter:
        try:
            fm_data = json.loads(args.frontmatter)
        except json.JSONDecodeError as e:
            raise HerdrTeamError("kb_invalid_frontmatter", f"invalid JSON: {e}")

    # Auto-fill from args
    if args.title:
        fm_data["title"] = args.title
    if args.tags:
        fm_data["tags"] = [t.strip() for t in args.tags.split(",")]
    if args.status:
        fm_data["status"] = args.status
    if args.owner:
        fm_data["owner"] = args.owner

    # Validate frontmatter (auto-fill missing required fields)
    fm_data.setdefault("owner", args.owner or "cli-user")
    fm_data.setdefault("created", __import__("datetime").date.today().isoformat())
    fm_data.setdefault("updated", __import__("datetime").date.today().isoformat())
    valid, errors = validate_frontmatter(fm_data)
    if not valid:
        raise HerdrTeamError("kb_invalid_frontmatter", f"frontmatter errors: {', '.join(errors)}")

    kb = get_team_kb(args.team)
    author = args.owner or "cli-user"

    try:
        commit = kb.write(args.path, content, author=author, frontmatter=fm_data)
        if getattr(args, "json", False):
            print(json.dumps({"path": args.path, "commit": commit}))
        else:
            print(f"Written: {args.path} (commit: {commit[:8]})")
    except KBValidationError as e:
        raise HerdrTeamError("kb_validation_error", str(e))
    except KBError as e:
        raise HerdrTeamError("kb_error", str(e))
    return EXIT_OK


CMD_KB_WRITE = Command(
    name="kb-write",
    help="Create or overwrite a KB document",
    add_arguments=_add_write_args,
    run=_run_write,
)


# ──────────────────────────────────────────────────────────────────────
# Command: kb append
# ──────────────────────────────────────────────────────────────────────

def _add_append_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path", help="Document path (e.g., plans/TIER3_PLAN.md)")
    parser.add_argument("--content", help="Content to append (or read from stdin with -)")
    parser.add_argument("--file", help="Read content from file")


def _run_append(args: argparse.Namespace) -> int:
    # Get content
    if args.file:
        content = Path(args.file).read_text(encoding="utf-8")
    elif args.content == "-":
        content = sys.stdin.read()
    elif args.content:
        content = args.content
    else:
        raise HerdrTeamError("kb_no_content", "provide --content, --content -, or --file")

    kb = get_team_kb(args.team)
    author = "cli-user"

    try:
        commit = kb.append(args.path, content, author=author)
        if getattr(args, "json", False):
            print(json.dumps({"path": args.path, "commit": commit}))
        else:
            print(f"Appended: {args.path} (commit: {commit[:8]})")
    except KBNotFoundError as e:
        raise HerdrTeamError("kb_not_found", str(e))
    except KBError as e:
        raise HerdrTeamError("kb_error", str(e))
    return EXIT_OK


CMD_KB_APPEND = Command(
    name="kb-append",
    help="Append content to a KB document",
    add_arguments=_add_append_args,
    run=_run_append,
)


# ──────────────────────────────────────────────────────────────────────
# Command: kb list
# ──────────────────────────────────────────────────────────────────────

def _add_list_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("dir", nargs="?", default="", help="Directory to list (e.g., plans/)")


def _run_list(args: argparse.Namespace) -> int:
    kb = get_team_kb(args.team)
    try:
        files = kb.list(args.dir)
        if getattr(args, "json", False):
            print(json.dumps({"dir": args.dir, "files": files}))
        else:
            for f in files:
                print(f)
    except KBError as e:
        raise HerdrTeamError("kb_error", str(e))
    return EXIT_OK


CMD_KB_LIST = Command(
    name="kb-list",
    help="List KB documents in a directory",
    add_arguments=_add_list_args,
    run=_run_list,
)


# ──────────────────────────────────────────────────────────────────────
# Command: kb search
# ──────────────────────────────────────────────────────────────────────

def _add_search_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("query", nargs="?", help="Search query (omit for tag search)")
    parser.add_argument("--tag", help="Search by tag (e.g., decision:adr)")
    parser.add_argument("--status", help="Filter by status (active/archived/draft)")
    parser.add_argument("--limit", type=int, default=20, help="Max results")


def _run_search(args: argparse.Namespace) -> int:
    kb = get_team_kb(args.team)

    try:
        if args.tag:
            results = kb.find_by_tag(args.tag)
            output = [{"path": r.path, "title": r.title, "tags": r.tags, "status": r.status, "owner": r.owner} for r in results]
        elif args.status:
            results = kb.find_by_status(args.status)
            output = [{"path": r.path, "title": r.title, "tags": r.tags, "status": r.status, "owner": r.owner} for r in results]
        elif args.query:
            results = kb.search(args.query, limit=args.limit)
            output = [{"path": r.path, "title": r.title, "snippet": r.snippet, "score": r.score, "tags": r.tags} for r in results]
        else:
            raise HerdrTeamError("kb_no_query", "provide query, --tag, or --status")

        if getattr(args, "json", False):
            print(json.dumps({"results": output}))
        else:
            for r in output:
                if "snippet" in r:
                    print(f"{r['path']}: {r['title']} (score: {r['score']:.3f})")
                    print(f"  {r['snippet'][:120]}...")
                    print(f"  tags: {', '.join(r['tags'])}")
                else:
                    print(f"{r['path']}: {r['title']} [{r['status']}]")
                    print(f"  owner: {r['owner']}  tags: {', '.join(r['tags'])}")
                print()
    except KBError as e:
        raise HerdrTeamError("kb_error", str(e))
    return EXIT_OK


CMD_KB_SEARCH = Command(
    name="kb-search",
    help="Search KB documents (full-text or by tag/status)",
    add_arguments=_add_search_args,
    run=_run_search,
)


# ──────────────────────────────────────────────────────────────────────
# Command: kb index
# ──────────────────────────────────────────────────────────────────────

def _add_index_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--rebuild", action="store_true", help="Force rebuild search index")
    parser.add_argument("--output", help="Write index to file instead of stdout")


def _run_index(args: argparse.Namespace) -> int:
    kb = get_team_kb(args.team)

    try:
        if args.rebuild:
            kb._rebuild_search_index()
            if not getattr(args, "json", False):
                print("Search index rebuilt", file=sys.stderr)

        index_md = kb.index()

        if args.output:
            Path(args.output).write_text(index_md, encoding="utf-8")
            if not getattr(args, "json", False):
                print(f"Index written to {args.output}")
        else:
            if getattr(args, "json", False):
                print(json.dumps({"index": index_md}))
            else:
                print(index_md)
    except KBError as e:
        raise HerdrTeamError("kb_error", str(e))
    return EXIT_OK


CMD_KB_INDEX = Command(
    name="kb-index",
    help="Generate or rebuild KB index",
    add_arguments=_add_index_args,
    run=_run_index,
)


# ──────────────────────────────────────────────────────────────────────
# Command: kb history
# ──────────────────────────────────────────────────────────────────────

def _add_history_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path", help="Document path")
    parser.add_argument("--limit", type=int, default=20, help="Max history entries")


def _run_history(args: argparse.Namespace) -> int:
    kb = get_team_kb(args.team)

    try:
        history = kb.history(args.path, limit=args.limit)
        if getattr(args, "json", False):
            print(json.dumps({"path": args.path, "history": [
                {"commit": v.commit_hash, "author": v.author, "date": v.date, "message": v.message}
                for v in history
            ]}))
        else:
            for v in history:
                print(f"{v.commit_hash[:8]} {v.author} {v.date[:10]} {v.message}")
    except KBNotFoundError as e:
        raise HerdrTeamError("kb_not_found", str(e))
    except KBError as e:
        raise HerdrTeamError("kb_error", str(e))
    return EXIT_OK


CMD_KB_HISTORY = Command(
    name="kb-history",
    help="Show document commit history",
    add_arguments=_add_history_args,
    run=_run_history,
)


# ──────────────────────────────────────────────────────────────────────
# Command: kb diff
# ──────────────────────────────────────────────────────────────────────

def _add_diff_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path", help="Document path")
    parser.add_argument("v1", help="First commit hash (or HEAD)")
    parser.add_argument("v2", help="Second commit hash (or HEAD)")


def _run_diff(args: argparse.Namespace) -> int:
    kb = get_team_kb(args.team)

    try:
        diff = kb.diff(args.path, args.v1, args.v2)
        if getattr(args, "json", False):
            print(json.dumps({"path": args.path, "v1": args.v1, "v2": args.v2, "diff": diff}))
        else:
            print(diff)
    except KBNotFoundError as e:
        raise HerdrTeamError("kb_not_found", str(e))
    except KBError as e:
        raise HerdrTeamError("kb_error", str(e))
    return EXIT_OK


CMD_KB_DIFF = Command(
    name="kb-diff",
    help="Diff document between two versions",
    add_arguments=_add_diff_args,
    run=_run_diff,
)


# ──────────────────────────────────────────────────────────────────────
# Command: kb blame
# ──────────────────────────────────────────────────────────────────────

def _add_blame_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path", help="Document path")


def _run_blame(args: argparse.Namespace) -> int:
    kb = get_team_kb(args.team)

    try:
        blame = kb.blame(args.path)
        if getattr(args, "json", False):
            print(json.dumps({"path": args.path, "blame": [
                {"line": h, "author": a, "content": c}
                for h, a, c in blame.lines
            ]}))
        else:
            for h, a, c in blame.lines:
                print(f"{a:20} {h} {c}")
    except KBNotFoundError as e:
        raise HerdrTeamError("kb_not_found", str(e))
    except KBError as e:
        raise HerdrTeamError("kb_error", str(e))
    return EXIT_OK


CMD_KB_BLAME = Command(
    name="kb-blame",
    help="Show line-by-line authorship (git blame)",
    add_arguments=_add_blame_args,
    run=_run_blame,
)


# ──────────────────────────────────────────────────────────────────────
# Command: kb tag
# ──────────────────────────────────────────────────────────────────────

def _add_tag_args(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="tag_action", metavar="<action>")
    subparsers.required = True

    # tag add
    add_parser = subparsers.add_parser("add", help="Add tag to document")
    add_parser.add_argument("path", help="Document path")
    add_parser.add_argument("--tag", required=True, help="Tag to add (e.g., priority:high)")

    # tag remove
    remove_parser = subparsers.add_parser("remove", help="Remove tag from document")
    remove_parser.add_argument("path", help="Document path")
    remove_parser.add_argument("--tag", required=True, help="Tag to remove")

    # tag list
    list_parser = subparsers.add_parser("list", help="List tags on document")
    list_parser.add_argument("path", help="Document path")


def _run_tag(args: argparse.Namespace) -> int:
    kb = get_team_kb(args.team)
    author = "cli-user"

    try:
        if args.tag_action == "add":
            commit = kb.add_tag(args.path, args.tag, author=author)
            if getattr(args, "json", False):
                print(json.dumps({"path": args.path, "tag": args.tag, "commit": commit}))
            else:
                print(f"Tag added: {args.tag} to {args.path} (commit: {commit[:8]})")
        elif args.tag_action == "remove":
            commit = kb.remove_tag(args.path, args.tag, author=author)
            if getattr(args, "json", False):
                print(json.dumps({"path": args.path, "tag": args.tag, "commit": commit}))
            else:
                print(f"Tag removed: {args.tag} from {args.path} (commit: {commit[:8]})")
        elif args.tag_action == "list":
            tags = kb.get_tags(args.path)
            if getattr(args, "json", False):
                print(json.dumps({"path": args.path, "tags": tags}))
            else:
                print(f"Tags on {args.path}: {', '.join(tags) if tags else '(none)'}")
    except KBNotFoundError as e:
        raise HerdrTeamError("kb_not_found", str(e))
    except KBError as e:
        raise HerdrTeamError("kb_error", str(e))
    return EXIT_OK


CMD_KB_TAG = Command(
    name="kb-tag",
    help="Manage document tags",
    add_arguments=_add_tag_args,
    run=_run_tag,
)


# ──────────────────────────────────────────────────────────────────────
# Command: kb init
# ──────────────────────────────────────────────────────────────────────

def _add_init_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--force", action="store_true", help="Re-initialize even if KB exists")


def _run_init(args: argparse.Namespace) -> int:
    from herdr_team import paths

    try:
        layout = paths.resolve_layout(args.env, team=args.team)
        kb_root = layout.config_dir / "teams" / args.team / "kb"

        if kb_root.exists() and not args.force:
            raise HerdrTeamError("kb_exists", f"KB already exists at {kb_root} (use --force to reinitialize)")

        # Create directory structure
        dirs = ["plans", "decisions", "references", "runbooks", "onboarding", "archive", "charter"]
        for d in dirs:
            (kb_root / d).mkdir(parents=True, exist_ok=True)

        # Initialize TeamKB (creates git repo)
        kb = TeamKB(kb_root, args.team)

        if getattr(args, "json", False):
            print(json.dumps({"team": args.team, "kb_root": str(kb_root), "initialized": True}))
        else:
            print(f"Initialized KB for team '{args.team}' at {kb_root}")
            print("Created directories:", ", ".join(dirs))

    except KBError as e:
        raise HerdrTeamError("kb_error", str(e))
    return EXIT_OK


CMD_KB_INIT = Command(
    name="kb-init",
    help="Initialize KB structure for a team",
    add_arguments=_add_init_args,
    run=_run_init,
)


# ──────────────────────────────────────────────────────────────────────
# Export COMMANDS
# ──────────────────────────────────────────────────────────────────────

COMMANDS = [
    CMD_KB_READ,
    CMD_KB_WRITE,
    CMD_KB_APPEND,
    CMD_KB_LIST,
    CMD_KB_SEARCH,
    CMD_KB_INDEX,
    CMD_KB_HISTORY,
    CMD_KB_DIFF,
    CMD_KB_BLAME,
    CMD_KB_TAG,
    CMD_KB_INIT,
]