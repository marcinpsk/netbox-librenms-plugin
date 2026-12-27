"""
One definition of how the plan of an interface row differs from the NetBox interface it syncs onto.

The planner (``assessment.interfaces``) decides every value that a sync writes. This module compares
those values with the interface, so the table paints its columns, the per-row sync button and the
sync-state filter from one verdict, and none of them decides a value again. It also holds the
normalisers that turn a LibreNMS port field into the value that NetBox stores.
"""

import copy
from typing import NamedTuple

from dcim.choices import InterfaceTypeChoices
from dcim.fields import MACAddressField
from dcim.models import Interface
from django.core.exceptions import ValidationError

from netbox_librenms_plugin.assessment.vlans import VLANState
from netbox_librenms_plugin.constants import (
    DUPLICATE_PORT_ID_REASON,
    HOST_NAME_COLLISION_REASON,
    INTERFACE_SYNC_EXTRA_FIELDS,
    INTERFACE_SYNC_FIELD_PAIRS,
    REPORTED_NAME_PORT_COLLISION_REASON,
)
from netbox_librenms_plugin.interface_rules import RuleDecisionKind, rule_names
from netbox_librenms_plugin.server_mappings import read_mapping
from netbox_librenms_plugin.utils import (
    bounded_interface_text,
    hidden_refusal_text,
    is_active_superuser,
    netbox_interface_clean,
    refused_model_field,
)

# Per-field verdicts. NOT_SYNCED marks every field of a row that no sync may write.
ABSENT = "absent"
DIFFERS = "differs"
MATCHES = "matches"
NOT_SYNCED = "not_synced"

# Row states.
ROW_ABSENT = "absent"
ROW_DIFFERS = "differs"
ROW_IN_SYNC = "in_sync"
ROW_IGNORED = "ignored"
ROW_AMBIGUOUS = "ambiguous"
ROW_OWNER_UNRESOLVED = "owner_unresolved"
ROW_INCOMPLETE = "incomplete"

# Rows that offer no sync action: the interface write check or the missing owner blocks every write.
BLOCKED_ROW_STATES = frozenset({ROW_IGNORED, ROW_AMBIGUOUS, ROW_INCOMPLETE, ROW_OWNER_UNRESOLVED})
_BLOCKED_ROW_STATE_BY_KIND = {
    RuleDecisionKind.IGNORE: ROW_IGNORED,
    RuleDecisionKind.AMBIGUOUS: ROW_AMBIGUOUS,
    RuleDecisionKind.INCOMPLETE: ROW_INCOMPLETE,
}

# Every field one sync writes, in the order the table shows them.
SYNC_FIELDS = tuple(netbox_field for _, netbox_field in INTERFACE_SYNC_FIELD_PAIRS) + INTERFACE_SYNC_EXTRA_FIELDS

# The model attribute each field needs. A model without it (VMInterface has no type or speed)
# cannot be changed by that part of the sync, so the field is reported as matching. Every
# interface model holds a mapping, so librenms_id needs no attribute.
_REQUIRED_ATTRIBUTE = {
    "name": "name",
    "type": "type",
    "speed": "speed",
    "description": "description",
    "mtu": "mtu",
    "enabled": "enabled",
    "mac_address": "mac_addresses",
    "vlans": "mode",
}


class RowSyncState(NamedTuple):
    """One row's sync verdict: the row state, the verdict for each field a sync writes, and the kept type change."""

    state: str
    fields: dict
    type_kept: "KeptType | None" = None

    @property
    def differing_fields(self):
        """Return the fields a sync would change, in table order."""
        return tuple(name for name in SYNC_FIELDS if self.fields.get(name) == DIFFERS)

    def verdict(self, field):
        """Return one field's verdict, defaulting to absent for a field this row never compared."""
        return self.fields.get(field, ABSENT)


def interface_enabled_from_port(port):
    """
    Return the enabled state a sync writes from a LibreNMS port's ifAdminStatus.

    LibreNMS omits ifAdminStatus for a port it cannot poll administratively; the sync treats
    that as enabled, so the table has to read it the same way or an unpolled port renders as
    a difference that never resolves.

    Args:
        port (dict): The LibreNMS port row.

    Returns:
        bool: The enabled value a sync would write.

    """
    admin_status = port.get("ifAdminStatus")
    if admin_status is None:
        return True
    if isinstance(admin_status, str):
        return admin_status.lower() == "up"
    return bool(admin_status)


def synced_description(port, model=None):
    """
    Return the description a sync writes from a LibreNMS port's ifAlias.

    An alias echoing either canonical name is not a description, and the stored value is clipped
    to the NetBox column, so both rules are applied here as well as in the writer.

    Args:
        port (dict): The LibreNMS port row.
        model (type | None): Concrete interface model whose column bounds the text.

    Returns:
        str: The description value a sync would write.

    """
    alias = port.get("ifAlias")
    echoes_name = alias in (port.get("ifDescr"), port.get("ifName"))
    usable_alias = alias if isinstance(alias, str) and not echoes_name else ""
    return bounded_interface_text("description", usable_alias, model)


def syncable_mac_address(mac_address):
    """
    Return the MAC a sync would write, or None when LibreNMS reported nothing usable.

    NetBox's own field decides: the macaddr column rejects whatever netaddr cannot parse, so a
    value it refuses can never reach the interface and must not be reported as a difference.

    Args:
        mac_address (object): The raw LibreNMS ifPhysAddress value.

    Returns:
        str | None: The MAC to write, or None when there is nothing to write.

    """
    if not isinstance(mac_address, str) or not mac_address.strip():
        return None
    try:
        MACAddressField().to_python(mac_address)
    except ValidationError:
        return None
    return mac_address


# This is the refusal type that caught-error-text trusts in _first_refusal.
# nosemgrep: caught-error-text-shadow  # noqa: ERA001
class TypeRefusal(NamedTuple):
    """Why a saved interface cannot take a type: the first message, and the Interface field it refuses."""

    message: str
    # A concrete Interface field name, or None when the error names no such field.
    field: str | None
    # The plugin's own rule has fixed text that names no object, so every viewer gets it.
    plugin_rule: bool = False

    def text_for(self, user):
        """Return the message for the plugin's rule or a superuser, else a reason that names no object."""
        # NetBox's message (and an admin validator's or another plugin's) can name any object.
        if self.plugin_rule or is_active_superuser(user):
            return self.message
        return hidden_refusal_text(Interface, [] if self.field is None else [self.field])


class KeptType(NamedTuple):
    """A type change that a sync holds: the names of the rules that set the type, the type, and the refusal."""

    rules: str
    new_type: str
    refusal: TypeRefusal

    def note_for(self, user):
        """Return the note a page shows *user*."""
        return self._note(self.refusal.text_for(user))

    @property
    def log_note(self):
        """Return the note with the full refusal message, for the server log."""
        return self._note(self.refusal.message)

    def _note(self, refusal_text):
        return f"type kept: interface {self.rules} sets {self.new_type}: {refusal_text}"


class PlannedType(NamedTuple):
    """The type a sync writes to one interface, and the kept change (None when the sync does not keep the type)."""

    value: str | None
    kept: KeptType | None


# This is the refusal factory that caught-error-text trusts.
# nosemgrep: caught-error-text-shadow  # noqa: ERA001
def _first_refusal(exc):
    """Return the first message of NetBox's *exc*, with the Interface field it refuses."""
    if not hasattr(exc, "error_dict"):
        return TypeRefusal(exc.messages[0], None)
    # The message goes into a TypeRefusal, and TypeRefusal.text_for applies the superuser rule.
    # nosemgrep: caught-error-text  # noqa: ERA001
    key, messages = next(iter(exc.message_dict.items()))
    # The message goes into a TypeRefusal, and the key only selects a concrete Interface field.
    # nosemgrep: caught-error-text  # noqa: ERA001
    return TypeRefusal(messages[0], refused_model_field(Interface, key))


def type_change_refusal(interface, new_type):
    """
    Return why a persisted interface cannot take *new_type*, or None when it can.

    NetBox judges an in-memory copy that has the new type. The plugin adds one rule NetBox does
    not have: an aggregate with LAG members stays ``lag``. The first failure is the reason. NetBox's
    message can name any object, so a page shows it through ``TypeRefusal.text_for``.

    Args:
        interface (Interface): The saved interface, with its current links.
        new_type (str): The type to check.

    Returns:
        TypeRefusal | None: The first refusal, or None.

    """
    candidate = copy.copy(interface)
    candidate.type = new_type
    try:
        candidate.clean_fields(exclude=[field.name for field in candidate._meta.fields if field.name != "type"])
    except ValidationError as exc:
        # _first_refusal returns a TypeRefusal, and TypeRefusal.text_for applies the superuser rule.
        # nosemgrep: caught-error-text  # noqa: ERA001
        return _first_refusal(exc)
    # A prefetched member_interfaces (the interface tab) answers from its cache; a fresh row queries.
    if new_type != InterfaceTypeChoices.TYPE_LAG and interface.member_interfaces.exists():
        return TypeRefusal("An interface with LAG members must keep type lag.", "type", plugin_rule=True)
    try:
        netbox_interface_clean(candidate)
    except ValidationError as exc:
        # _first_refusal returns a TypeRefusal, and TypeRefusal.text_for applies the superuser rule.
        # nosemgrep: caught-error-text  # noqa: ERA001
        return _first_refusal(exc)
    return None


def planned_interface_type(interface, decision, *, created):
    """
    Return the type a sync writes to *interface* for a write *decision*.

    An unmapped port has no opinion: it keeps the current type, or fills ``other`` on a type-less
    interface. An interface this sync just created, or an unchanged type, takes the decision's
    type with no query. Any other type change is checked by ``type_change_refusal``; a refusal
    keeps the current type.

    Args:
        interface (Interface | VMInterface): The interface the port syncs onto.
        decision (RuleDecision): The UNMAPPED or SET_TYPE decision for the port.
        created (bool): Whether this sync created the interface.

    Returns:
        PlannedType: The type to write (None for a VMInterface, which has no type), and the kept change.

    """
    if not isinstance(interface, Interface):
        return PlannedType(None, None)
    new_type = decision.netbox_type
    if new_type is None:
        return PlannedType(interface.type or InterfaceTypeChoices.TYPE_OTHER, None)
    if created or new_type == interface.type:
        return PlannedType(new_type, None)
    refusal = type_change_refusal(interface, new_type)
    if refusal is None:
        return PlannedType(new_type, None)
    return PlannedType(interface.type, KeptType(rule_names(decision.rules), new_type, refusal))


def _name_differs(plan, interface, server_key):
    # A name that another LibreNMS port holds is a conflict that the row names, not a difference.
    return plan.synced_name is not None and plan.synced_name != interface.name


def _mac_address_differs(plan, interface, server_key):
    mac_address = plan.effects.mac_address
    if mac_address is None:
        # The writer skips a MAC it cannot store, so it cannot change anything.
        return False
    existing = next((mac for mac in interface.mac_addresses.all() if mac.mac_address == mac_address), None)
    if existing is None:
        return True
    if hasattr(interface, "primary_mac_address_id"):
        return interface.primary_mac_address_id != existing.pk
    return False


def _librenms_id_differs(plan, interface, server_key):
    stored = read_mapping(interface).own_id(server_key)
    return stored is None or str(stored) != str(plan.port_id)


def _vlans_differ(plan, interface, server_key):
    vlans = plan.vlans
    if vlans is None or plan.effects.vlans is None:
        # No sync writes a VLAN of this row.
        return False
    if (interface.mode or None) != vlans.mode:
        return True
    # A VID that is not resolved keeps the row out of sync until the user or NetBox resolves it.
    outcomes = (*vlans.tagged, *((vlans.untagged,) if vlans.untagged else ()))
    if any(outcome.vlan is None for outcome in outcomes):
        return True
    if (vlans.untagged.vlan.pk if vlans.untagged else None) != interface.untagged_vlan_id:
        return True
    return {outcome.vlan.pk for outcome in vlans.tagged} != {vlan.pk for vlan in interface.tagged_vlans.all()}


def _value_differs(field, plan, interface):
    """Return whether the planned value of a plain column differs from the stored one."""
    return getattr(plan.effects, field) != getattr(interface, field)


# The fields whose comparison is more than one column; the rest compare the planned value.
_RULES = {
    "name": _name_differs,
    "mac_address": _mac_address_differs,
    "librenms_id": _librenms_id_differs,
    "vlans": _vlans_differ,
}


def blocked_row_state(decision):
    """Return the blocked row state of a rule *decision* (None means no resolved owner), or None when a sync may write."""
    return ROW_OWNER_UNRESOLVED if decision is None else _BLOCKED_ROW_STATE_BY_KIND.get(decision.kind)


def row_sync_state(record, *, server_key):
    """
    Return how one interface table row compares with the NetBox interface of its plan.

    Computed once per row and kept on the row as ``_sync_state``, because every coloured column, the
    row's sync button and the sync-state filter read the same verdict.

    Args:
        record (dict): The interface table row, with its ``plan``.
        server_key (str): The LibreNMS server the row's port_id belongs to.

    Returns:
        RowSyncState: The row state and each field's verdict.

    """
    state = record.get("_sync_state")
    if state is None:
        state = record["_sync_state"] = plan_sync_state(record["plan"], server_key=server_key)
    return state


def plan_sync_state(plan, *, server_key):
    """
    Return the sync state of the plan of one row against the NetBox interface that the user may view.

    Args:
        plan (InterfaceRowPlan): The plan of the row.
        server_key (str): The LibreNMS server the row's port_id belongs to.

    Returns:
        RowSyncState: The row state and each field's verdict.

    """
    # A blocked row is decided before absence: no sync may create it either.
    blocked_state = blocked_row_state(plan.decision)
    if blocked_state is not None:
        return RowSyncState(blocked_state, dict.fromkeys(SYNC_FIELDS, NOT_SYNCED))

    interface = plan.interface
    if interface is None:
        return RowSyncState(ROW_ABSENT, dict.fromkeys(SYNC_FIELDS, ABSENT))

    fields = {}
    for field in SYNC_FIELDS:
        if field in _REQUIRED_ATTRIBUTE and not hasattr(interface, _REQUIRED_ATTRIBUTE[field]):
            fields[field] = MATCHES
            continue
        rule = _RULES.get(field)
        differs = _value_differs(field, plan, interface) if rule is None else rule(plan, interface, server_key)
        fields[field] = DIFFERS if differs else MATCHES
    state = ROW_DIFFERS if DIFFERS in fields.values() else ROW_IN_SYNC
    return RowSyncState(state, fields, plan.kept_type)


def vlan_css_class(vlan_type, resolution, interface):
    """
    Return the colour of one VLAN of a row, by its resolution and the VLANs of the interface.

    Args:
        vlan_type (str): ``U`` for the untagged VLAN, ``T`` for a tagged one.
        resolution (VLANResolution): Where the VID resolves in NetBox.
        interface (Interface | VMInterface | None): The interface that the user may view.

    Returns:
        str: Green for the VLAN that the interface has, orange for another one of the same VID or an
            ambiguous VID, red for a VLAN that NetBox or the interface does not have.

    """
    if resolution.state is VLANState.AMBIGUOUS:
        return "text-warning"
    if interface is None or resolution.vlan is None:
        return "text-danger"
    if vlan_type == "U":
        if interface.untagged_vlan_id is None:
            return "text-danger"
        return "text-success" if interface.untagged_vlan_id == resolution.vlan.pk else "text-warning"
    tagged = interface.tagged_vlans.all()
    if any(vlan.pk == resolution.vlan.pk for vlan in tagged):
        return "text-success"
    return "text-warning" if any(vlan.vid == resolution.vlan.vid for vlan in tagged) else "text-danger"


def project_row(port, plan, page_object, interface_name_field):
    """
    Set the keys that the table reads of one row from its *plan*.

    Only what the user may view is set: a hidden interface, name holder or owner is not named.

    Args:
        port (dict): The port row, changed in place.
        plan (InterfaceRowPlan): The plan of the row.
        page_object (Device | VirtualMachine): The object of the page. A row without an owner acts on it.
        interface_name_field (str): The port field that names an interface.

    """
    port["port_id"] = plan.port_id
    port["plan"] = plan
    port["netbox_interface"] = plan.interface
    port["synced_name"] = plan.synced_name
    port["synced_name_is_derived"] = plan.synced_name is not None and plan.synced_name != port.get(interface_name_field)
    port["synced_name_contested"] = plan.name_rejection in (
        HOST_NAME_COLLISION_REASON,
        REPORTED_NAME_PORT_COLLISION_REASON,
    )
    port["synced_name_rejection_reason"] = plan.name_rejection
    port["reported_name_owner"] = plan.name_owner if plan.name_holder_shown else None
    port["reported_name_owner_changeable"] = plan.name_holder_shown and plan.name_holder_changeable
    port["member_withheld"] = plan.owner_withheld
    port["selected_object_id"] = None if plan.owner_withheld else (plan.owner or page_object).pk
    port["sync_target_resolvable"] = not plan.owner_withheld and plan.refusal != DUPLICATE_PORT_ID_REASON
