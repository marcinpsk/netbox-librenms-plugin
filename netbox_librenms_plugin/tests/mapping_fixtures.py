"""
Test fixture helpers for the stored object server mapping.

Tests seed and inspect the stored mapping only through these helpers. This is the one test module
that reaches the private storage adapter of ``server_mappings``.
"""

import copy
import json
from contextlib import contextmanager
from dataclasses import replace

from netbox_librenms_plugin.identity_rule import (
    Kind,
    RowFacts,
    Signal,
    Slots,
    Transfer,
    check_row,
    host_verdict,
    oob_verdict,
    slots_of,
)
from netbox_librenms_plugin.librenms_ids import coerce_librenms_id
from netbox_librenms_plugin.server_mappings import (
    MIGRATED_TO_FIELD,
    PREFERRED_SERVER_FIELD,
    ChangeOutcome,
    ContainerStatus,
    IdentitySpace,
    MappingRole,
    PreferenceStatus,
    assign_own,
    assign_port,
    attach_oob,
    convert_legacy,
    link_import,
    mark_migrated,
    merge_geometry,
    merge_links,
    promote_to_host,
    read_mapping,
    release_server,
    set_preference,
)

# The reviewed test seam to the raw storage adapter.
# nosemgrep: no-stored-mapping-access-private  # noqa: ERA001
from netbox_librenms_plugin.server_mappings import (
    _MAPPING_KEY,
    _STORAGE_FIELD,
    _STORAGE_FIELDS,
    _put_on,
    _put_stored_value,
    _space_of,
    _stored_value,
)

_SEEDABLE_OUTCOMES = frozenset({ChangeOutcome.APPLIED, ChangeOutcome.UNCHANGED})


def _save(obj, fields):
    if obj.pk is None:
        obj.save()
    else:
        obj.save(update_fields=[*sorted(fields), "last_updated"])


def _seed(obj, change):
    if change.outcome not in _SEEDABLE_OUTCOMES:
        raise ValueError(f"The builder skipped the seed: {change.outcome}.")
    _put_on(obj, change)


def apply_mapping_change(obj, change):
    """Put a built mapping change on *obj*, with no claim, no owner check and no save; return *obj*."""
    _put_on(obj, change)
    return obj


# A documentation address that no fixture gives to a Device.
_SEED_ADDRESS = "2001:db8:ffff:ffff::1"


def _verdict(decide, obj, server, identity, **kwargs):
    device_id = coerce_librenms_id(identity)
    if device_id is None:
        return None
    facts = RowFacts.from_row({"device_id": device_id, "ip": _SEED_ADDRESS})
    return decide(obj, server, facts, signal=Signal.NEW, **kwargs)


def own_id_verdict(obj, server, identity, **kwargs):
    """Return the real verdict of a row that shows no controller, or None for an invalid *identity*."""
    return _verdict(host_verdict, obj, server, identity, **kwargs)


def oob_id_verdict(obj, server, identity, **kwargs):
    """Return the real verdict of the OOB role for a row at a free address, or None for an invalid *identity*."""
    return _verdict(oob_verdict, obj, server, identity, **kwargs)


def checked_host(obj, server="default", device_id=9_000_001):
    """Return the checked LibreNMS row *device_id* of *obj* that shows no controller, for a writer that needs one."""
    row = {"device_id": device_id, "ip": _SEED_ADDRESS}
    slots = slots_of(read_mapping(obj), server)
    return check_row(obj, server, row, signal=Signal.NEW, kind=Kind.IMPORT, expected_slots=slots)


def own_id_change(obj, server, identity):
    """Build the change of :func:`assign_own` with :func:`own_id_verdict`."""
    return assign_own(obj, server, identity, verdict=own_id_verdict(obj, server, identity))


def import_change(obj, server, identity, **kwargs):
    """Build the change of :func:`link_import` with :func:`own_id_verdict`."""
    return link_import(obj, server, identity, verdict=own_id_verdict(obj, server, identity), **kwargs)


def oob_change(obj, server, identity, *, oob_type):
    """Build the change of :func:`attach_oob` with :func:`oob_id_verdict`."""
    return attach_oob(obj, server, identity, oob_type=oob_type, verdict=oob_id_verdict(obj, server, identity))


def legacy_change(obj, server):
    """Build the change of :func:`convert_legacy` with :func:`own_id_verdict`."""
    legacy_id = read_mapping(obj).legacy.readable_id
    return convert_legacy(obj, server, verdict=own_id_verdict(obj, server, legacy_id))


def promote_change(obj, server, new_host, *, expected_host, oob_type):
    """Build the change of :func:`promote_to_host` with the verdicts of both IDs."""
    after = Slots(host=coerce_librenms_id(new_host), oob=coerce_librenms_id(expected_host))
    verdicts = [
        own_id_verdict(obj, server, new_host, slots_after=after),
        oob_id_verdict(obj, server, expected_host, slots_after=after),
    ]
    return promote_to_host(obj, server, new_host, expected_host=expected_host, oob_type=oob_type, verdicts=verdicts)


def merge_verdicts(winner, donor, server):
    """Return the real verdict of each ID that the merge of *donor* into *winner* moves."""
    geometry = merge_geometry(winner, donor, server)
    after = Slots(host=geometry.host_after, oob=geometry.oob_after)
    return [
        (own_id_verdict if move.to_role is MappingRole.OWN else oob_id_verdict)(
            winner,
            server,
            move.device_id,
            slots_after=after,
            transfer=Transfer(type(donor), donor.pk, move.device_id, move.from_role),
        )
        for move in geometry.moves
    ]


def merge_change(winner, donor, server, **kwargs):
    """Build the change of :func:`merge_links` with :func:`merge_verdicts`."""
    return merge_links(winner, donor, server, verdicts=merge_verdicts(winner, donor, server), **kwargs)


def accepted(verdict):
    """Return *verdict* without its reasons, to seed a state that the identity rule refuses, for example a split chassis."""
    return verdict and replace(verdict, reasons=frozenset())


def _seed_own_id(obj, server, identity):
    return assign_own(obj, server, identity, verdict=accepted(own_id_verdict(obj, server, identity)))


def _seed_oob(obj, server, identity, oob_type):
    verdict = accepted(oob_id_verdict(obj, server, identity))
    return attach_oob(obj, server, identity, oob_type=oob_type, verdict=verdict)


def _store_port_oob(obj, server, identity, oob_type):
    """Store an OOB link beside the port binding of *obj*, as a hand edit does: no builder writes one on a port."""
    stored = copy.deepcopy(_stored_value(obj)) or {}
    entry = stored.get(server)
    entry = entry if isinstance(entry, dict) else {} if entry is None else {"id": entry}
    stored[server] = {**entry, "oob": {"id": identity, "type": oob_type}}
    _put_stored_value(obj, stored)


def seed_mapping(
    obj, server="default", *, own=None, oob=None, oob_type="oob", migrated_to=None, preferred=False, save=True
):
    """
    Seed the mapping of *obj* on *server* through the real builders; return *obj*.

    *own* is the own LibreNMS ID, *oob* the OOB controller ID with *oob_type*, *migrated_to* the winner
    pk of a migration marker that replaces the links on *server*, and *preferred* stores *server* as the
    preferred server. The other servers of *obj* stay. A builder that skips the write fails the setup.
    With *save*, save *obj*.
    """
    if own is None and oob is None and migrated_to is None and not preferred:
        raise ValueError("seed_mapping() needs own, oob, migrated_to or preferred.")
    if migrated_to is not None and (own is not None or oob is not None):
        raise ValueError("A migration marker replaces the own and OOB IDs on its server.")
    is_port = _space_of(type(obj)) is IdentitySpace.PORT
    if own is not None:
        assign = assign_port if is_port else _seed_own_id
        _seed(obj, assign(obj, server, own))
    if oob is not None and is_port:
        _store_port_oob(obj, server, oob, oob_type)
    elif oob is not None:
        _seed(obj, _seed_oob(obj, server, oob, oob_type))
    if migrated_to is not None:
        _seed(obj, mark_migrated(obj, migrated_to, server))
    if preferred:
        # A preference with no server mapping is a state of its own.
        if _stored_value(obj) is None:
            _put_stored_value(obj, {})
        _seed(obj, set_preference(obj, server))
    if save:
        # An unchanged build writes no field, but the object can hold an unsaved seed.
        _save(obj, _STORAGE_FIELDS)
    return obj


def unmapped_only_constraint():
    """Return an object permission constraint that admits only objects without a stored mapping, as an operator can write one."""
    return [{f"{_STORAGE_FIELD}__{_MAPPING_KEY}__isnull": True}, {f"{_STORAGE_FIELD}__{_MAPPING_KEY}": None}]


def mapped_on_server_constraint(server):
    """Return an object permission constraint that admits only objects with an entry on *server*, as an operator can write one."""
    return {f"{_STORAGE_FIELD}__{_MAPPING_KEY}__{server}__isnull": False}


def seed_legacy(obj, legacy_id, *, save=True):
    """Seed the bare legacy value *legacy_id* on *obj*, which resolves on every server; return *obj*."""
    fields = _put_stored_value(obj, legacy_id)
    if read_mapping(obj).container is not ContainerStatus.LEGACY:
        raise AssertionError("The legacy seed must read as a legacy mapping.")
    if save:
        _save(obj, fields)
    return obj


def seed_malformed_preference(obj, *, save=True):
    """Seed a stored preference that names no server, as a hand edit does; the server mappings stay. Return *obj*."""
    stored = copy.deepcopy(_stored_value(obj))
    stored = {} if stored is None else stored
    if not isinstance(stored, dict):
        raise ValueError(f"Cannot store a preference on a {read_mapping(obj).container} mapping.")
    stored[PREFERRED_SERVER_FIELD] = 123
    fields = _put_stored_value(obj, stored)
    if save:
        _save(obj, fields)
    return obj


def seed_malformed_entry(obj, server, entry, *, save=True):
    """Seed the hand-edited *entry* on *server*, which no builder writes; the other servers stay. Return *obj*."""
    stored = copy.deepcopy(_stored_value(obj))
    stored = {} if stored is None else stored
    if not isinstance(stored, dict):
        raise ValueError(f"Cannot store an entry on a {read_mapping(obj).container} mapping.")
    stored[server] = copy.deepcopy(entry)
    fields = _put_stored_value(obj, stored)
    if save:
        _save(obj, fields)
    return obj


def seed_unmapped(obj, server="default", *, save=True):
    """Remove the mapping of *obj* on *server* and any preference through the real builder; return *obj*."""
    _seed(obj, release_server(obj, server, clear_preference=True))
    if save:
        _save(obj, _STORAGE_FIELDS)
    return obj


def seed_quarantined(obj, *, value="not-a-mapping", save=True):
    """
    Seed the mapping *value* on *obj* that no reader can use, as a hand-edited or corrupt value; return *obj*.

    Every path that refuses an invalid mapping refuses it. With *save*, save *obj*.
    """
    fields = _put_stored_value(obj, value)
    if read_mapping(obj).container is not ContainerStatus.INVALID:
        raise AssertionError("The quarantine seed must read as an invalid mapping.")
    if save:
        _save(obj, fields)
    return obj


def seed_mapping_row(obj, source, *, connection=None):
    """
    Write the mapping of *source* to the database row of *obj* only, as a concurrent writer does.

    *source* is an unsaved object of the same model, seeded with ``seed_mapping(..., save=False)``;
    a bare one writes no mapping. *obj* keeps the mapping that it loaded. The write sends no signal
    and records no change. The other custom fields of the row stay. With *connection*, a second
    database connection, the write runs in its open transaction and the caller commits or holds
    it. Returns *obj*.
    """
    if type(source) is not type(obj) or source.pk is not None:
        raise ValueError("The source of a row write is an unsaved object of the same model.")
    if connection is None:
        return seed_stored_mapping_row(obj, _stored_value(source))
    table = obj._meta.db_table
    with connection.cursor() as cursor:
        cursor.execute(
            f'UPDATE "{table}" SET "{_STORAGE_FIELD}" = '
            f"""jsonb_set(COALESCE("{_STORAGE_FIELD}", '{{}}'::jsonb), %s::text[], %s::jsonb) WHERE id = %s""",
            [[_MAPPING_KEY], json.dumps(_stored_value(source)), obj.pk],
        )
        if cursor.rowcount != 1:
            raise ValueError(f"{type(obj).__name__} {obj.pk} is not visible to the connection.")
    return obj


@contextmanager
def mapping_in_memory(obj, server="default", **seed):
    """Seed the mapping of *obj* with ``seed_mapping(**seed)`` and no save for the block, then put the old one back."""
    previous = _stored_value(obj)
    seed_mapping(obj, server, save=False, **seed)
    try:
        yield obj
    finally:
        _put_stored_value(obj, previous)


def seed_stored_mapping(obj, value, *, save=False):
    """
    Store a copy of the raw mapping *value* on *obj*, only for a legacy runtime or a storage shape test.

    ``test_mapping_fixture_scope.py`` pins the raw uses that each file may keep. With *save*, save
    *obj*. Returns *obj*.
    """
    fields = _put_stored_value(obj, value)
    if save:
        _save(obj, fields)
    return obj


def migration_marker(winner, server):
    """Return the marker that a merge into *winner* on *server* writes to its donor."""
    return {"device_id": winner.pk, "server_key": server, "at": "2026-01-01T00:00:00Z"}


def retire_into(donor, winner, server, **entry):
    """Save *donor* as the donor of an earlier merge into *winner* on *server*, beside *entry*; return *donor*."""
    marked = {MIGRATED_TO_FIELD: migration_marker(winner, server), **entry}
    return seed_stored_mapping(donor, {server: marked}, save=True)


def seed_stored_mapping_row(obj, value):
    """
    Write the raw mapping *value* to the database row of *obj* only, as a concurrent writer does.

    Only for a legacy runtime or a storage shape test; else use :func:`seed_mapping_row`. *obj* keeps the value that it loaded. The write sends no signal and records no change. The other
    custom fields of the row stay. Returns *obj*.
    """
    row = type(obj).objects.get(pk=obj.pk)
    fields = _put_stored_value(row, value)
    type(obj).objects.filter(pk=obj.pk).update(**{field: getattr(row, field) for field in fields})
    return obj


def mapping_summary(obj) -> dict:
    """
    Return the mapping of *obj* in terms that do not depend on the storage, to compare in an assertion.

    Each stored server entry maps to its set fields: ``own``, ``oob``, ``oob_type``,
    ``oob_recorded`` (an OOB entry with no ID), ``migrated_to`` (the winner pk of an effective
    marker) and ``migration_recorded`` (a stored marker that is not effective), or to ``{}`` when it
    has no readable field. A named preference is ``"preferred": server``, a malformed one
    ``PreferenceStatus.MALFORMED``. An unusable mapping is ``{"quarantined": True}``, and no mapping
    is ``{}``.

    Raises:
        ValueError: *obj* holds a legacy value; only a legacy runtime test reads one, with
            :func:`stored_mapping_for_test`.

    """
    mapping = read_mapping(obj)
    if mapping.container is ContainerStatus.LEGACY:
        raise ValueError("A legacy mapping has no server-scoped summary.")
    if mapping.container is ContainerStatus.INVALID:
        return {"quarantined": True}
    summary = {}
    for entry in mapping.servers:
        if entry.server in ("preferred", "quarantined"):
            raise ValueError(f"The server key {entry.server!r} collides with a summary key.")
        fields = {
            "own": entry.own_id,
            "oob": entry.oob_id,
            "oob_type": entry.oob_type if entry.oob_recorded else None,
            "oob_recorded": entry.oob_recorded and entry.oob_id is None or None,
            "migrated_to": entry.migration.effective.device_id if entry.migration.effective else None,
            "migration_recorded": entry.migration.recorded and entry.migration.effective is None or None,
        }
        summary[entry.server] = {key: value for key, value in fields.items() if value is not None}
    if mapping.preference.status is PreferenceStatus.NAMED:
        summary["preferred"] = mapping.preference.server
    elif mapping.preference.status is PreferenceStatus.MALFORMED:
        summary["preferred"] = PreferenceStatus.MALFORMED
    return summary


def stored_mapping_for_test(obj):
    """Return a copy of the raw mapping that *obj* stores, or None; only for a legacy runtime or a storage shape test."""
    return copy.deepcopy(_stored_value(obj))


def mapping_from_change_record(change, *, before):
    """
    Return the raw stored mapping in the before-state (*before*) or the after-state of an ObjectChange.

    Raises:
        ValueError: The record has no data for that side, for example the before-state of a create.

    """
    data = change.prechange_data if before else change.postchange_data
    if data is None:
        raise ValueError(f"The change record has no {'before' if before else 'after'}-state.")
    return data["custom_fields"].get(_MAPPING_KEY)


def custom_fields_without_mapping(custom_fields):
    """Return a copy of a custom field container without the stored mapping, to compare the other fields."""
    rest = copy.deepcopy(custom_fields)
    rest.pop(_MAPPING_KEY, None)
    return rest


def mapped_on_server_constraint(server):
    """Return an object permission constraint that admits only objects with an entry on *server*, as an operator can write one."""
    return {f"{_STORAGE_FIELD}__{_MAPPING_KEY}__{server}__isnull": False}


def seed_legacy(obj, legacy_id, *, save=True):
    """Seed the bare legacy value *legacy_id* on *obj*, which resolves on every server; return *obj*."""
    fields = _put_stored_value(obj, legacy_id)
    if read_mapping(obj).container is not ContainerStatus.LEGACY:
        raise AssertionError("The legacy seed must read as a legacy mapping.")
    if save:
        _save(obj, fields)
    return obj


def seed_malformed_entry(obj, server, entry, *, save=True):
    """Seed the hand-edited *entry* on *server*, which no builder writes; the other servers stay. Return *obj*."""
    stored = copy.deepcopy(_stored_value(obj))
    stored = {} if stored is None else stored
    if not isinstance(stored, dict):
        raise ValueError(f"Cannot store an entry on a {read_mapping(obj).container} mapping.")
    stored[server] = copy.deepcopy(entry)
    fields = _put_stored_value(obj, stored)
    if save:
        _save(obj, fields)
    return obj
