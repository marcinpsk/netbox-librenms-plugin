"""
The selection draft of one sync tab: the rows a user selected or excluded, and the choices set on rows.

The server keeps one draft in the Django cache for the user, the sync subject, the tab, the table variant
and the LibreNMS server. A draft is bound to the selection scope, the snapshot generation and an optional
fingerprint it was opened for: another scope or a data refresh starts an empty draft with a new id, so a
return to an earlier scope does not bring back its rows. Every
mutation is a compare-and-set on the draft id and its revision under one advisory lock: a stale writer
changes nothing and gets :class:`DraftConflict`.

Each row entry has a tri-state intent, its choices, and the evidence the user approved: the
confirmation-intent token of the row at the time of the user's check. A row can also be *taken*: the server
adds it because a selected row requires it. The draft only keeps the token; the tab decodes and compares
it, and the submit verifies it.
"""

import json
import secrets
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import partial
from hashlib import sha256
from types import MappingProxyType

from django.core.cache import cache

from netbox_librenms_plugin.sync_cache import SyncTab
from netbox_librenms_plugin.transactions import atomic_with_events
from netbox_librenms_plugin.utils import acquire_advisory_transaction_lock

# Each read and write of a draft starts this lifetime again.
DRAFT_TTL_SECONDS = 8 * 60 * 60
_KEY_PREFIX = "librenms_selection_draft"


class Intent(StrEnum):
    """
    Whether one row is selected, stays out, or neither.

    ``OFF`` keeps a row out that a selected row requires: the user cleared it, or a sync wrote it.
    """

    ON = "on"
    OFF = "off"
    NONE = "none"


class DraftConflict(Exception):
    """A mutation named another draft id or revision than the stored draft, so nothing changed."""


@dataclass(frozen=True)
class Assignment:
    """One row's new intent; a selection carries the confirmation-intent token that the user checked."""

    intent: Intent
    evidence: str | None = None

    def __post_init__(self):
        """Reject evidence on a row that is not selected: only a selection approves facts."""
        Intent(self.intent)
        if self.evidence is not None and self.intent != Intent.ON:
            raise ValueError("Only a selected row carries evidence.")


@dataclass(frozen=True)
class Entry:
    """One row of the draft. ``row_rev`` is the draft revision of the row's last change."""

    intent: Intent
    choices: MappingProxyType
    evidence: str | None
    row_rev: int
    # Whether a selected row requires this row, which the user did not select.
    taken: bool = False

    @property
    def is_selected(self):
        """Return whether a submit takes the row: the user selected it, or a selected row requires it."""
        return self.intent is Intent.ON or self.taken

    def with_intent(self, intent, evidence=None):
        """Return the entry with only its choices, *intent* and the *evidence* of a selection."""
        return replace(self, intent=intent, evidence=evidence, taken=False)


# A row that the draft does not hold.
NO_ENTRY = Entry(Intent.NONE, MappingProxyType({}), None, 0)


@dataclass(frozen=True)
class Claim:
    """The entries one submit took from the draft, with the fence that each claimed row got."""

    draft_id: str
    revision: int
    entries: MappingProxyType
    fences: MappingProxyType


def draft_key(user, subject, tab, variant, server_key):
    """
    Return the cache key of one user's draft for one table of a sync tab; the draft records its scope.

    Args:
        user (User): The signed-in user who owns the draft.
        subject (Device | VirtualMachine): The object of the sync page.
        tab (str): The sync tab, a :class:`SyncTab` value.
        variant (str): The table variant of the tab.
        server_key (str): The LibreNMS server of the tab.

    Returns:
        str: The key.

    Raises:
        ValueError: If the user is not signed in, or the tab is not a sync tab.

    """
    if user.pk is None:
        raise ValueError("A selection draft belongs to a signed-in user.")
    parts = [user.pk, subject._meta.label_lower, subject.pk, SyncTab(tab).value, variant, server_key]
    return f"{_KEY_PREFIX}:{sha256(json.dumps(parts).encode()).hexdigest()}"


@contextmanager
def _locked(key):
    """Hold the draft's advisory lock for one short transaction; the draft lives in the cache, so it queues no event."""
    with atomic_with_events():
        acquire_advisory_transaction_lock(key)
        yield


def _new_record(scope, generation, fingerprint, *, cleared, auto_select):
    return {
        "draft_id": secrets.token_hex(16),
        "scope": scope,
        "generation": generation,
        "fingerprint": fingerprint,
        # Whether it replaced rows of the user and no command of the user changed it since.
        "cleared": cleared,
        # Whether a selected row takes the rows that it requires.
        "auto_select": auto_select,
        # Whether a command of the user changed it.
        "touched": False,
        # The revision of seed(); a row that did not change since is not the user's.
        "seeded": 0,
        "revision": 0,
        "entries": {},
        "fences": {},
    }


def _is_bound(record, scope, generation, fingerprint):
    return record is not None and (record["scope"], record["generation"], record["fingerprint"]) == (
        scope,
        generation,
        fingerprint,
    )


def _has_user_selection(record):
    """Return whether the user selected or excluded a row, or changed a row that seed() selected."""
    return any(
        entry["intent"] != Intent.NONE and record["fences"][row_key] > record["seeded"]
        for row_key, entry in record["entries"].items()
    )


def _entry(record, row_key):
    stored = record["entries"][row_key]
    return Entry(
        intent=Intent(stored["intent"]),
        choices=MappingProxyType(dict(stored["choices"])),
        evidence=stored["evidence"],
        row_rev=record["fences"][row_key],
        taken=stored["taken"],
    )


def _stored(entry):
    return {
        "intent": entry.intent.value,
        "choices": dict(entry.choices),
        "evidence": entry.evidence,
        "taken": entry.taken,
    }


class SelectionDraft:
    """One user's draft for one table of a sync tab; open it with :meth:`open`."""

    def __init__(self, key, record):
        """Hold the draft read from the cache; use :meth:`open` instead."""
        self._key = key
        self._record = record
        # Set by restore() and release(): another mutation of the draft came after the page's revision.
        self.changed_since_claim = False

    @classmethod
    def open(
        cls,
        user,
        subject,
        tab,
        variant,
        server_key,
        scope,
        generation,
        fingerprint=None,
        *,
        published,
        auto_select=False,
    ):
        """
        Return the user's draft for the scope and the generation that a presentation shows.

        A stored draft of another scope or generation is replaced by an empty one only while *generation*
        is the published one. A presentation of an older generation gets a detached empty draft, which is
        never stored: every command on it conflicts, so it cannot replace the newer draft. A draft that replaces
        rows of the user in the same scope (a data refresh) is :attr:`cleared`; a scope change starts empty
        with no notice.

        Args:
            user (User): The signed-in user who owns the draft.
            subject (Device | VirtualMachine): The object of the sync page.
            tab (str): The sync tab, a :class:`SyncTab` value.
            variant (str): The table variant of the tab.
            server_key (str): The LibreNMS server of the tab.
            scope (str): The selection scope of the tab.
            generation (str): The snapshot generation that the rows come from.
            fingerprint (str | None): Other data the rows depend on; another value starts an empty draft too.
            published (Callable[[], str | None]): Returns the generation that is published now.
            auto_select (bool): The first value of :attr:`auto_select` of a new draft.

        Returns:
            SelectionDraft: The draft.

        """
        key = draft_key(user, subject, tab, variant, server_key)
        record = cache.get(key)
        if _is_bound(record, scope, generation, fingerprint):
            cache.touch(key, DRAFT_TTL_SECONDS)
            return cls(key, record)
        with _locked(key):
            # Another request can have replaced it while this one waited for the lock.
            record = cache.get(key)
            if _is_bound(record, scope, generation, fingerprint):
                cache.touch(key, DRAFT_TTL_SECONDS)
                return cls(key, record)
            if published() != generation:
                record = _new_record(scope, generation, fingerprint, cleared=False, auto_select=auto_select)
                return cls(key, record)
            cleared = bool(record and record["scope"] == scope) and (
                _has_user_selection(record) if record["touched"] else record["cleared"]
            )
            record = _new_record(scope, generation, fingerprint, cleared=cleared, auto_select=auto_select)
            cache.set(key, record, DRAFT_TTL_SECONDS)
        return cls(key, record)

    @classmethod
    def find(cls, user, subject, tab, variant, server_key, scope, generation, fingerprint=None):
        """
        Return the stored draft of the scope and generation that a command read, or None.

        A command never starts or replaces a draft.

        Takes the arguments of :meth:`open` up to ``fingerprint``.
        """
        key = draft_key(user, subject, tab, variant, server_key)
        record = cache.get(key)
        if not _is_bound(record, scope, generation, fingerprint):
            return None
        cache.touch(key, DRAFT_TTL_SECONDS)
        return cls(key, record)

    @property
    def cleared(self):
        """Return whether this draft replaced rows of the user, until the user's first command on it."""
        return self._record["cleared"]

    @property
    def auto_select(self):
        """Return whether a selected row takes the rows that it requires."""
        return self._record["auto_select"]

    @property
    def draft_id(self):
        """Return the random id of this draft; a replaced draft has a new one."""
        return self._record["draft_id"]

    @property
    def revision(self):
        """Return the number of mutations of this draft."""
        return self._record["revision"]

    def entries(self):
        """Return the rows of the draft by row key."""
        return {row_key: _entry(self._record, row_key) for row_key in self._record["entries"]}

    def hidden(self, shown):
        """Return the keys of the selected rows that are not in *shown*, whether a submit would take them or not."""
        return hidden_selection(self.entries(), shown)

    def assign(self, draft_id, expected_revision, assignments):
        """
        Set the intent of each row, and return the new revision.

        Args:
            draft_id (str): The draft id the client read.
            expected_revision (int): The revision the client read.
            assignments (dict[str, Assignment]): The new intent of each row key.

        Raises:
            DraftConflict: If the stored draft has another id or revision.

        """
        return self._mutate(draft_id, expected_revision, partial(_assign, assignments))

    def seed(self, assignments):
        """
        Set the first rows of a draft that nobody changed yet, for the page and not for the user.

        Raises:
            DraftConflict: If the stored draft is another one, or changed.

        """
        self._mutate(self.draft_id, 0, partial(_assign, assignments), by_user=False)

    def choose(self, draft_id, expected_revision, row_key, field, value):
        """
        Set one choice of a row, or remove it when *value* is None, and return the new revision.

        Raises:
            DraftConflict: If the stored draft has another id or revision.

        """

        def change(entries):
            entry = entries.get(row_key) or _empty()
            if value is None:
                entry["choices"].pop(field, None)
            else:
                entry["choices"][field] = value
            _put(entries, row_key, entry)
            return [row_key]

        return self._mutate(draft_id, expected_revision, change)

    def write(self, draft_id, expected_revision, entries, *, auto_select=None):
        """
        Replace the rows of the draft by *entries*, which a command computed from this revision; return the new one.

        Args:
            draft_id (str): The draft id the client read.
            expected_revision (int): The revision the client read, which *entries* come from.
            entries (Mapping[str, Entry]): Every row of the draft after the command.
            auto_select (bool | None): The new value of :attr:`auto_select`, or None to keep it.

        Raises:
            DraftConflict: If the stored draft has another id or revision.

        """

        def change(stored):
            before = dict(stored)
            stored.clear()
            for row_key, entry in entries.items():
                _put(stored, row_key, _stored(entry))
            return [key for key in before.keys() | stored.keys() if before.get(key) != stored.get(key)]

        return self._mutate(draft_id, expected_revision, change, auto_select=auto_select)

    def clear(self, draft_id, expected_revision, shown):
        """
        Take the intent and the evidence of every row whose key is not in *shown*, and return the new revision.

        The rows keep their choices.

        Raises:
            DraftConflict: If the stored draft has another id or revision.

        """

        def change(entries):
            cleared = [key for key, entry in entries.items() if key not in shown and _has_state(entry)]
            for row_key in cleared:
                _put(entries, row_key, _unselected(entries[row_key]))
            return cleared

        return self._mutate(draft_id, expected_revision, change)

    def claim(self, draft_id, expected_revision):
        """
        Take every entry out of the draft for one submit, and move the fence of each claimed row.

        Raises:
            DraftConflict: If the stored draft has another id or revision, also for a second claim of a revision.

        """
        claimed = {}

        def change(entries):
            claimed.update(entries)
            entries.clear()
            return claimed.keys()

        revision = self._mutate(draft_id, expected_revision, change)
        record = {"entries": claimed, "fences": dict.fromkeys(claimed, revision)}
        return Claim(
            draft_id=draft_id,
            revision=revision,
            entries=MappingProxyType({row_key: _entry(record, row_key) for row_key in claimed}),
            fences=MappingProxyType(record["fences"]),
        )

    def restore(self, claim, row_keys, consumed=(), withdrawn=(), normalize=None):
        """
        Put back the claimed rows of *row_keys* that nothing changed since the claim, and return them.

        A row of *consumed* (a written row) goes back without its selection, see :func:`_consume`. A row of *withdrawn*
        goes back with its choices only: a selected row that requires it can take it again.
        A row is put back only into the same draft, and only while its fence is still the claim's: another
        change, claim or restore of the row moved it. Nothing is put back into a replaced draft.
        ``changed_since_claim`` tells whether another mutation came between the claim and this restore:
        then the revision after the restore holds a change that the submitting page did not see.

        Args:
            claim (Claim): The claim that took the rows.
            row_keys (Iterable[str]): Rows of the claim that were not written.
            consumed (Iterable[str]): Rows of the claim that were written.
            withdrawn (Collection[str]): Rows of the claim that offer no operation now.
            normalize (Callable | None): See :func:`_consume`.

        Returns:
            frozenset[str]: The rows put back.

        Raises:
            KeyError: If a row key is not in the claim.

        """
        consumed = set(consumed)
        row_keys = [*row_keys, *consumed, *withdrawn]
        if unknown := set(row_keys) - claim.fences.keys():
            raise KeyError(f"The claim has no rows {sorted(unknown)}.")
        with _locked(self._key):
            record = cache.get(self._key)
            if record is None or record["draft_id"] != claim.draft_id:
                self.changed_since_claim = True
                return frozenset()
            self.changed_since_claim = record["revision"] != claim.revision
            restored = [row_key for row_key in row_keys if record["fences"].get(row_key) == claim.fences[row_key]]
            if not restored:
                return frozenset()
            revision = record["revision"] + 1
            for row_key in restored:
                entry = claim.entries[row_key]
                if row_key in withdrawn:
                    entry = entry.with_intent(Intent.NONE)
                _put(record["entries"], row_key, _stored(entry))
            changed = _consume(record, consumed.intersection(restored), normalize)
            record["fences"].update(dict.fromkeys({*restored, *changed}, revision))
            record["revision"] = revision
            cache.set(self._key, record, DRAFT_TTL_SECONDS)
        self._record = record
        return frozenset(restored)

    def release(self, expected_revision, row_keys, normalize=None):
        """
        Take the selection of the rows that a write outside a claim consumed: a row action or a confirmation.

        The write made every approval of these rows stale, so it goes at any revision of the draft. The rows
        keep their choices.
        ``changed_since_claim`` tells whether the draft was at another revision than *expected_revision*: then
        the new revision holds a change that the submitting page did not see.

        Args:
            expected_revision (int | None): The revision that the submitting page read, or None when it named none.
            row_keys (Iterable[str]): The rows that were written.
            normalize (Callable | None): See :func:`_consume`.

        """
        with _locked(self._key):
            record = cache.get(self._key)
            if record is None or record["draft_id"] != self.draft_id:
                self.changed_since_claim = True
                return
            self.changed_since_claim = record["revision"] != expected_revision
            changed = _consume(record, row_keys, normalize)
            if changed:
                record["revision"] += 1
                record["fences"].update(dict.fromkeys(changed, record["revision"]))
                cache.set(self._key, record, DRAFT_TTL_SECONDS)
        self._record = record

    def _mutate(self, draft_id, expected_revision, change, *, by_user=True, auto_select=None):
        """Apply *change* to the stored entries when the draft is still the client's; it returns the changed keys."""
        with _locked(self._key):
            record = cache.get(self._key)
            if record is None or record["draft_id"] != draft_id or record["revision"] != expected_revision:
                raise DraftConflict(f"The draft is not {draft_id} at revision {expected_revision}.")
            revision = record["revision"] + 1
            for row_key in list(change(record["entries"])):
                record["fences"][row_key] = revision
            record["revision"] = revision
            if auto_select is not None:
                record["auto_select"] = auto_select
            if by_user:
                record.update(touched=True, cleared=False)
            else:
                record["seeded"] = revision
            cache.set(self._key, record, DRAFT_TTL_SECONDS)
        self._record = record
        return revision


def _assign(assignments, entries):
    """Set the intent of each row in the stored *entries*, and return the row keys."""
    for row_key, assignment in assignments.items():
        intent = {"intent": Intent(assignment.intent).value, "evidence": assignment.evidence}
        _put(entries, row_key, _unselected(entries.get(row_key) or _empty()) | intent)
    return assignments.keys()


def hidden_selection(entries, shown):
    """Return the keys of the selected rows of *entries* that are not in *shown*."""
    return {row_key for row_key, entry in entries.items() if entry.is_selected and row_key not in shown}


def _empty():
    """Return the stored entry of a row without an intent or a choice."""
    return {"intent": Intent.NONE.value, "choices": {}, "evidence": None, "taken": False}


def _has_state(entry):
    """Return whether the stored *entry* holds more than choices."""
    return entry["intent"] != Intent.NONE or entry["taken"]


def _unselected(entry):
    """Return the stored *entry* with its choices only."""
    return _empty() | {"choices": entry["choices"]}


def _consume(record, row_keys, normalize):
    """
    Take the selection of the written rows *row_keys*, and return the keys of the changed rows.

    Without *normalize* a written row keeps only its choices. A tab whose selected rows take other rows gives
    ``normalize(entries, auto_select=...)`` (``required_rows.normalized``): a written row gets the ``OFF`` mark, so no
    row that stays selected takes it again, and *normalize* takes the marks and the taken rows that nothing requires.
    """
    before = {row_key: _entry(record, row_key) for row_key in record["entries"]}
    mark = Intent.OFF if normalize else Intent.NONE
    after = before | {row_key: before.get(row_key, NO_ENTRY).with_intent(mark) for row_key in row_keys}
    if normalize:
        after = normalize(after, auto_select=record["auto_select"])
    changed = {row_key: entry for row_key, entry in after.items() if entry != before.get(row_key, NO_ENTRY)}
    for row_key, entry in changed.items():
        _put(record["entries"], row_key, _stored(entry))
    return changed.keys()


def _put(entries, row_key, entry):
    """Store a row's entry, or drop it when it is empty."""
    if not _has_state(entry) and not entry["choices"]:
        entries.pop(row_key, None)
    else:
        entries[row_key] = entry
