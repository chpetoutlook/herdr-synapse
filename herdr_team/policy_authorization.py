"""The standing policy authorization (W-309).

The operator's standing policy - anything needing the operator's touch is
pre-authorized when the recommended path is taken and verified safe by
stakeholders plus one other manager/lead - made mechanical, for the operator
gates.

A **policy_authorization** record says: on this team, for this action, the
recommended path was verified by TWO party-distinct seats. The gates consult it
AFTER their human/operator/superuser checks (never instead of them):

* one seat alone never authorizes (a record is pending until the second seat);
* the two seats must be party-distinct from each other;
* a SAFETY action is never authorized - a HOLD, a grant, a designation, a
  dissolution stay the operator's (an engine safety gate is never lifted);
* every use is audited with both seats and the recommended path, and a record
  can be revoked - the authorization is reversible.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from herdr_team.errors import EXIT_REFUSED, HerdrTeamError
from herdr_team.operator_unblock import same_principal

RECORDS_NAME = 'policy-authorizations.jsonl'
#: Actions the standing policy can never authorize: engine safety gates, grants
#: and designations, and team lifecycle. Matched case-insensitively as a substring.
SAFETY_ACTIONS = ('grant', 'designate', 'superuser', 'freeze', 'hold', 'dissolve', 'teardown', 'wipe',
                  'charter', 'rules', 'instructions')


def _refuse(code: str, message: str, **details: Any) -> None:
    raise HerdrTeamError(code, message, EXIT_REFUSED, details)


def records_path(team_paths: Any) -> Path:
    return Path(team_paths.root) / RECORDS_NAME


def is_safety_action(action: str) -> bool:
    text = str(action or '').lower()
    return any(word in text for word in SAFETY_ACTIONS)


def _read(team_paths: Any) -> List[Dict[str, Any]]:
    try:
        raw = records_path(team_paths).read_text(encoding='utf-8')
    except OSError:
        return []
    out = []
    for line in raw.splitlines():
        if line.strip():
            try:
                doc = json.loads(line)
            except ValueError:
                continue
            if isinstance(doc, dict):
                out.append(doc)
    return out


def _append(team_paths: Any, doc: Dict[str, Any]) -> None:
    path = records_path(team_paths)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a', encoding='utf-8') as handle:
        handle.write(json.dumps(doc, sort_keys=True) + '\n')


def _seat(author: Dict[str, Any]) -> Dict[str, Any]:
    return {'name': author.get('name'), 'principal': author.get('principal_id') or author.get('terminal_id'),
            'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}


def propose(team_paths: Any, author: Dict[str, Any], action: str, recommended_path: str,
            target: Optional[str] = None) -> Dict[str, Any]:
    """Seat 1: name the action and the recommended path. Nothing is authorized yet."""
    if is_safety_action(action):
        _refuse('policy_safety_action',
                "{} is an engine safety gate or an authority grant - the standing policy never lifts it".format(action),
                action=action)
    if not str(recommended_path or '').strip():
        _refuse('policy_no_path', "a proposal names the recommended path it authorizes")
    seats = [_seat(author)]
    doc = {'id': hashlib.sha256('{}|{}|{}'.format(team_paths.team if hasattr(team_paths, 'team') else team_paths.name,
                                                 action, seats[0]['at']).encode()).hexdigest()[:12],
           'team': getattr(team_paths, 'team', None) or getattr(team_paths, 'name', None),
           'action': str(action), 'target': target, 'recommended_path': str(recommended_path),
           'seats': seats, 'verified': False, 'revoked': False}
    _append(team_paths, doc)
    return doc


def verify(team_paths: Any, verifier: Dict[str, Any], record_id: str) -> Dict[str, Any]:
    """Seat 2: a party-distinct seat confirms; only then is the record active."""
    pending = next((r for r in reversed(_read(team_paths))
                    if r.get('id') == record_id and not r.get('revoked')), None)
    if pending is None:
        _refuse('policy_no_record', "no authorization {} on this team".format(record_id))
    if pending.get('verified'):
        _refuse('policy_already_verified', "{} already has two seats".format(record_id))
    first = (pending.get('seats') or [{}])[0]
    if same_principal(verifier, {'name': first.get('name'), 'principal_id': first.get('principal'),
                                 'terminal_id': first.get('principal')}) or verifier.get('name') == first.get('name'):
        _refuse('policy_self_verify', "the proposer cannot verify its own record - a second seat confirms",
                proposer=first.get('name'), verifier=verifier.get('name'))
    done = dict(pending, seats=list(pending.get('seats') or []) + [_seat(verifier)], verified=True)
    _append(team_paths, dict(done, supersedes=record_id, id=record_id))
    return done


def revoke(team_paths: Any, author: Dict[str, Any], record_id: str) -> Dict[str, Any]:
    record = next((r for r in reversed(_read(team_paths)) if r.get('id') == record_id and r.get('verified')
                   and not r.get('revoked')), None)
    if record is None:
        _refuse('policy_no_record', "no active authorization {}".format(record_id))
    doc = dict(record, revoked=True, revoked_by=author.get('name'),
               revoked_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
    _append(team_paths, doc)
    return doc


def active(team_paths: Any, action: str) -> Optional[Dict[str, Any]]:
    """The live authorization for ``action`` (the newest verified, not revoked), or None."""
    if is_safety_action(action):
        return None
    latest: Dict[str, Dict[str, Any]] = {}
    for record in _read(team_paths):
        rid = record.get('id')
        if rid and (rid not in latest or record.get('revoked') or record.get('verified')):
            latest[rid] = record
    live = [r for r in latest.values()
            if r.get('verified') and not r.get('revoked') and str(r.get('action')) == str(action)
            and len({(s.get('principal') or s.get('name')) for s in r.get('seats') or []}) >= 2]
    return live[-1] if live else None
