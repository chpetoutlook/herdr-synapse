"""Governed release of an operator freeze (W-308).

The CimaV6 FREEZE REGISTER (`FREEZE-REGISTER.paths`) is an append-only list of
paths the sweep/prune/gc scripts must never touch. Its reader
(``code/safety/freeze_register.sh``) FAILS CLOSED: a missing, unreadable,
malformed or unmirrored register freezes everything. So a release is a governed
rewrite of BOTH the register and its tracked mirror - never a silent edit.

Two seats, one release:

1. ``request`` - a manager/lead names the exact entry (never a pattern, never
   "all") and the reason. Nothing changes yet.
2. ``verify`` - a SECOND, party-distinct manager/lead confirms. Only then are
   the entry removed from the register and the mirror, one audit row written
   with both seats and the reason, and the queue free to proceed.

Safety rules: an entry of a safety kind (REF, STORE, OBJ) is refused to the
two-seat path; the operator's in-person release (a trusted console origin) is
the only way past. Nothing is ever lifted implicitly - the entry must be named
twice.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from herdr_team.errors import EXIT_REFUSED, HerdrTeamError
from herdr_team.operator_unblock import same_principal

DEFAULT_REGISTER = '~/_archives/cimav6/FREEZE-REGISTER.paths'
#: Kinds a two-seat lift may never touch: they protect refs, stores and objects
#: whose loss is not a path deletion (the operator releases those in person).
SAFETY_KINDS = ('REF', 'STORE', 'OBJ')
KINDS = ('DIR', 'FILE', 'GLOB', 'REF', 'OBJ', 'STORE')
REQUEST_FILE = 'freeze-lift.json'


def _refuse(code: str, message: str, **details: Any) -> None:
    raise HerdrTeamError(code, message, EXIT_REFUSED, details)


def register_path(env: Optional[Dict[str, str]] = None) -> Path:
    env = env if env is not None else os.environ
    return Path(env.get('FREEZE_REGISTER_FILE') or DEFAULT_REGISTER).expanduser()


def mirror_path(env: Optional[Dict[str, str]] = None) -> Optional[Path]:
    env = env if env is not None else os.environ
    if env.get('FREEZE_REGISTER_MIRROR'):
        return Path(env['FREEZE_REGISTER_MIRROR']).expanduser()
    if env.get('FREEZE_REGISTER_FILE'):
        return None  # a fixture register has no mirror unless one is named
    return Path(r'C:\Users\LOU\Documents\GitHub\private\Tooling\git\code\safety\FREEZE-REGISTER.paths.mirror')


def read_register(path: Path) -> List[Dict[str, str]]:
    """The register entries, or a refusal (fail closed, like the shell reader)."""
    try:
        raw = path.read_text(encoding='utf-8', errors='replace')
    except OSError as err:
        _refuse('freeze_unreadable', "the freeze register is unreadable: {}".format(err), register=os.fspath(path))
    entries: List[Dict[str, str]] = []
    for number, line in enumerate(raw.splitlines(), 1):
        line = line.rstrip('\r')
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        kind, sep, value = line.partition('|')
        if not sep or not value:
            _refuse('freeze_malformed', "the register line {} has no KIND|value: {}".format(number, line[:120]),
                    line=number)
        if kind not in KINDS:
            _refuse('freeze_malformed', "unknown KIND {!r} at line {}".format(kind, number), line=number)
        entries.append({'kind': kind, 'value': value, 'line': number})
    if not entries:
        _refuse('freeze_empty', "the register lists no entries - refusing (fail closed)")
    return entries


def status(env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """The active freeze: its register, every entry and the safety ones."""
    path = register_path(env)
    entries = read_register(path)
    mirror = mirror_path(env)
    mirror_state = 'not compared'
    if mirror is not None:
        try:
            same = path.read_text(encoding='utf-8').replace('\r', '') == mirror.read_text(encoding='utf-8').replace('\r', '')
            mirror_state = 'in sync' if same else 'DIFFERS - sweeps refuse'
        except OSError as err:
            mirror_state = 'unreadable: {}'.format(err)
    return {'register': os.fspath(path), 'entries': len(entries),
            'safety_entries': [e for e in entries if e['kind'] in SAFETY_KINDS],
            'mirror': mirror_state, 'source': 'operator freeze (register + mirror)'}


def _request_path(team_paths: Any) -> Path:
    return Path(team_paths.root) / REQUEST_FILE


def _load_request(team_paths: Any) -> Optional[Dict[str, Any]]:
    try:
        doc = json.loads(_request_path(team_paths).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _request_id(entry: str, by: str, at: str) -> str:
    return hashlib.sha256('{}|{}|{}'.format(entry, by, at).encode()).hexdigest()[:12]


def request_lift(team_paths: Any, author: Dict[str, Any], entry: str, reason: str,
                 env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Seat 1: name one exact entry and why. Changes nothing."""
    if not str(reason or '').strip():
        _refuse('freeze_no_reason', "a lift says why")
    entries = read_register(register_path(env))
    match = [e for e in entries if e['value'] == entry or os.fspath(e['value']) == entry]
    if not match:
        _refuse('freeze_entry_absent', "{} is not in the register - nothing to lift".format(entry), entry=entry)
    found = match[0]
    if found['kind'] in SAFETY_KINDS:
        _refuse('freeze_safety_hold',
                "{} is a {} entry - a safety hold is released by the operator in person, not by two seats".format(entry, found['kind']),
                entry=entry, kind=found['kind'])
    if any(ch in entry for ch in ('*', '?')):
        _refuse('freeze_implicit', "a lift names one exact entry, never a pattern")
    import time
    at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    doc = {'id': _request_id(entry, author.get('name'), at), 'entry': entry, 'kind': found['kind'],
           'reason': str(reason), 'requested_by': author.get('name'), 'requested_at': at,
           'requested_principal': author.get('principal_id') or author.get('terminal_id'),
           'verified_by': None, 'verified_at': None}
    _request_path(team_paths).write_text(json.dumps(doc, indent=1) + '\n', encoding='utf-8')
    return doc


def verify_lift(team_paths: Any, verifier: Dict[str, Any], request_id: str,
                env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Seat 2: a party-distinct manager/lead confirms; only now is the entry removed."""
    doc = _load_request(team_paths)
    if not doc or doc.get('id') != request_id:
        _refuse('freeze_no_request', "no pending lift with id {}".format(request_id), id=request_id)
    if doc.get('verified_by'):
        _refuse('freeze_already_lifted', "{} was already verified by {}".format(request_id, doc['verified_by']))
    principal = doc.get('requested_principal')
    requester = {'name': doc.get('requested_by'), 'principal_id': principal, 'terminal_id': principal}
    if same_principal(verifier, requester) or verifier.get('name') == doc.get('requested_by'):
        _refuse('freeze_self_verify', "the requester cannot verify its own lift - a second, party-distinct seat confirms",
                requester=doc.get('requested_by'), verifier=verifier.get('name'))
    path = register_path(env)
    entries = read_register(path)
    target = doc.get('entry')
    keep = [e for e in entries if e['value'] != target]
    if len(keep) == len(entries):
        _refuse('freeze_entry_absent', "{} is no longer in the register".format(target))
    # the register is rewritten (not appended): the governed exception to append-only
    # is exactly this two-seat release; the mirror is updated or every sweep refuses.
    text = _render(path.read_text(encoding='utf-8', errors='replace'), target)
    path.write_text(text, encoding='utf-8', newline='')
    mirror = mirror_path(env)
    if mirror is not None and mirror.exists():
        mtext = _render(mirror.read_text(encoding='utf-8', errors='replace'), target)
        mirror.write_text(mtext, encoding='utf-8', newline='')
    import time
    doc['verified_by'] = verifier.get('name')
    doc['verified_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    _request_path(team_paths).write_text(json.dumps(doc, indent=1) + '\n', encoding='utf-8')
    return doc


def _render(text: str, target: str) -> str:
    """``text`` with the exact entry line removed, every other byte kept."""
    out = []
    for line in text.splitlines(keepends=True):
        body = line.rstrip('\r\n')
        kind, sep, value = body.partition('|')
        if sep and value == target:
            continue
        out.append(line)
    return ''.join(out)


def operator_release(team_paths: Any, author: Dict[str, Any], entry: str, reason: str,
                     env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """The operator in person: the only path that may release a safety hold.

    ``author`` must be a trusted console origin (trusted_human) - a delegate or
    an agent is refused, even after two seats.
    """
    if not author.get('trusted_human'):
        _refuse('freeze_operator_only', "only the operator in person releases a safety hold")
    if not str(reason or '').strip():
        _refuse('freeze_no_reason', "a release says why")
    path = register_path(env)
    entries = read_register(path)
    if not any(e['value'] == entry for e in entries):
        _refuse('freeze_entry_absent', "{} is not in the register".format(entry))
    path.write_text(_render(path.read_text(encoding='utf-8', errors='replace'), entry), encoding='utf-8', newline='')
    mirror = mirror_path(env)
    if mirror is not None and mirror.exists():
        mirror.write_text(_render(mirror.read_text(encoding='utf-8', errors='replace'), entry), encoding='utf-8', newline='')
    import time
    return {'entry': entry, 'reason': reason, 'released_by': author.get('name'),
            'released_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'operator': True}
