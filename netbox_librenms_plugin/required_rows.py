"""
The interface rows that the selected rows require, from the relationships that LibreNMS reports.

A LAG aggregate and its members require each other, a sub-interface requires its parent, and a bridge
member requires its bridge. A draft command of the Interfaces tab stores the required rows as *taken*
(``selection_draft.Entry``); the render and the submit read the stored rows and derive none.
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace

from netbox_librenms_plugin.selection_draft import NO_ENTRY, Intent
from netbox_librenms_plugin.utils import normalize_relationship_maps


@dataclass(frozen=True)
class RowRequirements:
    """The rows that each row requires, by row key, and the rows that no sync writes."""

    edges: Mapping
    # A rule or the owner refuses these rows, so the walk stops at them.
    blocked: frozenset = frozenset()

    def required_by(self, selected, *, declined=frozenset()):
        """
        Return the rows that the *selected* rows require, directly or through another required row.

        Args:
            selected (Collection[str]): The keys of the selected rows.
            declined (Collection[str]): Rows that take no other row. A selected row can still require them.

        """
        required, frontier = set(), set(selected)
        while frontier:
            frontier = {key for row in frontier for key in self.edges.get(row, ())}
            frontier -= required | self.blocked | set(selected)
            required |= frontier
            frontier -= set(declined)
        return required

    def blocked_by(self, selected, *, declined=frozenset()):
        """Return the blocked rows at which the walk of :meth:`required_by` stops."""
        walked = (set(selected) | self.required_by(selected, declined=declined)) - set(declined)
        return {key for row in walked for key in self.edges.get(row, ())} & self.blocked


def requirement_edges(relationships):
    """
    Return the rows that each row requires.

    Args:
        relationships (dict): The resolved relationships of an assessment.

    Returns:
        dict[str, tuple[str, ...]]: The required row keys, in order, by row key.

    """
    lag_members, sub_interfaces, bridge_members = normalize_relationship_maps(relationships)
    pairs = {
        *lag_members.items(),
        *((aggregate, member) for member, aggregate in lag_members.items()),
        *sub_interfaces.items(),
        *bridge_members.items(),
    }
    edges = {}
    for row, required in sorted(pairs):
        edges.setdefault(str(row), []).append(str(required))
    return {row: tuple(required) for row, required in edges.items()}


def normalized(entries, edges, *, auto_select):
    """
    Return the draft *entries* without the taken rows and the ``OFF`` marks that no selected row requires.

    Everything in a draft but the selected rows and the choices follows from the selected rows, approved or not. So
    this runs after every change of the draft, and no result depends on the commands between.

    Args:
        entries (Mapping[str, Entry]): Every row of the draft.
        edges (Mapping): The rows that each row requires, from :func:`requirement_edges`. A row that no sync writes
            now counts too, so a mark behind it stays.
        auto_select (bool): Whether a selected row takes the rows that it requires.

    Returns:
        dict[str, Entry]: The entries.

    """
    required = set()
    if auto_select:
        selected = {key for key, entry in entries.items() if entry.intent is Intent.ON}
        excluded = {key for key, entry in entries.items() if entry.intent is Intent.OFF}
        required = RowRequirements(edges).required_by(selected, declined=excluded)
    return {
        key: entry if entry.intent is Intent.ON or key in required else entry.with_intent(Intent.NONE)
        for key, entry in entries.items()
    }


def with_required_rows(entries, requirements, *, auto_select, live, evidence, picked=frozenset()):
    """
    Return the :func:`normalized` draft *entries*, with the rows that its live selected rows newly require as taken.

    A row that stays taken keeps its token, also a stale one until the user selects a row that requires it. A
    required row that offers no operation is not taken, but the walk goes on through it.

    Args:
        entries (Mapping[str, Entry]): Every row of the draft, with the change of the command.
        requirements (RowRequirements): What the rows require.
        auto_select (bool): Whether a selected row takes the rows that it requires.
        live (Collection[str]): The keys of the selected and the taken rows that a submit would write.
        evidence (Callable[[str], tuple | None]): Returns the token (or None) of a row to take, in a tuple,
            or None for a row that offers no operation.
        picked (Collection[str]): The keys of the rows that the command selects.

    Returns:
        dict[str, Entry]: The entries, each with its intent and its ``taken`` state.

    """
    entries = normalized(entries, requirements.edges, auto_select=auto_select)
    if not auto_select:
        return entries
    selected = {key for key, entry in entries.items() if entry.intent is Intent.ON and key in live}
    declined = {key for key, entry in entries.items() if entry.intent is not Intent.NONE} - selected
    renewed = requirements.required_by(selected & set(picked), declined=declined) - set(live)
    for key in requirements.required_by(selected, declined=declined):
        entry = entries.get(key, NO_ENTRY)
        if entry.intent is not Intent.NONE or (entry.taken and key not in renewed):
            continue
        if (token := evidence(key)) is not None:
            entries[key] = replace(entry, taken=True, evidence=token[0])
    return entries
