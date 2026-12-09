"""W-85: a row owned by the only manager must still have an agent verdict holder.

The defect
----------
``cmd_work._verdict_holder(doc, owner)``:

    for manager in _managers(doc):
        if manager != owner:
            return manager
    for member in agent_members(doc):
        if member.get("role") == "lead" and member.get("name") != owner:
            return str(member.get("name"))
    return None

The second loop keys on ``role == "lead"``. No team in this workspace has a
member with that role -- the roles in the live synapse roster are ``operator``,
``synapse-leader``, ``opencode``, ``superuser``, ``synapse-runner3``. The lead's
identity lives in the member name (``synapse-leader``) and in the ``manager``
flag, not in ``role``.

So when the owner IS the only manager, both loops come up empty and the function
returns ``None`` -- which the docstring calls out as the one outcome that cannot
complete: "None means this roster has no seat that can give it, and the request
stays with the operator rather than being sent nowhere."

Live consequence (W-74): owner and reviewer were both ``synapse-leader``, so
``work review`` returned ``work_self_review``, and ``work update --review-by`` is
operator-only, so the row could not be reviewed or closed by any agent. The
verdict went to the human, who is not in the team loop.

What this file asserts
----------------------
A team with ONE manager who owns the item, plus plain agent members and no
``role == "lead"`` member, must still resolve an agent verdict holder. Returning
``None`` routes the verdict to the operator and the row dies.
"""
from __future__ import annotations

import unittest

from herdr_team import cmd_work as C


def _member(name, role, *, manager=False, pane="w1F:pX"):
    return {
        "name": name,
        "role": role,
        "manager": manager,
        "pane_id": pane,
        "status": "active",
    }


#: The live synapse roster shape: the lead is a MANAGER by flag and by name, and
#: no member has role "lead".
ROSTER = {
    "members": [
        _member("human", "operator", pane=""),
        _member("synapse-leader", "synapse-leader", manager=True, pane="w1F:pJ"),
        _member("synapse-runner3", "synapse-runner3", pane="w1F:pK"),
        _member("synapse-runner2", "opencode", pane="w1F:pH"),
        _member("superuser", "superuser", pane="w1F:pF"),
    ]
}


class ManagerOwnedRowStillHasAVerdictHolderTests(unittest.TestCase):
    """The owner being the only manager must not route review to the operator."""

    def test_the_only_manager_owns_the_item_and_still_gets_an_agent_reviewer(self):
        """_verdict_holder(owner=<only manager>) must name an agent, not None.

        On the defect this returns None, because the manager loop skips the owner
        and the role=='lead' loop finds no member. None means "the request stays
        with the operator", and the operator is not in the team loop -- that is
        exactly how W-74 became unreviewable.

        ``allow_plain_member=True`` is the flag the owner-only case passes: it is
        the one caller whose item would otherwise have no agent reviewer at all.
        """
        holder = C._verdict_holder(ROSTER, "synapse-leader", allow_plain_member=True)
        self.assertIsNotNone(
            holder,
            "W-85: the only manager owns the item and _verdict_holder returned None, "
            "so the verdict falls to the operator (human-only) and the row can never "
            "be reviewed or closed by an agent. Roles in the roster: {!r}".format(
                [m.get("role") for m in ROSTER["members"]]
            ),
        )

    def test_the_holder_is_never_the_owner(self):
        """The fix must not 'solve' this by handing the row back to its owner."""
        holder = C._verdict_holder(ROSTER, "synapse-leader", allow_plain_member=True)
        self.assertNotEqual(
            holder, "synapse-leader",
            "the owner cannot review its own work; that is the invariant "
            "work_self_review defends and the fix must not break it",
        )

    def test_a_plain_member_holder_is_a_real_agent_seat(self):
        """Whoever is chosen must be an actual agent member of the team."""
        holder = C._verdict_holder(ROSTER, "synapse-leader", allow_plain_member=True)
        names = {m["name"] for m in ROSTER["members"] if m["name"] != "human"}
        self.assertIn(holder, names,
                      "the verdict holder must be a member seat, got {!r}".format(holder))

    def test_a_second_manager_is_still_preferred_over_a_plain_member(self):
        """Negative control: with two managers the other manager wins.

        Without this, a fix that always picks 'any agent' would pass the tests
        above while silently demoting real co-managers.
        """
        doc = {"members": ROSTER["members"] + [
            _member("synapse-runner4", "opencode", manager=True, pane="w1F:pM"),
        ]}
        holder = C._verdict_holder(doc, "synapse-leader")
        self.assertEqual(holder, "synapse-runner4",
                         "a designated co-manager must outrank a plain member")


if __name__ == "__main__":
    unittest.main()
