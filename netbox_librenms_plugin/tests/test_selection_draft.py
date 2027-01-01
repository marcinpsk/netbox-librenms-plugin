"""
The selection draft of a sync tab, against the real cache and the real advisory lock.

Each test opens drafts as a page request does and changes them as the draft commands will; nothing is mocked.
The draft keeps a row's confirmation-intent token as text; the IP tab tests cover how a token is made and checked.
"""

from functools import partial
from threading import Barrier
from types import MappingProxyType

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.db import connection

from netbox_librenms_plugin.required_rows import normalized, requirement_edges
from netbox_librenms_plugin.selection_draft import (
    DRAFT_TTL_SECONDS,
    Assignment,
    DraftConflict,
    Entry,
    Intent,
    SelectionDraft,
    draft_key,
)
from netbox_librenms_plugin.tests.conftest import (
    make_device,
    make_vm,
    run_in_threads,
    transactional_db_with_all_apps,
)

SCOPE = "interface_name_field=ifName&server_key=default"
EVIDENCE = "ip_address:token-of-the-row"


def _user(username):
    return get_user_model().objects.create_user(username=username, password="x")


def _arguments(generation, changes):
    return {
        "tab": "ipaddresses",
        "variant": "device",
        "server_key": "default",
        "scope": SCOPE,
        "generation": generation,
        **changes,
    }


def _open(user, subject, generation="g1", published=None, auto_select=False, **changes):
    """Open the draft as a presentation of *generation*, which is the published one unless *published* names another."""
    current = generation if published is None else published
    return SelectionDraft.open(
        user, subject, **_arguments(generation, changes), published=lambda: current, auto_select=auto_select
    )


def _find(user, subject, generation="g1", **changes):
    return SelectionDraft.find(user, subject, **_arguments(generation, changes))


def _intents(draft):
    return {row_key: entry.intent for row_key, entry in draft.entries().items()}


@pytest.mark.django_db
def test_a_new_draft_is_empty_and_every_open_returns_the_same_draft():
    user, device = _user("draft-open"), make_device("draft-open")

    draft = _open(user, device)

    assert (draft.revision, draft.entries(), draft.cleared) == (0, {}, False)
    again = _open(user, device)
    assert (again.draft_id, again.revision) == (draft.draft_id, 0)


@pytest.mark.django_db
def test_assignments_store_the_intent_and_the_approved_evidence_of_each_row():
    user, device = _user("draft-assign"), make_device("draft-assign")
    draft = _open(user, device)

    revision = draft.assign(
        draft.draft_id,
        0,
        {"ip-1": Assignment(Intent.ON, "ip_address:token-1"), "ip-2": Assignment(Intent.OFF)},
    )

    assert revision == 1
    stored = _open(user, device)
    assert stored.revision == 1
    assert _intents(stored) == {"ip-1": Intent.ON, "ip-2": Intent.OFF}
    assert stored.entries()["ip-1"].evidence == "ip_address:token-1"
    assert stored.entries()["ip-2"].evidence is None
    assert {entry.row_rev for entry in stored.entries().values()} == {1}

    # "none" removes the row; an assignment is absolute, so a repeated one changes nothing else.
    assert stored.assign(stored.draft_id, 1, {"ip-1": Assignment(Intent.NONE), "ip-2": Assignment(Intent.OFF)}) == 2
    assert _intents(_open(user, device)) == {"ip-2": Intent.OFF}


@pytest.mark.django_db
def test_only_a_selected_row_carries_evidence():
    with pytest.raises(ValueError):
        Assignment(Intent.OFF, EVIDENCE)


@pytest.mark.django_db
def test_a_mutation_of_another_revision_or_draft_conflicts_and_changes_nothing():
    user, device = _user("draft-conflict"), make_device("draft-conflict")
    window_a = _open(user, device)
    window_b = _open(user, device)
    window_b.assign(window_b.draft_id, 0, {"ip-1": Assignment(Intent.ON, EVIDENCE)})

    with pytest.raises(DraftConflict):
        window_a.assign(window_a.draft_id, 0, {"ip-2": Assignment(Intent.ON, EVIDENCE)})
    with pytest.raises(DraftConflict):
        window_a.choose("another-draft", 1, "ip-2", "vrf", "7")

    stored = _open(user, device)
    assert (stored.revision, _intents(stored)) == (1, {"ip-1": Intent.ON})


@pytest.mark.django_db
def test_a_choice_is_kept_without_an_intent_and_removing_the_last_choice_removes_the_row():
    user, device = _user("draft-choice"), make_device("draft-choice")
    draft = _open(user, device)

    draft.choose(draft.draft_id, 0, "ip-1", "vrf", "7")
    draft.assign(draft.draft_id, 1, {"ip-1": Assignment(Intent.ON, EVIDENCE)})
    draft.assign(draft.draft_id, 2, {"ip-1": Assignment(Intent.NONE)})

    entry = _open(user, device).entries()["ip-1"]
    assert (entry.intent, dict(entry.choices), entry.evidence, entry.row_rev) == (Intent.NONE, {"vrf": "7"}, None, 3)
    draft.choose(draft.draft_id, 3, "ip-1", "vrf", None)
    assert _open(user, device).entries() == {}


@pytest.mark.django_db
def test_another_generation_or_fingerprint_starts_an_empty_draft_and_reports_it():
    user, device = _user("draft-generation"), make_device("draft-generation")
    draft = _open(user, device, fingerprint="f1")
    draft.assign(draft.draft_id, 0, {"ip-1": Assignment(Intent.ON, EVIDENCE)})

    refreshed = _open(user, device, generation="g2", fingerprint="f1")

    assert refreshed.draft_id != draft.draft_id
    assert (refreshed.revision, refreshed.entries(), refreshed.cleared) == (0, {}, True)
    # The old draft id cannot change the new draft.
    with pytest.raises(DraftConflict):
        draft.assign(draft.draft_id, 1, {"ip-2": Assignment(Intent.ON, EVIDENCE)})

    refreshed.assign(refreshed.draft_id, 0, {"ip-3": Assignment(Intent.OFF)})
    replaced = _open(user, device, generation="g2", fingerprint="f2")
    assert (replaced.entries(), replaced.cleared) == ({}, True)


@pytest.mark.django_db
def test_the_notice_stays_until_the_first_command_of_the_user():
    user, device = _user("draft-cleared"), make_device("draft-cleared")
    draft = _open(user, device)
    draft.assign(draft.draft_id, 0, {"ip-1": Assignment(Intent.ON, EVIDENCE)})
    seeded = {"ip-9": Assignment(Intent.ON, EVIDENCE)}

    # No read, no refresh before a command and no seed of the page takes the notice.
    _open(user, device, generation="g2").seed(seeded)
    assert _open(user, device, generation="g2").cleared is True
    refreshed = _open(user, device, generation="g3")
    refreshed.seed(seeded)
    assert _open(user, device, generation="g3").cleared is True
    with pytest.raises(DraftConflict):
        refreshed.seed(seeded)

    refreshed.assign(refreshed.draft_id, 1, {"ip-2": Assignment(Intent.ON, EVIDENCE)})
    assert _open(user, device, generation="g3").cleared is False


@pytest.mark.django_db
@pytest.mark.parametrize("command", ["assign", "choose", "clear", "claim"])
def test_each_command_of_the_user_takes_the_notice_away(command):
    user, device = _user("draft-command"), make_device("draft-command")
    draft = _open(user, device)
    draft.assign(draft.draft_id, 0, {"ip-1": Assignment(Intent.ON, EVIDENCE)})
    draft = _open(user, device, generation="g2")
    assert draft.cleared is True
    arguments = {"assign": [{}], "choose": ["ip-1", "vrf", "7"], "clear": [set()], "claim": []}

    getattr(draft, command)(draft.draft_id, 0, *arguments[command])

    assert _open(user, device, generation="g2").cleared is False


@pytest.mark.django_db
def test_a_replaced_draft_without_rows_of_the_user_gives_no_notice():
    user, device = _user("draft-no-rows"), make_device("draft-no-rows")
    _open(user, device).seed({"ip-9": Assignment(Intent.ON, EVIDENCE)})
    emptied = _open(user, device, generation="g2")
    assert emptied.cleared is False
    emptied.assign(emptied.draft_id, 0, {"ip-1": Assignment(Intent.ON, EVIDENCE)})
    emptied.assign(emptied.draft_id, 1, {"ip-1": Assignment(Intent.NONE)})

    assert _open(user, device, generation="g3").cleared is False


@pytest.mark.django_db
def test_a_seeded_row_that_the_user_selects_again_is_a_row_of_the_user():
    user, device = _user("draft-seed-user"), make_device("draft-seed-user")
    seeded = {"ip-9": Assignment(Intent.ON, EVIDENCE)}
    draft = _open(user, device)
    draft.seed(seeded)
    draft.assign(draft.draft_id, 1, seeded)

    assert _open(user, device, generation="g2").cleared is True


@pytest.mark.django_db
def test_each_user_subject_tab_variant_and_server_has_its_own_draft():
    user, device = _user("draft-keys"), make_device("draft-keys")
    draft = _open(user, device)
    draft.assign(draft.draft_id, 0, {"ip-1": Assignment(Intent.ON, EVIDENCE)})

    others = [
        _open(_user("draft-keys-other"), device),
        _open(user, make_device("draft-keys-other")),
        _open(user, make_vm("draft-keys-vm")),
        _open(user, device, tab="interfaces"),
        _open(user, device, variant="virtual-chassis"),
        _open(user, device, server_key="secondary"),
    ]

    assert all(other.entries() == {} and other.draft_id != draft.draft_id for other in others)
    assert _intents(_open(user, device)) == {"ip-1": Intent.ON}


@pytest.mark.django_db
def test_another_scope_starts_a_new_draft_and_a_return_does_not_bring_back_the_old_one():
    user, device = _user("draft-scope"), make_device("draft-scope")
    other_scope = "interface_name_field=ifDescr&server_key=default"
    draft = _open(user, device)
    draft.assign(draft.draft_id, 0, {"ip-1": Assignment(Intent.ON, EVIDENCE), "ip-2": Assignment(Intent.ON, EVIDENCE)})
    claim = draft.claim(draft.draft_id, 1)

    rescoped = _open(user, device, scope=other_scope)
    back = _open(user, device)

    assert len({draft.draft_id, rescoped.draft_id, back.draft_id}) == 3
    assert (back.entries(), back.cleared) == ({}, False)
    assert _find(user, device, scope=other_scope) is None
    # The commands and the restore of the earlier draft change nothing.
    with pytest.raises(DraftConflict):
        draft.assign(draft.draft_id, 2, {"ip-3": Assignment(Intent.ON, EVIDENCE)})
    assert draft.restore(claim, ["ip-1"]) == frozenset()
    assert _open(user, device).entries() == {}


@pytest.mark.django_db
def test_a_draft_belongs_to_a_signed_in_user():
    with pytest.raises(ValueError):
        _open(AnonymousUser(), make_device("draft-anonymous"))


@pytest.mark.django_db
def test_each_open_starts_the_draft_lifetime_again():
    user, device = _user("draft-ttl"), make_device("draft-ttl")
    _open(user, device)
    key = draft_key(user, device, "ipaddresses", "device", "default")
    cache.touch(key, 60)

    _open(user, device)

    assert cache.ttl(key) > DRAFT_TTL_SECONDS - 60


@pytest.mark.django_db
def test_a_claim_takes_every_entry_once_and_fences_the_claimed_rows():
    user, device = _user("draft-claim"), make_device("draft-claim")
    draft = _open(user, device)
    draft.choose(draft.draft_id, 0, "ip-1", "vrf", "7")
    draft.assign(draft.draft_id, 1, {"ip-1": Assignment(Intent.ON, EVIDENCE), "ip-2": Assignment(Intent.OFF)})

    claim = draft.claim(draft.draft_id, 2)

    assert (claim.draft_id, claim.revision) == (draft.draft_id, 3)
    assert {row_key: entry.intent for row_key, entry in claim.entries.items()} == {
        "ip-1": Intent.ON,
        "ip-2": Intent.OFF,
    }
    assert (claim.entries["ip-1"].evidence, dict(claim.entries["ip-1"].choices)) == (EVIDENCE, {"vrf": "7"})
    assert dict(claim.fences) == {"ip-1": 3, "ip-2": 3}
    assert _open(user, device).entries() == {}
    # A second submit of the same revision claims nothing.
    with pytest.raises(DraftConflict):
        draft.claim(draft.draft_id, 2)


@pytest.mark.django_db
def test_restore_puts_back_only_refused_rows_that_nothing_changed_since_the_claim():
    user, device = _user("draft-restore"), make_device("draft-restore")
    draft = _open(user, device)
    rows = {f"ip-{index}": Assignment(Intent.ON, f"token-{index}") for index in range(1, 5)}
    draft.assign(draft.draft_id, 0, rows)
    claim = draft.claim(draft.draft_id, 1)
    # During the writes, another window selects ip-2 again and changes a choice of ip-3.
    window = _open(user, device)
    window.assign(window.draft_id, 2, {"ip-2": Assignment(Intent.ON, "token-new")})
    window.choose(window.draft_id, 3, "ip-3", "vrf", "9")

    restored = draft.restore(claim, ["ip-1", "ip-2", "ip-3"])

    assert restored == {"ip-1"}
    stored = _open(user, device)
    assert stored.revision == 5
    assert {row_key: entry.evidence for row_key, entry in stored.entries().items()} == {
        "ip-1": "token-1",
        "ip-2": "token-new",
        "ip-3": None,
    }
    assert stored.entries()["ip-1"].row_rev == 5
    # A restore moves the fence too, so the same claim cannot put a row back twice.
    assert draft.restore(claim, ["ip-1"]) == frozenset()
    with pytest.raises(KeyError):
        draft.restore(claim, ["ip-9"])


@pytest.mark.django_db
def test_a_later_claim_of_a_row_moves_its_fence_past_an_earlier_claim():
    user, device = _user("draft-two-claims"), make_device("draft-two-claims")
    draft = _open(user, device)
    draft.assign(draft.draft_id, 0, {"ip-1": Assignment(Intent.ON, "token-1")})
    first = draft.claim(draft.draft_id, 1)
    draft.restore(first, ["ip-1"])
    second = draft.claim(draft.draft_id, 3)

    assert draft.restore(first, ["ip-1"]) == frozenset()
    assert draft.restore(second, ["ip-1"]) == {"ip-1"}


@pytest.mark.django_db
def test_nothing_is_restored_into_a_draft_that_a_refresh_replaced():
    user, device = _user("draft-restore-reset"), make_device("draft-restore-reset")
    draft = _open(user, device)
    draft.assign(draft.draft_id, 0, {"ip-1": Assignment(Intent.ON, EVIDENCE)})
    claim = draft.claim(draft.draft_id, 1)
    refreshed = _open(user, device, generation="g2")

    assert draft.restore(claim, ["ip-1"]) == frozenset()
    assert _open(user, device, generation="g2").entries() == {}
    assert refreshed.revision == 0


@transactional_db_with_all_apps()
def test_concurrent_assignments_of_one_revision_apply_once():
    user, device = _user("draft-race"), make_device("draft-race")
    draft_id = _open(user, device).draft_id
    calls = 8
    barrier = Barrier(calls, timeout=10)

    def assign(index):
        try:
            draft = _open(user, device)
            barrier.wait()
            try:
                draft.assign(draft_id, 0, {f"ip-{index}": Assignment(Intent.OFF)})
            except DraftConflict:
                return False
            return True
        finally:
            connection.close()

    results = run_in_threads(*(partial(assign, index) for index in range(calls)), barriers=(barrier,), timeout=30)

    assert results.count(True) == 1
    stored = _open(user, device)
    assert stored.revision == 1
    assert len(stored.entries()) == 1


@pytest.mark.django_db
def test_a_presentation_of_an_older_generation_keeps_the_newer_draft():
    user, device = _user("draft-older-read"), make_device("draft-older-read")
    newer = _open(user, device, generation="g2")
    newer.assign(newer.draft_id, 0, {"ip-1": Assignment(Intent.ON, EVIDENCE)})

    older = _open(user, device, generation="g1", published="g2")

    assert older.entries() == {}
    assert older.draft_id != newer.draft_id
    with pytest.raises(DraftConflict):
        older.assign(older.draft_id, 0, {"ip-2": Assignment(Intent.ON, EVIDENCE)})
    kept = _open(user, device, generation="g2")
    assert (kept.draft_id, _intents(kept)) == (newer.draft_id, {"ip-1": Intent.ON})


@pytest.mark.django_db
def test_a_command_finds_only_the_draft_of_its_generation_and_never_starts_one():
    user, device = _user("draft-find"), make_device("draft-find")
    assert _find(user, device) is None
    assert cache.get(draft_key(user, device, "ipaddresses", "device", "default")) is None

    draft = _open(user, device, generation="g2")
    draft.assign(draft.draft_id, 0, {"ip-1": Assignment(Intent.ON, EVIDENCE)})

    assert _find(user, device, generation="g1") is None
    assert _find(user, device, generation="g2").draft_id == draft.draft_id
    assert _intents(_open(user, device, generation="g2")) == {"ip-1": Intent.ON}


@pytest.mark.django_db
def test_a_restore_tells_whether_another_mutation_came_after_the_claim():
    user, device = _user("draft-restore-interleaved"), make_device("draft-restore-interleaved")
    draft = _open(user, device)
    draft.assign(draft.draft_id, 0, {"ip-1": Assignment(Intent.ON, EVIDENCE)})
    claim = draft.claim(draft.draft_id, 1)
    draft.restore(claim, ["ip-1"])
    assert draft.changed_since_claim is False

    claim = draft.claim(draft.draft_id, draft.revision)
    window = _open(user, device)
    window.assign(window.draft_id, window.revision, {"ip-2": Assignment(Intent.ON, EVIDENCE)})
    draft.restore(claim, ["ip-1"])

    assert draft.changed_since_claim is True
    assert _intents(_open(user, device)) == {"ip-1": Intent.ON, "ip-2": Intent.ON}


@pytest.mark.django_db
def test_a_consumed_row_keeps_its_choices_unless_another_window_changed_it():
    user, device = _user("draft-consumed"), make_device("draft-consumed")
    draft = _open(user, device)
    for index in (1, 2):
        draft.choose(draft.draft_id, draft.revision, f"ip-{index}", "vrf", str(index))
    rows = {f"ip-{index}": Assignment(Intent.ON, EVIDENCE) for index in (1, 2, 3)}
    claim = draft.claim(draft.draft_id, draft.assign(draft.draft_id, draft.revision, rows))
    window = _open(user, device)
    window.choose(window.draft_id, window.revision, "ip-2", "vrf", "9")

    draft.restore(claim, [], consumed=["ip-1", "ip-2", "ip-3"])

    stored = _open(user, device).entries()
    assert {key: (entry.intent, entry.evidence, dict(entry.choices)) for key, entry in stored.items()} == {
        "ip-1": (Intent.NONE, None, {"vrf": "1"}),
        "ip-2": (Intent.NONE, None, {"vrf": "9"}),
    }


@pytest.mark.django_db
def test_a_release_takes_the_selection_of_a_written_row_and_keeps_its_choices():
    user, device = _user("draft-release"), make_device("draft-release")
    draft = _open(user, device)
    draft.choose(draft.draft_id, 0, "ip-1", "vrf", "7")
    rows = {f"ip-{index}": Assignment(Intent.ON, EVIDENCE) for index in (1, 2, 3)}
    revision = draft.assign(draft.draft_id, 1, rows)

    draft.release(revision, ["ip-1", "ip-2"])

    stored = _open(user, device)
    assert _intents(stored) == {"ip-1": Intent.NONE, "ip-3": Intent.ON}
    assert (stored.entries()["ip-1"].evidence, dict(stored.entries()["ip-1"].choices)) == (None, {"vrf": "7"})
    assert (stored.revision, draft.revision) == (revision + 1, revision + 1)


@pytest.mark.django_db
@pytest.mark.parametrize("by", ["release", "claim"])
@pytest.mark.parametrize(
    ("written", "auto_select", "left"),
    [
        # Row 11 stays selected and requires row 10. It requires row 12 only through row 10.
        ({"10"}, True, {"10": Intent.OFF, "11": Intent.ON}),
        ({"12"}, True, {"10": "taken", "11": Intent.ON, "12": Intent.OFF}),
        ({"11"}, True, {}),
        ({"10"}, False, {"11": Intent.ON}),
    ],
)
def test_a_written_row_stays_out_only_while_a_selected_row_requires_it(by, written, auto_select, left):
    user, device = _user("draft-written"), make_device("draft-written")
    draft = _open(user, device)
    taken = Entry(Intent.NONE, MappingProxyType({}), EVIDENCE, 0, taken=True)
    entries = {"11": Entry(Intent.ON, MappingProxyType({}), EVIDENCE, 0), "10": taken, "12": taken}
    revision = draft.write(draft.draft_id, 0, entries, auto_select=auto_select)
    normalize = partial(normalized, edges=requirement_edges({"lag_members": {11: 10, 12: 10}}))

    if by == "release":
        draft.release(revision, written, normalize=normalize)
    else:
        claim = draft.claim(draft.draft_id, revision)
        draft.restore(claim, claim.entries.keys() - written, consumed=written, normalize=normalize)

    stored = _open(user, device).entries()
    assert {key: "taken" if entry.taken else entry.intent for key, entry in stored.items()} == left


@pytest.mark.django_db
def test_clear_takes_the_selection_of_the_rows_that_are_not_shown():
    user, device = _user("draft-clear"), make_device("draft-clear")
    draft = _open(user, device)
    draft.choose(draft.draft_id, 0, "ip-1", "vrf", "7")
    rows = {f"ip-{index}": Assignment(Intent.ON, EVIDENCE) for index in (1, 2, 3)}
    revision = draft.assign(draft.draft_id, 1, rows)
    assert draft.hidden({"ip-3"}) == {"ip-1", "ip-2"}

    assert draft.clear(draft.draft_id, revision, {"ip-3"}) == revision + 1

    stored = _open(user, device)
    assert _intents(stored) == {"ip-1": Intent.NONE, "ip-3": Intent.ON}
    assert stored.entries()["ip-1"].evidence is None
    assert stored.hidden({"ip-3"}) == set()
    with pytest.raises(DraftConflict):
        draft.clear(draft.draft_id, revision, set())


@pytest.mark.django_db
def test_a_command_replaces_the_rows_and_moves_only_the_fences_of_the_changed_ones():
    user, device = _user("draft-write"), make_device("draft-write")
    draft = _open(user, device, auto_select=True)
    draft.assign(draft.draft_id, 0, {"1": Assignment(Intent.ON, EVIDENCE), "2": Assignment(Intent.ON, EVIDENCE)})
    entries = draft.entries()
    del entries["2"]
    entries["3"] = Entry(Intent.NONE, MappingProxyType({}), "minted", 0, taken=True)

    assert draft.write(draft.draft_id, 1, entries, auto_select=False) == 2

    stored = _find(user, device)
    assert stored.auto_select is False
    assert {key: (entry.is_selected, entry.taken, entry.row_rev) for key, entry in stored.entries().items()} == {
        "1": (True, False, 1),
        "3": (True, True, 2),
    }
    with pytest.raises(DraftConflict):
        draft.write(draft.draft_id, 1, entries)


@pytest.mark.django_db
def test_a_taken_row_counts_as_selected_until_it_is_written_or_cleared():
    user, device = _user("draft-taken"), make_device("draft-taken")
    draft = _open(user, device)
    taken = Entry(Intent.NONE, MappingProxyType({"member": "7"}), EVIDENCE, 0, taken=True)
    draft.write(draft.draft_id, 0, {"1": taken, "2": taken, "3": taken})
    assert draft.hidden({"1"}) == {"2", "3"}

    draft.release(1, ["1"])
    draft.clear(draft.draft_id, 2, {"2"})

    states = {key: (entry.taken, entry.evidence, dict(entry.choices)) for key, entry in draft.entries().items()}
    unselected = (False, None, {"member": "7"})
    assert states == {"1": unselected, "2": (True, EVIDENCE, {"member": "7"}), "3": unselected}


@pytest.mark.django_db
def test_a_claim_takes_a_taken_row_and_puts_it_back_as_it_was():
    user, device = _user("draft-taken-claim"), make_device("draft-taken-claim")
    draft = _open(user, device)
    taken = Entry(Intent.NONE, MappingProxyType({}), EVIDENCE, 0, taken=True)
    draft.write(draft.draft_id, 0, {"1": taken, "2": taken})

    claim = draft.claim(draft.draft_id, 1)
    draft.restore(claim, ["1"], consumed=["2"])

    assert {key: (entry.taken, entry.evidence) for key, entry in draft.entries().items()} == {"1": (True, EVIDENCE)}
