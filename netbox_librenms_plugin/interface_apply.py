"""
Write planned interface rows to NetBox (``assessment.interfaces.plan_interface_rows``).

Every value comes from the plan: this module decides no name, type, owner, VLAN or link. It checks
that a row is still the one that was planned, writes it, and reports what it did.
"""

import logging
from dataclasses import dataclass, field
from functools import partial

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from netbox_librenms_plugin.assessment.interfaces import RELATION_LABELS, link_writes, row_write
from netbox_librenms_plugin.interface_diff import type_change_refusal
from netbox_librenms_plugin.interface_relationships import (
    lag_aggregate_needs_promotion,
    parent_child_needs_promotion,
    with_validated_relations,
)
from netbox_librenms_plugin.interface_sync import (
    ApplicationResult,
    assign_interface_mac,
    changed_fields,
    component_row_savepoint,
    copy_before_change,
    keep_change_log_before_state,
    write_interface_row,
)
from netbox_librenms_plugin.server_mappings import assign_port, read_mapping
from netbox_librenms_plugin.transactions import row_changed
from netbox_librenms_plugin.utils import netbox_interface_clean

logger = logging.getLogger(__name__)

CONCURRENT_CHANGE_REASON = "another operation changed NetBox during the sync"
NAME_TAKEN_REASON = "another selected row takes its name"
TARGET_MISSING_REASON = "NetBox has no interface that this sync can use for its LibreNMS port"
LINK_INVALID_REASON = "NetBox does not accept this link for the two interfaces"


def log_write(message, *args):
    """Log a write when its transaction commits, so a write that rolls back logs nothing."""
    transaction.on_commit(partial(logger.info, message, *args))


@dataclass
class Outcome:
    """What :func:`apply_rows` did, by the LibreNMS port ID of each row."""

    # The interface of each written row, as the sync leaves it.
    written: dict = field(default_factory=dict)
    # The ports whose interface the sync created.
    created: set = field(default_factory=set)
    # Why a row was not written.
    refused: dict = field(default_factory=dict)
    # (port ID, relation, reason) of each planned link that a written row did not get.
    refused_links: list = field(default_factory=list)
    # Whether NetBox changed.
    changed: bool = False


def apply_rows(rows, state, *, excluded):
    """
    Write *rows* in the transaction of the caller: first the attributes of every row, then the links.

    The caller holds the owner locks and the port claims, and every row was planned against *state* in
    this transaction. No row is planned again: an interface that is not as
    it was planned raises a conflict, so the caller plans a new attempt.

    Args:
        rows (Iterable[InterfaceRowPlan]): The selected rows, in the order of the page.
        state (InterfaceState): The state that the rows were planned against.
        excluded (Collection[str]): The columns that the form excludes.

    Returns:
        Outcome: What was written, created and refused.

    Raises:
        ConcurrentRowChange: Another operation changed an interface after it was planned.

    """
    outcome = Outcome()
    # The interface of each pk as this attempt knows it: as planned, or as it wrote it.
    known = {interface.pk: interface for interface in state.interfaces}
    plans = {plan.port_id: plan for plan in rows}
    # The names that the written rows took: every row was planned before the first one was written.
    taken_names = set()
    for port_id, plan in plans.items():
        if (reason := plan.refusal_for(excluded)) is not None:
            outcome.refused[port_id] = reason
            continue
        write = row_write(plan, excluded)
        target = plan.operation.assumptions.target
        if (plan.owner.pk, write.columns.get("name")) in taken_names:
            outcome.refused[port_id] = NAME_TAKEN_REASON
            continue
        try:
            with component_row_savepoint():
                interface, changed = _write_attributes(plan, write, state, target)
        except IntegrityError:
            logger.warning("Interface row of LibreNMS port %s was refused by the database", port_id, exc_info=True)
            outcome.refused[port_id] = CONCURRENT_CHANGE_REASON
            continue
        taken_names.add((plan.owner.pk, interface.name))
        known[interface.pk] = outcome.written[port_id] = interface
        if target is None:
            outcome.created.add(port_id)
        outcome.changed = outcome.changed or changed or target is None
    _write_links(plans, state, known, outcome, excluded)
    return outcome


def _write_attributes(plan, write, state, target):
    """Create or update the interface of one row with everything but its links; return the ``InterfaceWrite``."""
    created = target is None
    if created:
        owner = {state.owner_field.removesuffix("_id"): plan.owner}
        interface = state.model.objects.create(**owner, name=write.columns["name"])
    else:
        interface = plan.interface
        if "type" in write.columns and plan.kept_type is not None:
            logger.warning("Interface %s (%s): %s", interface.pk, interface.name, plan.kept_type.log_note)

    def set_values(row):
        if not created:
            _require_planned(row, interface)
            _require_type(row, write.columns.get("type"), interface)
        for column, value in write.columns.items():
            setattr(row, column, value)
        if write.vlans is not None:
            row.mode = write.vlans.mode
            untagged = write.vlans.untagged
            if untagged is None or untagged.vlan is not None:
                row.untagged_vlan = untagged.vlan if untagged is not None else None
        mapping_change = assign_port(row, state.server_key, plan.port_id)
        mac_changed = write.mac_address is not None and assign_interface_mac(row, write.mac_address)
        return ApplicationResult(mac_changed, mapping_change)

    # The attempt checks the scope of every written row after its last write.
    written = write_interface_row(interface, set_values, fresh_read_queryset=state.model.objects.all(), created=created)
    if write.vlans is None:
        return written
    # After the save: NetBox reads the row again when its tagged VLANs change.
    row = written.interface
    current = dict(row.tagged_vlans.values_list("pk", "vid"))
    tagged = write.vlans.tagged_vlan_ids(current)
    if tagged == current.keys():
        return written
    # The change merges into the record of the row's save only inside a NetBox request.
    row.snapshot()
    row.tagged_vlans.set(tagged)
    return written._replace(changed=True)


def _require_planned(row, planned):
    """Raise a conflict when *row* has not the name, type, LibreNMS mapping and links of the *planned* interface."""
    planned_links = {f"{relation}_id": getattr(planned, f"{relation}_id", None) for relation in RELATION_LABELS}
    if (
        row.name != planned.name
        or getattr(row, "type", None) != getattr(planned, "type", None)
        or read_mapping(row) != read_mapping(planned)
        # A link that another operation adds stays, because a plan without a link writes none.
        or any(pk is not None and getattr(row, column) != pk for column, pk in planned_links.items())
    ):
        raise row_changed(planned.name)


def _require_type(row, new_type, planned):
    """Raise a conflict when the links that *row* has now refuse the type that the plan gives it."""
    if new_type is not None and new_type != row.type and type_change_refusal(row, new_type) is not None:
        raise row_changed(planned.name)


def _write_links(plans, state, known, outcome, excluded):
    """Set the planned links of every written row, each in its own savepoint."""
    links = []
    rows = {port_id: port_id in outcome.written for port_id in plans}
    for port_id, source in outcome.written.items():
        for relation, link in link_writes(plans[port_id], excluded, rows).items():
            target = link.target
            if target is None and link.port_id in outcome.written:
                target = outcome.written[link.port_id].pk
            if link.refusal is not None:
                outcome.refused_links.append((port_id, relation, link.refusal))
            elif target is None:
                outcome.refused_links.append((port_id, relation, TARGET_MISSING_REASON))
            elif link.promotes is not None or getattr(source, f"{relation}_id") != target:
                links.append((port_id, relation, link, source.pk, target))
    if not links:
        return
    pks = {pk for *_, source, target in links for pk in (source, target)}
    # A late lock in one order: the attributes of every row are written.
    ends = with_validated_relations(state.model.objects.select_for_update(of=("self",)).filter(pk__in=pks))
    locked = {row.pk: row for row in ends.order_by("pk")}
    for pk in pks:
        if pk not in locked:
            raise row_changed(known[pk].name)
        _require_planned(locked[pk], known[pk])
    for port_id, relation, link, source, target in links:
        _write_link(port_id, relation, link, (locked[source], locked[target]), outcome)


def _write_link(port_id, relation, link, ends, outcome):
    """Set one link between two locked rows, and give the type that the plan gives with it."""
    source, target = ends
    # The attributes that this attempt wrote can already give the type.
    promoted = (relation == "lag" and lag_aggregate_needs_promotion(target)) or (
        relation == "parent" and parent_child_needs_promotion(source)
    )
    if not promoted and getattr(source, f"{relation}_id") == target.pk:
        return
    prepare_target = partial(promote_lag_aggregate, with_restore=True) if link.promotes == "lag" else None
    prepare_source = partial(promote_parent_child, with_restore=True) if link.promotes == "virtual" else None
    try:
        with component_row_savepoint():
            apply_interface_relationship(source, relation, target, prepare_target, prepare_source)
    except (ValidationError, IntegrityError):
        logger.warning("Bulk sync: %s link %s -> %s was refused", relation, source.name, target.name, exc_info=True)
        outcome.refused_links.append((port_id, relation, LINK_INVALID_REASON))
        return
    outcome.changed = True
    log_write("Bulk sync: set %s.%s = %s", source.name, relation, target.name)


def promote_lag_aggregate(agg, *, with_restore):
    """
    Bump a LAG aggregate to ``type=lag`` in memory; NetBox's ``clean()`` does not require it.

    Single home for the "promote aggregate to type=lag, persist only that column" rule shared by the
    bulk sync (:func:`apply_rows`) and the single-row LAG
    endpoint (``SyncInterfaceLagView._prepare_related``) so they can't drift on the promotion or the
    save fields. Returns None when *agg* isn't an Interface or is already ``type=lag``.

    The persist saves ONLY the ``type`` column and ``last_updated`` (which ``update_fields`` skips
    otherwise) so a concurrent edit to the aggregate's other fields — loaded into the shared
    interface index outside the row lock — is not clobbered.

    Args:
        agg: The aggregate interface to promote.
        with_restore (bool): When True (the bulk pass, which reuses the aggregate across member
            rows), return a ``(persist, restore)`` pair — ``restore`` reverts the in-memory type so
            a later valid member sharing this aggregate still saves it if an earlier member's link
            failed validation. When False, return the bare ``persist`` callable.

    Returns:
        callable | tuple | None: ``persist`` (or ``(persist, restore)``), or None when nothing to do.

    """
    if not lag_aggregate_needs_promotion(agg):
        return None
    original_type = agg.type
    agg.type = "lag"

    def _persist():
        # NetBox 4.4 can crash while it validates a cross-member parent before it reports
        # the type conflict. Reject the invalid aggregate state before calling clean().
        if agg.parent_id is not None:
            raise ValidationError({"type": "A LAG aggregate cannot have a parent interface."})
        # Validate the rest of the prepared aggregate state before saving its new type.
        agg.clean()
        agg.save(update_fields=["type", "last_updated"])
        log_write("Set interface %s type=lag", agg.name)

    if with_restore:
        return (_persist, lambda: setattr(agg, "type", original_type))
    return _persist


def promote_parent_child(child, *, with_restore):
    """Promote a non-channel child to type=virtual before parent validation; the save of its parent link writes the type."""
    if not parent_child_needs_promotion(child):
        return None
    original_type = child.type
    child.type = "virtual"

    def _report():
        log_write("Set interface %s type=virtual", child.name)

    if with_restore:
        return (_report, lambda: setattr(child, "type", original_type))
    return _report


def apply_interface_relationship(
    source_iface,
    relation_field,
    related_iface,
    prepare_related=None,
    prepare_source=None,
):
    """
    Set ``source_iface.<relation_field> = related_iface``, validate, and persist both sides.

    The single place the relationship set -> validate -> persist sequence lives, shared by the
    bulk sync (:func:`apply_rows`) and the inline single-row endpoints
    (``_BaseRelationshipSyncView``) so a fix applies once, not twice.

    The optional preparation hooks may mutate either interface before validation. Each hook
    returns a persist callable or a ``(persist, restore)`` pair. The persist call runs only after
    validation. The restore call repairs shared in-memory objects after a failed edge. The related
    hook's persist saves the related row. The source is saved once, with every column that the
    edge changed on it (also a column that the source hook changed), and then the source hook's
    persist runs.

    Both rows are persisted with ``update_fields`` so a concurrent edit to their other columns
    isn't clobbered: the objects may have been loaded into a shared index outside any row lock,
    so a full ``save()`` of the stale instance would lose-update the concurrent write. Each saved
    row gets its state before the edge as the change log's before-state.

    Raises:
        ValidationError: when the source fails ``clean()`` (after restoring the related
            mutation); the caller decides how to surface it (bulk logs+skips, single-row 409).

    """
    # Capture the source's original FK before mutating: source_iface (and the aggregate) are
    # reused across rows via the shared interface index, so a failed attempt must leave BOTH
    # unmutated. Otherwise a later edge validates source_iface against the rolled-back (but
    # still in-memory) FK, or — because the aggregate already looks type=lag in memory — a later
    # member sharing it skips the type bump and never persists it, leaving the DB type stale.
    relation_id_field = f"{relation_field}_id"
    original_related_id = getattr(source_iface, relation_id_field)
    source_before, related_before = copy_before_change(source_iface), copy_before_change(related_iface)
    setattr(source_iface, relation_field, related_iface)
    prepared_source = prepare_source(source_iface) if prepare_source else None
    prepared_related = prepare_related(related_iface) if prepare_related else None

    def _callbacks(prepared):
        return prepared if isinstance(prepared, tuple) else (prepared, None)

    persist_source, restore_source = _callbacks(prepared_source)
    persist_related, restore_related = _callbacks(prepared_related)

    def _restore_in_memory():
        setattr(source_iface, relation_id_field, original_related_id)
        if restore_source:
            restore_source()
        if restore_related:
            restore_related()

    try:
        # These are existing, DB-valid rows and this path changes only one relationship FK.
        # NetBox's model clean() contains the cross-owner/type/self-link rules that matter here.
        # Running full_clean() would revalidate every unchanged FK and uniqueness constraint,
        # adding several SELECTs per edge while all relationship rows remain locked.
        netbox_interface_clean(source_iface)
        if persist_related:
            keep_change_log_before_state(related_iface, related_before)
            persist_related()
        if source_fields := [field.name for field in changed_fields(source_iface, source_before)]:
            keep_change_log_before_state(source_iface, source_before)
            source_iface.save(update_fields=[*source_fields, "last_updated"])
        if persist_source:
            persist_source()
    except (ValidationError, IntegrityError):
        # clean() rejection OR a statement-time persist failure (the savepoint rolls back
        # the DB, but the in-memory instances stay mutated): undo both before the caller skips
        # this row and continues the batch against the shared index.
        _restore_in_memory()
        raise
