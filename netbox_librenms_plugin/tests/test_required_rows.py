"""The rows that a selection takes along: the one rule that a draft command of the Interfaces tab applies."""

from types import MappingProxyType

import pytest

from netbox_librenms_plugin.required_rows import RowRequirements, normalized, requirement_edges, with_required_rows
from netbox_librenms_plugin.selection_draft import Entry, Intent

# Members 11 and 12 of the LAG 10; the sub-interface 21 of 20; the bridged port 20 of the bridge 30.
EDGES = requirement_edges(
    {"lag_members": {11: 10, 12: 10}, "sub_interfaces": {21: 20}, "bridge_members": {20: 30}},
)


def _entry(intent=Intent.NONE, evidence=None, *, taken=False, choices=()):
    return Entry(intent, MappingProxyType(dict(choices)), evidence, 0, taken)


def _states(entries, *, blocked=(), auto_select=True, unavailable=(), live=None, picked=()):
    result = with_required_rows(
        entries,
        RowRequirements(EDGES, frozenset(blocked)),
        auto_select=auto_select,
        live={key for key, entry in entries.items() if entry.evidence is not None} if live is None else live,
        evidence=lambda key: None if key in unavailable else (f"token-{key}",),
        picked=picked,
    )
    return {
        key: ("taken" if entry.taken else entry.intent.value, entry.evidence)
        for key, entry in result.items()
        if entry.taken or entry.intent is not Intent.NONE
    }


def test_the_edges_name_both_ends_of_a_lag_and_only_the_upper_end_of_the_other_links():
    assert EDGES == {"10": ("11", "12"), "11": ("10",), "12": ("10",), "20": ("30",), "21": ("20",)}


@pytest.mark.parametrize(
    ("selected", "taken"),
    [("11", {"10", "12"}), ("10", {"11", "12"}), ("21", {"20", "30"}), ("20", {"30"}), ("30", set())],
)
def test_a_selected_row_takes_every_row_that_it_requires(selected, taken):
    states = _states({selected: _entry(Intent.ON, "shown")})

    assert states == {selected: ("on", "shown"), **{key: ("taken", f"token-{key}") for key in taken}}


def test_a_row_that_stays_taken_keeps_its_token():
    states = _states({"21": _entry(Intent.ON, "a"), "20": _entry(evidence="approved", taken=True)})

    assert states["20"] == ("taken", "approved")


def test_a_stale_token_of_a_taken_row_is_renewed_only_when_the_user_selects_a_row_that_requires_it():
    entries = {
        "11": _entry(Intent.ON, "a"),
        "20": _entry(Intent.ON, "b"),
        "10": _entry(evidence="stale", taken=True),
        "12": _entry(evidence="approved", taken=True),
    }
    live = {"11", "12", "20"}

    assert _states(entries, live=live, picked={"20"})["10"] == ("taken", "stale")
    renewed = _states(entries, live=live, picked={"11"})
    assert (renewed["10"], renewed["12"]) == (("taken", "token-10"), ("taken", "approved"))
    # Row 10 is selected without an approval, so row 11 takes nothing through it.
    entries |= {"10": _entry(Intent.ON), "12": _entry(evidence="stale", taken=True)}
    assert _states(entries, live={"11"}, picked={"11"})["12"] == ("taken", "stale")


def test_a_taken_row_that_nothing_requires_is_released_with_its_choices():
    result = with_required_rows(
        {"20": _entry(evidence="approved", taken=True, choices={"member": "7"})},
        RowRequirements(EDGES),
        auto_select=True,
        live={"20"},
        evidence=lambda key: (key,),
    )

    assert result == {"20": _entry(choices={"member": "7"})}


def test_the_walk_stops_at_an_excluded_and_at_a_blocked_row():
    assert _states({"21": _entry(Intent.ON, "a"), "20": _entry(Intent.OFF)}) == {"21": ("on", "a"), "20": ("off", None)}
    assert _states({"21": _entry(Intent.ON, "a")}, blocked={"20"}) == {"21": ("on", "a")}


@pytest.mark.parametrize("blocked", [(), ("20",)], ids=["", "behind a row that no sync writes now"])
def test_a_row_stays_out_while_a_selected_row_requires_it_approved_or_not(blocked):
    excluded = {"30": _entry(Intent.OFF, choices={"member": "7"})}

    assert _states(excluded | {"21": _entry(Intent.ON)}, blocked=blocked) == {"21": ("on", None), "30": ("off", None)}
    # Row 20 is out too, so row 21 does not require row 30 through it.
    assert _states(excluded | {"21": _entry(Intent.ON), "20": _entry(Intent.OFF)}) == {
        "21": ("on", None),
        "20": ("off", None),
    }
    assert normalized(excluded, EDGES, auto_select=True) == {"30": _entry(choices={"member": "7"})}


def test_a_taken_row_stays_with_its_token_while_the_row_that_requires_it_has_no_approval():
    entries = {"21": _entry(Intent.ON), "20": _entry(evidence="approved", taken=True)}

    assert _states(entries) == {"21": ("on", None), "20": ("taken", "approved")}


def test_a_selected_row_that_a_submit_would_refuse_takes_no_row():
    assert _states({"21": _entry(Intent.ON)}) == {"21": ("on", None)}
    # A live row requires it, but only taken rows and live selected rows take more rows.
    assert _states({"21": _entry(Intent.ON, "a"), "20": _entry(Intent.ON)}) == {"21": ("on", "a"), "20": ("on", None)}


def test_the_walk_goes_through_a_row_that_offers_no_operation_and_does_not_take_it():
    assert _states({"21": _entry(Intent.ON, "a")}, unavailable={"20"}) == {
        "21": ("on", "a"),
        "30": ("taken", "token-30"),
    }


def test_no_row_is_taken_or_out_while_the_option_is_off():
    entries = {"21": _entry(Intent.ON, "a"), "20": _entry(evidence="b", taken=True), "30": _entry(Intent.OFF)}

    assert _states(entries, auto_select=False) == {"21": ("on", "a")}


def test_the_blocked_rows_that_a_selection_requires_are_named():
    requirements = RowRequirements(EDGES, frozenset({"30"}))

    assert requirements.blocked_by({"21"}) == {"30"}
    assert requirements.blocked_by({"21"}, declined={"20"}) == set()
