"""
Assess an interfaces source snapshot, and plan what a sync does with each of its port rows.

:func:`assess_interfaces` reads the snapshot and the stored name rules. :func:`plan_interface_rows`
compares the assessed rows with one NetBox state. Neither needs a request, a cache or HTTP, and
neither writes, so the tab, the verify, the sync and the rebind read one result.
"""

import copy
import hashlib
import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from dcim.models import Interface
from virtualization.models import VMInterface

from netbox_librenms_plugin import confirmation_intent as intent
from netbox_librenms_plugin.acquisition.registry import Resource
from netbox_librenms_plugin.acquisition.resources import blocked_scopes, device_os
from netbox_librenms_plugin.assessment.vlans import VLANResolution, resolve_vlan
from netbox_librenms_plugin.constants import (
    NAME_OWNER_STALE,
    DUPLICATE_PORT_ID_REASON,
    HOST_NAME_COLLISION_REASON,
    MAIN_INVENTORY_SOURCE,
    OOB_INVENTORY_SOURCE,
    PORT_ID_SOURCE_COLLISION_REASON,
    REPORTED_NAME_PORT_COLLISION_REASON,
)
from netbox_librenms_plugin.interface_diff import (
    KeptType,
    interface_enabled_from_port,
    planned_interface_type,
    syncable_mac_address,
    synced_description,
)
from netbox_librenms_plugin.interface_relationships import (
    lag_aggregate_needs_promotion,
    linked_interface_matches,
    parent_child_needs_promotion,
    promotion_conflict,
    resolve_port_relationships,
)
from netbox_librenms_plugin.interface_rules import InterfaceRuleMatcher, RuleDecision, RuleDecisionKind, decision_reason
from netbox_librenms_plugin.librenms_ids import normalize_librenms_port_id
from netbox_librenms_plugin.models import PortStackLagPattern
from netbox_librenms_plugin.server_mappings import MappingRole, name_match_may_be_port, read_mapping
from netbox_librenms_plugin.utils import (
    ReportedNameOwner,
    apply_lag_vlan_fill,
    coerce_interface_mtu,
    convert_speed_to_kbps,
    effective_vlan_mode,
    get_interface_port_identity_sets,
    normalize_relationship_maps,
    reported_name_owners,
    resolve_interface_row_device,
    syncable_interface_name,
    synced_interface_names,
)


def parse_port_vlan_data(port_data: dict, interface_name_field: str = "ifName") -> dict:
    """
    Return the VLAN fields of a LibreNMS port row, in the shape the interface readers use.

    The ports contract (``acquisition.responses.ports``) admits only rows whose VLAN fields name VLAN ids.

    Args:
        port_data: A port row that the ports contract obtained.
        interface_name_field: Field to use for interface name ('ifName' or 'ifDescr')

    Returns:
        dict: Normalized structure with:
            - port_id: int
            - interface_name: str (value from interface_name_field)
            - ifName: str (always included for reference)
            - ifDescr: str (always included for reference)
            - mode: 'access' | 'tagged' | None
            - untagged_vlan: int | None
            - tagged_vlans: list[int]

    """
    if_name = port_data.get("ifName", "")
    if_vlan = port_data.get("ifVlan", "")
    # LibreNMS reports a port without a VLAN as ifVlan 0 or "0", as well as "" or null.
    if if_vlan in (0, "0"):
        if_vlan = ""
    # LibreNMS sets ifVlan for a port with a mode; only ifTrunk tells a trunk from an access port.
    if not if_vlan:
        mode = None
    elif port_data.get("ifTrunk") == "dot1Q":
        mode = "tagged"
    else:
        mode = "access"

    untagged_vlan = None
    tagged_vlans = []
    vlans = port_data.get("vlans") or []
    for vlan in vlans:
        if vlan.get("untagged") == 1:
            untagged_vlan = int(vlan["vlan"])
        else:
            tagged_vlans.append(int(vlan["vlan"]))
    # An older LibreNMS reports no vlans list, only the port's ifVlan.
    if not vlans and if_vlan:
        untagged_vlan = int(if_vlan)

    return {
        "port_id": port_data.get("port_id"),
        "interface_name": port_data.get(interface_name_field, "") or if_name,
        "ifName": if_name,
        "ifDescr": port_data.get("ifDescr", ""),
        "mode": mode,
        "untagged_vlan": untagged_vlan,
        "tagged_vlans": sorted(tagged_vlans),
    }


def stored_name_rules(librenms_os):
    """
    Return the stored LAG, SAP and bridge name rules of one LibreNMS OS, as the resolver takes them.

    Args:
        librenms_os (str): The device's LibreNMS OS; a blank OS selects no LAG or bridge rule.

    Returns:
        dict: The ``lag_patterns``, ``sap_patterns`` and ``bridge_patterns`` arguments of
            :func:`~netbox_librenms_plugin.interface_relationships.resolve_port_relationships`.

    """
    return {
        "lag_patterns": PortStackLagPattern.compiled_patterns_for_os(librenms_os),
        "sap_patterns": PortStackLagPattern.compiled_sap_patterns_for_os(librenms_os),
        "bridge_patterns": PortStackLagPattern.compiled_bridge_patterns_for_os(librenms_os),
    }


def _rows(ports, interface_name_field, source):
    """Add the parsed VLAN fields and the inventory source to each port row."""
    for port in ports:
        port.update(parse_port_vlan_data(port, interface_name_field))
        port["_source"] = source
    return ports


def _normalized_mac(port):
    """Return the port's MAC as 12 bare hex digits, or "" for a missing, malformed or placeholder MAC."""
    mac = port.get("ifPhysAddress")
    if not isinstance(mac, str):
        return ""
    normalized = "".join(ch for ch in mac.lower() if ch in "0123456789abcdef")
    # An all-zero filler on both sides is not a shared address.
    if len(normalized) != 12 or normalized == "0" * 12:
        return ""
    return normalized


def _flag_shared_macs(host_ports, oob_ports):
    """Flag each port whose MAC both the host and the OOB controller report: a shared LOM port."""
    host_pairs = [(port, _normalized_mac(port)) for port in host_ports]
    oob_pairs = [(port, _normalized_mac(port)) for port in oob_ports]
    # One set per source, so a MAC that one source reports twice is not a shared one.
    shared_macs = {mac for _port, mac in host_pairs if mac} & {mac for _port, mac in oob_pairs if mac}
    for port, mac in host_pairs + oob_pairs:
        if mac in shared_macs:
            port["_dedup_conflict"] = True


def assess_interfaces(snapshot, interface_name_field):
    """
    Return the interface rows of a source snapshot, as every interface reader shows them.

    Host rows come first, then the OOB controller's rows. The relationships come from the host rows
    only, with the name rules stored now for the device's OS. A blocked OOB scope leaves the OOB rows
    out and sets ``oob_incomplete``, so the shared-LOM state is unknown; ``oob_blockers`` names the failed sources.

    Args:
        snapshot (SourceSnapshot): A stored snapshot that holds the interfaces resource.
        interface_name_field (str): The port field that names an interface.

    Returns:
        dict: ``ports``, ``port_stack_relationships``, ``oob_incomplete`` and ``oob_blockers``.

    Raises:
        ValueError: The snapshot's host scope is blocked, so it holds no host rows to assess.

    """
    resource = Resource.INTERFACES
    blocked = blocked_scopes(snapshot, resource)
    if "host" in blocked:
        raise ValueError(f"The interfaces snapshot has no usable host scope: {blocked['host'][0].message}")
    host_ports = _rows(snapshot.value(resource, "ports"), interface_name_field, MAIN_INVENTORY_SOURCE)
    oob_ports = []
    oob_blockers = tuple(blocker.message for blocker in blocked.get("oob", ()))
    if snapshot.resources[resource].oob is not None and not oob_blockers:
        oob_ports = _rows(
            snapshot.value(resource, "ports", MappingRole.OOB), interface_name_field, OOB_INVENTORY_SOURCE
        )
        _flag_shared_macs(host_ports, oob_ports)

    device = snapshot.record(resource, "device")
    relationships = resolve_port_relationships(
        host_ports,
        snapshot.value(resource, "port_stack"),
        interface_name_field=interface_name_field,
        # Without port_stack pairs the device record is optional, and a missing OS selects no LAG rule.
        **stored_name_rules(device_os(device.value) if device.obtained else ""),
    )
    # Fill the VLAN holes of the host rows, so the table and the sync writer read one derivation.
    lag_members, _sub_interfaces, _bridge_members = normalize_relationship_maps(relationships)
    apply_lag_vlan_fill(host_ports, lag_members, interface_name_field=interface_name_field)
    return {
        "ports": host_ports + oob_ports,
        "port_stack_relationships": relationships,
        "oob_incomplete": bool(oob_blockers),
        "oob_blockers": oob_blockers,
    }


def snapshot_port_ids(snapshot):
    """Return the LibreNMS port ID of every host and OOB row of an interfaces snapshot, without a copy of the rows."""
    resource = Resource.INTERFACES
    roles = [MappingRole.OWN]
    if snapshot.resources[resource].oob is not None:
        roles.append(MappingRole.OOB)
    records = [snapshot.record(resource, "ports", role) for role in roles]
    return [port.get("port_id") for record in records if record.obtained for port in record.value]


# ---------------------------------------------------------------------------
# The row plan
# ---------------------------------------------------------------------------

# The text for an interface that the user may not view: nothing identifies it.
HIDDEN_INTERFACE = "an interface you cannot view"

TARGET_UNAVAILABLE_REASON = "selected target unavailable"
SHARED_LOM_REASON = "shared LOM already synced from the host side"
BOUND_ELSEWHERE_REASON = "LibreNMS port ID is already assigned to another NetBox interface"
UNSAFE_MATCH_REASON = "port already mapped elsewhere or ambiguous"
HOST_INTERFACE_NAME_REASON = "host interface already uses this name"
NO_CHANGE_PERMISSION_REASON = "you have no permission to change its NetBox interface"
DUPLICATE_NAME_REASON = "LibreNMS reports the name of an unbound NetBox interface for more than one port"

# What a draft reads of a row that offers no operation until the user chooses its member.
MEMBER_MISSING = intent.Unavailable("choices.member")

# The relation fields of an interface, with the word that a text uses for each.
RELATION_LABELS = {"lag": "LAG", "parent": "parent", "bridge": "bridge"}


@dataclass(frozen=True)
class VLANScope:
    """The VLANs in the scope of one interface owner, as the user may view them."""

    groups: tuple = ()
    # The specificity rank of each group, by pk (``assessment.vlans.group_ranks``).
    ranks: dict = field(default_factory=dict)
    vlans: dict = field(default_factory=dict)
    # The IPAM view permissions whose absence hides a VLAN or a group of the scope.
    hidden_permissions: tuple = ()
    # The user cannot view every group and VLAN of the scope.
    incomplete: bool = False


# The scope of an owner that the user may not view: the VIDs of the row resolve to nothing.
HIDDEN_VLAN_SCOPE = VLANScope(incomplete=True)


@dataclass(frozen=True)
class InterfaceState:
    """
    The NetBox facts that one plan reads (``interface_state.load_interface_state`` loads them).

    ``members`` holds every owner of the subject, also one that the user may not view: a row of a
    hidden owner must stay with it. ``visible_ids`` names the owners that the user may view.
    """

    subject: object
    model: type
    server_key: str
    members: tuple
    visible_ids: frozenset
    interfaces: tuple
    viewable_ids: frozenset
    changeable_ids: frozenset
    port_holders: dict
    # The held ports of which the user may view every holder.
    shown_holder_ports: frozenset
    rules: InterfaceRuleMatcher
    # The VLAN scope by owner pk. An owner without an entry has HIDDEN_VLAN_SCOPE.
    vlan_scopes: dict = field(default_factory=dict)

    @property
    def owner_field(self):
        """Return the column of the model that names an interface's owner."""
        return "virtual_machine_id" if self.model is VMInterface else "device_id"


@dataclass(frozen=True)
class InterfaceChoices:
    """
    What the user chose for the rows, in place of the inferred member and of the automatic VLAN rule.

    ``members`` holds the chosen member pk by port ID. ``vlans`` holds, by port ID, the scope choice of each
    chosen VID; every other VID takes the automatic rule.
    """

    members: Mapping = field(default_factory=dict)
    vlans: Mapping = field(default_factory=dict)


@dataclass(frozen=True)
class VLANOutcome:
    """Where one VID of a port resolves."""

    vid: int
    resolution: VLANResolution

    @property
    def vlan(self):
        """Return the NetBox VLAN, or None for a VID that is not resolved."""
        return self.resolution.vlan


@dataclass(frozen=True)
class InterfaceVLANs:
    """The VLAN outcomes of one row. An unresolved VID changes nothing on the interface."""

    mode: str | None
    untagged: VLANOutcome | None
    tagged: tuple[VLANOutcome, ...]

    @property
    def outcomes(self):
        """Return the outcome of each VID: the untagged one first, then the tagged ones by VID."""
        untagged = (self.untagged,) if self.untagged is not None else ()
        return (*untagged, *sorted(self.tagged, key=lambda outcome: outcome.vid))

    def digest(self):
        """Return one digest of the outcomes, whose size does not depend on the number of VLANs."""
        canonical = [
            [kind, item.vid, item.resolution.state, item.resolution.scope, item.vlan.pk if item.vlan else None]
            for kind, items in (("U", (self.untagged,) if self.untagged else ()), ("T", self.tagged))
            for item in items
        ]
        return hashlib.sha256(json.dumps(canonical).encode()).hexdigest()

    def tagged_vlan_ids(self, current):
        """Return the pks of the tagged VLANs that a sync leaves, for the *current* ``{pk: vid}`` of the interface."""
        unresolved = {item.vid for item in self.tagged if item.vlan is None}
        kept = {pk for pk, vid in current.items() if vid in unresolved}
        return kept | {item.vlan.pk for item in self.tagged if item.vlan is not None}


@dataclass(frozen=True)
class NameOutcome:
    """The name that a sync leaves: ``create`` and ``rename`` give *value*, ``keep`` leaves the stored name."""

    kind: str
    value: str


@dataclass(frozen=True)
class RelationOutcome:
    """The link that a sync can set for one relation (:func:`link_writes`). The empty outcome leaves the present link."""

    # The LibreNMS port at the other end.
    port_id: int | None = None
    # The interface that has the port, or None when only a sync of its row creates or finds one.
    target: int | None = None
    # The target is the only interface of the chassis with the name: a sync that selects the row does not use it.
    is_namesake: bool = False
    # Whether the link must change the type of the aggregate or of the child, when the sync keeps that type.
    promotes_as_is: bool = False
    # The same, when the sync writes that type first.
    promotes_as_synced: bool = False
    # Why the link may not change the type.
    promotion_refusal: str | None = None


NO_RELATION = RelationOutcome()


@dataclass(frozen=True)
class InterfaceRowIdentity:
    """The LibreNMS port of one row, and the inventory role that reports it."""

    port_id: int
    role: str


@dataclass(frozen=True)
class InterfaceRowOwner:
    """The Device or VirtualMachine that gets the interface."""

    model: str
    pk: int


@dataclass(frozen=True)
class InterfaceTarget:
    """The interface that a row updates, with the name and the LibreNMS port that it has before the sync."""

    pk: int
    name: str
    port_id: int | None


@dataclass(frozen=True)
class InterfaceRowAssumptions:
    """The interface that the row updates. None creates one: no interface has the port or the name on the owner."""

    target: InterfaceTarget | None


@dataclass(frozen=True)
class InterfaceRowEffects:
    """Every value that a sync gives to one interface, beside the port of the row."""

    name: NameOutcome
    # A VMInterface has no type and no speed.
    type: str | None
    speed: int | None
    description: str
    mtu: int | None
    enabled: bool
    # None leaves the MAC address: LibreNMS reports none that NetBox can store.
    mac_address: str | None
    mode: str | None
    # The digest of the VLAN outcomes. None writes no VLAN: the scope of the owner is not fully viewable.
    vlans: str | None
    lag: RelationOutcome
    parent: RelationOutcome
    bridge: RelationOutcome


@intent.register
@dataclass(frozen=True)
class InterfaceRowSync:
    """Create or update the interface of one LibreNMS port."""

    RESOURCE = intent.Resource.INTERFACE
    ACTION = "sync_row"

    identity: InterfaceRowIdentity
    choices: InterfaceRowOwner
    assumptions: InterfaceRowAssumptions
    effects: InterfaceRowEffects

    def claims(self):
        """Claim nothing but the port: the plan of a row never waits for another row of the submit."""
        return ()


@dataclass(frozen=True)
class KeptName:
    """A reported name that a bound interface does not get, because another interface holds it."""

    reported: str
    # Why, when the name belongs to another LibreNMS port; else None.
    reason: str | None
    # Whether the user may view the interface that holds the name.
    holder_shown: bool


@dataclass(frozen=True)
class InterfaceRowPlan:
    """What a sync does with one row, and the facts that a row shows."""

    port_id: int
    # The name that a text gives the row.
    label: str | None
    # The operation that the page offers. A row that only a hidden interface refuses offers one too: the writer
    # refuses it (refusal_for), so nothing on the page tells about that interface.
    operation: InterfaceRowSync | None
    # Why no sync writes the row. A reader asks refusal_for() or shown_refusal(), which count the excluded columns.
    refusal: str | None = None
    # The refusal comes from an interface that the user may not view: the row reads as one without an interface.
    refusal_hidden: bool = False
    # Why a sync refuses a bound row while the name column is not excluded: NetBox cannot store its name.
    name_refusal: str | None = None
    # Only the choice of a Virtual Chassis member is missing, so the user can pick the row and give it one.
    needs_member: bool = False
    # The owner, or None when the row has none. An owner that the user may not view is withheld.
    owner: object = None
    owner_withheld: bool = False
    # More than one row of the snapshot has the port ID, so no control of these rows says which row it acts on.
    port_id_shared: bool = False
    is_oob: bool = False
    decision: RuleDecision | None = None
    # The existing interface that stands for the port, which the user may view.
    interface: object = None
    # The values that a sync gives to the row's interface; also set for a refused row with an interface.
    effects: InterfaceRowEffects | None = None
    # The name that LibreNMS reports, and the one that a sync gives the row.
    reported_name: str | None = None
    synced_name: str | None = None
    kept_name: KeptName | None = None
    kept_type: KeptType | None = None
    name_rejection: str | None = None
    # The LibreNMS port that holds the reported name, and its interface, for a rejected name.
    name_owner: ReportedNameOwner | None = None
    name_holder_changeable: bool = False
    # The VLAN groups in the scope of the row, as the user may view them.
    vlan_groups: tuple = ()
    # The outcome of each VID, also when the owner's scope is not fully viewable and no VLAN is written.
    vlans: InterfaceVLANs | None = None
    vlan_scope_incomplete: bool = False
    # What a text calls the target of each reported link, by relation.
    relation_names: Mapping = field(default_factory=dict)
    # Why a reported link is not offered, by relation.
    refused_relations: Mapping = field(default_factory=dict)
    # The relations without a proven target whose present link matches: it stays unless the sync also writes the row of
    # the port. The operation does not hold them, because they change only what a text says.
    matched_relations: frozenset = frozenset()

    @property
    def offered(self):
        """Return what a selection of the row can hold: its operation, ``MEMBER_MISSING``, or None for nothing."""
        return self.operation or (MEMBER_MISSING if self.needs_member else None)

    @property
    def is_ignored(self):
        """Return whether an interface rule ignores the port."""
        return self.decision is not None and self.decision.kind is RuleDecisionKind.IGNORE

    @property
    def is_blocked(self):
        """Return whether no choice on the page makes the row syncable: a rule refuses it, or its owner is not usable."""
        return self.decision is None or self.owner_withheld or decision_reason(self.decision) is not None

    def link_refusal(self, relation, reason):
        """Return the text that says why the link of one *relation* is not set."""
        return f"{RELATION_LABELS[relation]} link to {self.relation_names[relation]} not synced; {reason}"

    def refusal_for(self, excluded):
        """Return why a form that excludes the columns *excluded* cannot sync the row, or None."""
        return self.refusal or (None if "name" in excluded else self.name_refusal)

    def shown_refusal(self, excluded):
        """Return what the page says of :meth:`refusal_for`: None when only a hidden interface refuses the row."""
        return None if self.refusal_hidden else self.refusal_for(excluded)

    def evidence(self, context):
        """Return the token that approves :attr:`operation` for the user and the page of *context*, or None without one."""
        return intent.offer(self.operation, context).token if self.operation is not None else None


@dataclass(frozen=True)
class RowWrite:
    """The effects of one row that remain for a form with excluded columns."""

    columns: Mapping
    mac_address: str | None
    vlans: InterfaceVLANs | None


def row_write(plan, excluded):
    """
    Return the effects of *plan* that a form with the columns *excluded* writes: the one rule for the writer and the table.

    An excluded name removes a rename, never the name of a created interface.
    """
    effects = plan.effects
    creates = effects.name.kind == "create"
    columns = {
        "name": effects.name.value,
        **({} if effects.type is None else {"type": effects.type, "speed": effects.speed}),
        "description": effects.description,
        "mtu": effects.mtu,
        "enabled": effects.enabled,
    }
    if effects.name.kind == "keep":
        del columns["name"]
    written = {name: value for name, value in columns.items() if name not in excluded or (creates and name == "name")}
    return RowWrite(
        columns=written,
        mac_address=None if "mac_address" in excluded else effects.mac_address,
        vlans=None if "vlans" in excluded or effects.vlans is None else plan.vlans,
    )


@dataclass(frozen=True)
class LinkWrite:
    """The link that one sync sets, or why it does not."""

    # The LibreNMS port at the other end, and its interface. Without a target, only the row that the sync writes has one.
    port_id: int | None = None
    target: int | None = None
    # The type that the link gives to the aggregate or to the child.
    promotes: str | None = None
    refusal: str | None = None


# Why a sync does not set a LAG link: it gives an aggregate its type only when it also writes the row of the aggregate.
AGGREGATE_TYPE_REASON = "its type is not lag, so sync both interfaces together"


def link_writes(plan, excluded, rows):
    """
    Return the ``LinkWrite`` of each link of a written row: the one rule for the writer and the table.

    A link can need a type at one end, and the sync writes the attributes first. So the type that counts
    is the one that this end has after the attributes of *rows* are written.

    Args:
        plan (InterfaceRowPlan): The plan of the row.
        excluded (Collection[str]): The columns that the form excludes.
        rows (Mapping): Whether the sync wrote the row, by the port ID of each selected row.

    """
    writes = {relation: LinkWrite(refusal=reason) for relation, reason in plan.refused_relations.items()}
    for relation in RELATION_LABELS:
        outcome = getattr(plan.effects, relation)
        if outcome != NO_RELATION and (relation not in plan.matched_relations or rows.get(outcome.port_id)):
            writes[relation] = _link_write(plan, relation, outcome, "type" in excluded, rows)
    return writes


def _link_write(plan, relation, outcome, type_excluded, rows):
    """Return the ``LinkWrite`` of one planned link of *plan*."""
    target = None if outcome.is_namesake and outcome.port_id in rows else outcome.target
    is_lag = relation == "lag"
    # Without a target, the link exists only when the sync writes the aggregate.
    keeps_aggregate = is_lag and target is not None and not rows.get(outcome.port_id, False)
    if keeps_aggregate and plan.interface is not None and plan.interface.lag_id == target:
        return LinkWrite(port_id=outcome.port_id, target=target)
    writes_type = not type_excluded and not keeps_aggregate
    promotes = outcome.promotes_as_synced if writes_type else outcome.promotes_as_is
    # Instead of the namesake, the sync creates an aggregate, which gets no type.
    if type_excluded and (promotes or (is_lag and target != outcome.target)):
        return LinkWrite(refusal=f"{'aggregate' if is_lag else 'child'} type is excluded")
    if not promotes:
        return LinkWrite(port_id=outcome.port_id, target=target)
    return LinkWrite(
        port_id=outcome.port_id,
        target=target,
        promotes="lag" if is_lag else "virtual",
        refusal=outcome.promotion_refusal or (AGGREGATE_TYPE_REASON if keeps_aggregate else None),
    )


@dataclass(frozen=True)
class RowNotes:
    """What the page says of one row, and offers for it, beside its values."""

    # Why the row cannot sync, or None.
    refusal: str | None
    # The refusal is about the name of the row.
    is_name_refusal: bool
    # The LibreNMS port that holds the reported name, when that is the refusal.
    name_owner: ReportedNameOwner | None
    # The user may move the binding of that port to the row.
    can_rebind: bool
    # The name that a sync writes, when LibreNMS reports another one.
    new_name: str | None
    kept_name: KeptName | None
    # What a sync does with each link that it does not simply set, by relation.
    links: Mapping


def row_notes(plan, excluded):
    """Return the ``RowNotes`` of *plan* for a form that excludes the columns *excluded*: the one rule for the page."""
    refusal = plan.shown_refusal(excluded)
    name_owner = plan.name_owner if plan.name_owner is not None and refusal == plan.name_owner.refusal else None
    new_name = kept_name = None
    links = {}
    if plan.effects is not None:
        links = {
            relation: _link_note(plan, relation, link, excluded)
            for relation, link in link_writes(plan, excluded, {plan.port_id: True}).items()
        }
        if refusal is None:
            new_name = row_write(plan, excluded).columns.get("name")
            kept_name = plan.kept_name
    return RowNotes(
        refusal=refusal,
        is_name_refusal=refusal in (HOST_NAME_COLLISION_REASON, REPORTED_NAME_PORT_COLLISION_REASON),
        name_owner=name_owner,
        can_rebind=name_owner is not None and name_owner.status == NAME_OWNER_STALE and plan.name_holder_changeable,
        new_name=new_name if new_name != plan.reported_name else None,
        # The note names the other interface, so the user must be able to view it.
        kept_name=kept_name if kept_name is not None and kept_name.holder_shown and "name" not in excluded else None,
        links=links,
    )


def _link_note(plan, relation, link, excluded):
    """Return what a sync does with a link that it does not simply set, or an empty string."""
    if link.refusal not in (None, AGGREGATE_TYPE_REASON):
        return plan.link_refusal(relation, link.refusal)
    name, outcome = plan.relation_names[relation], getattr(plan.effects, relation)
    if link.target is None or link.refusal is not None:
        return f"A sync sets this link only when it also writes {name}"
    if outcome.promotes_as_synced and outcome.promotion_refusal and "type" not in excluded:
        return f"A sync that also writes {name} does not set this link; {outcome.promotion_refusal}"
    return ""


@dataclass
class _Row:
    """The decisions of one port row while the planner makes them."""

    port: dict
    port_id: int
    is_oob: bool
    owner: object = None
    owner_refusal: str | None = None
    # The object whose interfaces the row is matched with: its owner, or the page object while no member is known.
    matched_owner: object = None
    decision: RuleDecision | None = None
    # The name that a text gives the row.
    label: str | None = None
    interface: object = None
    refusal: str | None = None
    refusal_hidden: bool = False
    name_refusal: str | None = None
    name: NameOutcome | None = None
    kept_name: KeptName | None = None
    type: str | None = None
    kept_type: KeptType | None = None

    @property
    def is_offered(self):
        """Return whether the page offers a sync of the row."""
        return self.refusal is None or self.refusal_hidden


def _needs_promotion(needs, interface, planned_type):
    """
    Return whether the link must change the type of one end, by the rule *needs*.

    *interface* is None for an interface that does not exist yet, and *planned_type* is None when the
    sync writes no type to it.
    """
    end = copy.copy(interface) if interface is not None else Interface()
    end.type = planned_type or end.type
    return needs(end)


def _resolve_in_scope(vid, choice, scope):
    """Return the ``VLANResolution`` of one VID in the VLAN *scope* of an owner."""
    return resolve_vlan(vid, choice, scope.ranks, scope.vlans)


def port_vlans(port, choices, scope, *, resolve=_resolve_in_scope):
    """
    Return the outcome of each VID of a port row: the one rule for the plan and for the VLAN dialog.

    Args:
        port (dict): The assessed port row.
        choices (Mapping[int, str]): The scope choice by VID. Another VID takes the automatic rule.
        scope (VLANScope): The VLANs in the scope of the owner of the row.
        resolve (Callable): Resolves a VID with its choice in *scope*.

    """
    untagged = port.get("untagged_vlan")

    def outcome(vid):
        return VLANOutcome(vid, resolve(vid, choices.get(vid), scope))

    return InterfaceVLANs(
        mode=effective_vlan_mode(port),
        untagged=outcome(untagged) if untagged else None,
        tagged=tuple(outcome(vid) for vid in port.get("tagged_vlans") or ()),
    )


class _RowPlanner:
    """Plan every row of one assessment against one state: owners first, then names, then the other facts."""

    def __init__(self, assessment, choices, state, name_field):
        self.state = state
        self.choices = choices
        self.name_field = name_field
        self.ports = assessment["ports"]
        self.snapshot_complete = not assessment["oob_incomplete"]
        self.relations = dict(
            zip(RELATION_LABELS, normalize_relationship_maps(assessment["port_stack_relationships"]), strict=True)
        )
        self.unique_port_ids, self.unambiguous_name_port_ids = get_interface_port_identity_sets(self.ports, name_field)
        self.in_chassis = getattr(state.subject, "virtual_chassis_id", None) is not None
        self.members = {member.pk: member for member in state.members}
        self.by_pk = {interface.pk: interface for interface in state.interfaces}
        self.by_name = {}
        self.names_by_owner = {}
        self.bound_ports = {}
        bound_by_owner = {}
        for interface in state.interfaces:
            owner_id = getattr(interface, state.owner_field)
            self.by_name.setdefault(interface.name, []).append(interface)
            self.names_by_owner[(owner_id, interface.name)] = interface
            # nosemgrep: mapping-read-loop-needs-prefetch  # noqa: ERA001  # load_interface_state prefetches them
            port_id = normalize_librenms_port_id(read_mapping(interface).own_id(state.server_key))
            if port_id is not None:
                bound_by_owner.setdefault((owner_id, port_id), []).append(interface)
                self.bound_ports.setdefault(owner_id, {}).setdefault(interface.name, set()).add(port_id)
        # A port that two interfaces of one owner hold says nothing about its owner.
        self.interfaces_by_port_id = {}
        for (_owner_id, port_id), interfaces in bound_by_owner.items():
            if len(interfaces) == 1:
                self.interfaces_by_port_id.setdefault(port_id, []).extend(interfaces)
        self.members_by_position = {
            member.vc_position: member for member in state.members if getattr(member, "vc_position", None) is not None
        }
        self.resolved_vlans = {}

    def plan(self):
        """Return the plan of each port, by its normalized LibreNMS port ID."""
        rows = {}
        for port in self.ports:
            port_id = normalize_librenms_port_id(port.get("port_id"))
            if port_id is not None and port_id not in rows:
                rows[port_id] = _Row(port, port_id, port.get("_source") == OOB_INVENTORY_SOURCE)
        for row in rows.values():
            row.owner, row.owner_refusal = self._owner(row)
            chosen = row.port_id in self.choices.members
            row.matched_owner = row.owner or (None if chosen else self.state.subject)
            row.decision = self._decision(row)
        self._name_rows(rows)
        for row in rows.values():
            self._resolve(row)
        self.rows = rows
        return {port_id: self._row_plan(row) for port_id, row in rows.items()}

    # Owners

    def _owner(self, row):
        """Return the owner of a row, and why it has none that a sync may write."""
        if row.port_id in self.choices.members:
            owner = self.members.get(self.choices.members[row.port_id])
            if owner is None or owner.pk not in self.state.visible_ids:
                return None, TARGET_UNAVAILABLE_REASON
            return owner, None
        if not self.in_chassis:
            return self.state.subject, None
        owner = resolve_interface_row_device(
            self.state.subject,
            row.port,
            self.name_field,
            interfaces_by_port_id=self.interfaces_by_port_id,
            members_by_position=self.members_by_position,
            members_by_id=self.members,
            return_device_on_failure=row.is_oob,
        )
        if owner is None:
            return None, "select the Virtual Chassis member that owns it"
        return owner, None if owner.pk in self.state.visible_ids else TARGET_UNAVAILABLE_REASON

    def _decision(self, row):
        """Return the rule decision of a row for its owner, or None when the owner must be chosen first."""
        check = self.state.rules.check_interface_write
        if row.owner is not None:
            # A member the user may not view is decided on the global rules, so its platform shows nothing.
            visible = row.owner.pk in self.state.visible_ids
            return check(row.port, platform_id=row.owner.platform_id if visible else None)
        # Ignored only when the rules refuse every member that the user can choose.
        platforms = {member.platform_id for member in self.state.members if member.pk in self.state.visible_ids}
        decisions = [check(row.port, platform_id=platform_id) for platform_id in sorted(platforms, key=str)]
        ignored = bool(decisions) and all(decision.kind is RuleDecisionKind.IGNORE for decision in decisions)
        return decisions[0] if ignored else None

    # Names

    def _name_rows(self, rows):
        """Decide the names of all rows together, because one row can hold the name that another reports."""
        owner_ids = {row.port_id: row.matched_owner.pk for row in rows.values() if row.matched_owner is not None}
        names, rejected = self._synced_names(owner_ids, self.bound_ports)
        self.hidden_name_port_ids = self._admit_hidden_name_conflicts(owner_ids, names, rejected)
        self.names, self.rejected_names = names, rejected
        self.name_owners = reported_name_owners(
            self.ports,
            self.name_field,
            names,
            rejected,
            target_device_ids=owner_ids,
            reserved_name_port_ids_by_device=self.bound_ports,
            snapshot_complete=self.snapshot_complete,
            model=self.state.model,
        )
        hosts = [(row, self._syncable_name(row)) for row in rows.values() if not row.is_oob]
        self.host_name_rows = Counter((owner_ids.get(row.port_id), name) for row, name in hosts)
        # A row without an owner can belong to any member, so it claims no name from a row that has one.
        self.owned_host_name_rows = Counter((row.owner.pk, name) for row, name in hosts if row.owner is not None)

    def _synced_names(self, owner_ids, bound_ports):
        """Return the name of each row, and why a row has none, against the names that *bound_ports* reserves."""
        return synced_interface_names(
            self.ports,
            self.name_field,
            self.state.model,
            target_device_ids=owner_ids,
            reserved_name_port_ids_by_device=bound_ports,
        )

    def _admit_hidden_name_conflicts(self, owner_ids, names, rejected):
        """
        Give a name to each controller row that only a hidden interface refuses one, and return the port IDs.

        *names* and *rejected* change in place, so no text tells about the interface.
        """
        contested = {port_id for port_id, reason in rejected.items() if reason == HOST_NAME_COLLISION_REASON}
        if not contested:
            return frozenset()
        shown_ports = {
            owner_id: {
                name: port_ids
                for name, port_ids in bound.items()
                if self._is_viewable(self.names_by_owner[(owner_id, name)])
            }
            for owner_id, bound in self.bound_ports.items()
        }
        shown_names, shown_rejected = self._synced_names(owner_ids, shown_ports)
        hidden = frozenset(contested - shown_rejected.keys())
        for port_id in hidden:
            names[port_id] = shown_names[port_id]
            del rejected[port_id]
        return hidden

    def _syncable_name(self, row):
        """Return the name that LibreNMS reports for the row, or None when NetBox cannot store it."""
        return syncable_interface_name(row.port, self.name_field, self.state.model)

    # The interface that a row updates or creates

    def _resolve(self, row):
        """Set the interface of a row, its name outcome and type, and why a sync refuses it."""
        rejection = self.rejected_names.get(row.port_id)
        source_refusal = self._source_refusal(row, rejection)
        reported = row.port.get(self.name_field)
        row.label = reported if source_refusal else self._reported_name(row) or reported
        unmatched, known = None, True
        if row.matched_owner is not None:
            row.interface, unmatched, known = self._match(row)
        row.refusal = source_refusal or row.owner_refusal or self._rule_refusal(row)
        if row.refusal is None:
            row.refusal, row.refusal_hidden = unmatched, not known
        if row.refusal is None and row.port_id in self.hidden_name_port_ids:
            row.refusal, row.refusal_hidden = UNSAFE_MATCH_REASON, True
        if row.interface is None and not row.is_offered:
            return
        self._name_outcome(row, rejection)
        if row.decision is not None and self._rule_refusal(row) is None:
            created = row.interface is None
            row.type, row.kept_type = planned_interface_type(
                self.state.model() if created else row.interface, row.decision, created=created
            )

    @staticmethod
    def _rule_refusal(row):
        """Return why the interface rules rule out a sync of the row, or None."""
        return decision_reason(row.decision) if row.decision is not None else None

    def _source_refusal(self, row, rejection):
        """Return why the snapshot itself rules out a sync of the row."""
        if row.is_oob and row.port.get("_dedup_conflict"):
            return SHARED_LOM_REASON
        if rejection == PORT_ID_SOURCE_COLLISION_REASON or (row.is_oob and rejection == HOST_NAME_COLLISION_REASON):
            return rejection
        return DUPLICATE_PORT_ID_REASON if row.port_id not in self.unique_port_ids else None

    def _match(self, row):
        """
        Return the interface that stands for the port, why a sync may not write one, and whether the user may know why.

        An interface that the user may not view is not returned.
        """
        owner = row.matched_owner
        name = self._reported_name(row)
        holders = self.state.port_holders
        if row.port_id in holders:
            holder = holders[row.port_id]
            interface = (
                self.by_pk.get(holder[1]) if holder and holder[0] == self.state.model._meta.label_lower else None
            )
            viewable = row.port_id in self.state.shown_holder_ports
            if holder is None or interface is None or getattr(interface, self.state.owner_field) != owner.pk:
                if not viewable and name is None:
                    return None, self.rejected_names[row.port_id], True
                return None, UNSAFE_MATCH_REASON if holder is None else BOUND_ELSEWHERE_REASON, viewable
        else:
            if name is None:
                return None, self.rejected_names[row.port_id], True
            interface = self.names_by_owner.get((owner.pk, name))
            if interface is None:
                return None, None, True
            viewable = self._is_viewable(interface)
            if row.is_oob:
                # A controller row has no claim on a host interface by its name.
                return None, HOST_INTERFACE_NAME_REASON if viewable else self._unsafe_match_reason(row), viewable
            # A name that two host rows report does not say which port the interface is.
            if not name_match_may_be_port(interface, server=self.state.server_key, port_id=row.port_id):
                return None, self._unsafe_match_reason(row), viewable
            claims = self.host_name_rows if row.owner is None else self.owned_host_name_rows
            if claims[(owner.pk, name)] > 1:
                return None, DUPLICATE_NAME_REASON if viewable else UNSAFE_MATCH_REASON, viewable
        if interface.pk in self.state.changeable_ids:
            return interface, None, True
        return (interface, NO_CHANGE_PERMISSION_REASON, True) if viewable else (None, UNSAFE_MATCH_REASON, False)

    def _reported_name(self, row):
        """Return the name that the row wants: also one that another port holds."""
        return self.names.get(row.port_id) or (
            self._syncable_name(row)
            if self.rejected_names.get(row.port_id) == REPORTED_NAME_PORT_COLLISION_REASON
            else None
        )

    def _unsafe_match_reason(self, row):
        """Return why the interface with the reported name does not stand for the port."""
        if self._is_viewable(self._name_holder(row)):
            return self.name_owners[row.port_id].refusal
        return self.rejected_names.get(row.port_id, UNSAFE_MATCH_REASON)

    def _is_viewable(self, interface):
        return interface is not None and interface.pk in self.state.viewable_ids

    def _name_holder(self, row):
        """Return the interface that holds the rejected name of a row, or None."""
        name_owner = self.name_owners.get(row.port_id)
        return self.names_by_owner.get((row.matched_owner.pk, name_owner.name)) if name_owner is not None else None

    def _name_outcome(self, row, rejection):
        """Decide the name: a bound interface keeps its name while another interface holds the reported one."""
        wanted = self._reported_name(row)
        if row.interface is None:
            row.name = NameOutcome("create", wanted)
            return
        current = row.interface.name
        row.name = NameOutcome("keep", current)
        if wanted is None:
            row.name_refusal = rejection
        elif wanted != current:
            if (row.matched_owner.pk, wanted) in self.names_by_owner:
                reason = REPORTED_NAME_PORT_COLLISION_REASON
                shown = self._is_viewable(self.names_by_owner[(row.matched_owner.pk, wanted)])
                row.kept_name = KeptName(wanted, reason if rejection == reason else None, shown)
            else:
                row.name = NameOutcome("rename", wanted)

    # Relations

    def _relations(self, row):
        """
        Return the outcome, the shown target name and the refusal of each link that LibreNMS reports for a row.

        The last value names the relations without a proven target whose present link matches.
        """
        outcomes, names, refused, matched = {}, {}, {}, set()
        if row.is_oob or row.port_id not in self.unique_port_ids or self._syncable_name(row) is None:
            return outcomes, names, refused, frozenset()
        for relation, edges in self.relations.items():
            related = self.rows.get(edges.get(row.port_id))
            if (
                related is None
                or related.is_oob
                or related.port_id not in self.unique_port_ids
                or (relation == "lag" and self.state.model is not Interface)
            ):
                continue
            linked = getattr(row.interface, f"{relation}_id", None)
            target, is_namesake = self._relation_target(related, linked)
            related_name = (related.label or f"port {related.port_id}") if target is None else target.name
            names[relation] = related_name
            if target is None and self._is_match(linked, related):
                matched.add(relation)
            if target is None and not related.is_offered:
                if relation not in matched:
                    refused[relation] = f"{related_name}: {related.refusal}"
                continue
            link = RelationOutcome(
                port_id=related.port_id,
                target=target.pk if target is not None else None,
                is_namesake=is_namesake,
                **self._promotions(relation, row, related, target, related_name),
            )
            is_set = target is not None and linked == target.pk
            if is_set and not link.promotes_as_is and not link.promotes_as_synced:
                outcomes[relation] = link
            elif (reason := decision_reason(self._write_decision(related, target))) is not None:
                refused[relation] = f"{related_name}: {reason}"
            else:
                outcomes[relation] = link
        return outcomes, names, refused, frozenset(matched)

    def _write_decision(self, related, target):
        """Return the rule decision of the related port on the owner of the interface that stands for it."""
        owner = self.members[getattr(target, self.state.owner_field)] if target is not None else related.owner
        return self.state.rules.check_interface_write(related.port, platform_id=owner.platform_id)

    def _is_refused_on(self, related, interface):
        """Return whether a rule refuses the related port on the owner of *interface*."""
        return decision_reason(self._write_decision(related, interface)) is not None

    def _promotions(self, relation, row, related, target, related_name):
        """Return the promotion fields of one link."""
        if relation == "bridge" or self.state.model is not Interface:
            return {}
        if relation == "parent":
            return {
                "promotes_as_is": _needs_promotion(parent_child_needs_promotion, row.interface, None),
                "promotes_as_synced": _needs_promotion(parent_child_needs_promotion, row.interface, row.type),
                "promotion_refusal": promotion_conflict(row.decision, "virtual"),
            }
        reason = promotion_conflict(self._write_decision(related, target), "lag")
        if reason is None and target is not None and target.pk not in self.state.changeable_ids:
            reason = "you cannot change its type to lag"
        planned_type = related.type if related.is_offered else None
        return {
            "promotes_as_is": _needs_promotion(lag_aggregate_needs_promotion, target or related.interface, None),
            "promotes_as_synced": _needs_promotion(lag_aggregate_needs_promotion, related.interface, planned_type),
            "promotion_refusal": f"{related_name}: {reason}" if reason is not None else None,
        }

    def _relation_target(self, related, linked):
        """
        Return the interface that stands for the related port, when the user may view it, and whether it is a namesake.

        *linked* is the primary key of the interface that the present link names, or None.
        """
        interface, is_namesake = related.interface, False
        if related.owner is None and related.matched_owner is not None:
            interface = self._chassis_namesake(related)
        elif related.port_id not in self.state.port_holders:
            if related.port_id not in self.unambiguous_name_port_ids:
                # Another row reports the same name, so only a sync of the related row says which port the interface is.
                return None, False
            if interface is None and related.port_id not in self.choices.members:
                interface, is_namesake = self._chassis_namesake(related), True
                if interface is not None and interface.pk != linked and self._is_refused_on(related, interface):
                    interface = None
        return (interface, is_namesake) if self._is_viewable(interface) else (None, False)

    def _is_match(self, linked, related):
        """Return whether the page shows the present link to the interface *linked* as a match for the related port."""
        return linked in self.state.viewable_ids and linked_interface_matches(
            self.by_pk[linked],
            related.port,
            interface_name_field=self.name_field,
            server_key=self.state.server_key,
        )

    def _chassis_namesake(self, row):
        """Return the one interface of the chassis with the name of a row whose member is not known, or None."""
        if row.port_id not in self.unambiguous_name_port_ids:
            return None
        namesakes = self.by_name.get(row.port.get(self.name_field), ())
        if len(namesakes) != 1 or not name_match_may_be_port(
            namesakes[0], server=self.state.server_key, port_id=row.port_id
        ):
            return None
        return namesakes[0]

    # VLANs

    def _resolved_vlan(self, vid, choice, scope):
        """Resolve one VID once for all rows of one owner, which share most of their VIDs."""
        key = (id(scope), vid, choice)
        if key not in self.resolved_vlans:
            self.resolved_vlans[key] = _resolve_in_scope(vid, choice, scope)
        return self.resolved_vlans[key]

    # The plan

    def _row_plan(self, row):
        """Return the finished plan of one row."""
        # A row without a member shows its VLANs in the scope of the page object.
        scope = self.state.vlan_scopes.get(row.matched_owner.pk) if row.matched_owner is not None else None
        scope = scope or HIDDEN_VLAN_SCOPE
        vlans = port_vlans(row.port, self.choices.vlans.get(row.port_id, {}), scope, resolve=self._resolved_vlan)
        effects, relation_names, refused_relations, matched_relations = None, {}, {}, frozenset()
        if row.name is not None and row.decision is not None and self._rule_refusal(row) is None:
            outcomes, relation_names, refused_relations, matched_relations = self._relations(row)
            effects = self._effects(row, None if scope.incomplete else vlans, outcomes)
        holder = self._name_holder(row)
        return InterfaceRowPlan(
            port_id=row.port_id,
            label=row.label,
            operation=self._operation(row, effects) if row.is_offered else None,
            refusal=row.refusal,
            refusal_hidden=row.refusal_hidden,
            name_refusal=row.name_refusal,
            needs_member=row.decision is None and row.refusal == row.owner_refusal,
            owner=row.owner,
            owner_withheld=row.owner is not None and row.owner.pk not in self.state.visible_ids,
            port_id_shared=row.port_id not in self.unique_port_ids,
            is_oob=row.is_oob,
            decision=row.decision,
            interface=row.interface,
            effects=effects,
            reported_name=row.port.get(self.name_field),
            synced_name=self.names.get(row.port_id),
            kept_name=row.kept_name,
            kept_type=row.kept_type,
            name_rejection=self.rejected_names.get(row.port_id),
            name_owner=self.name_owners.get(row.port_id),
            name_holder_changeable=holder is not None and holder.pk in self.state.changeable_ids,
            vlan_groups=scope.groups,
            vlans=vlans,
            vlan_scope_incomplete=scope.incomplete,
            relation_names=relation_names,
            refused_relations=refused_relations,
            matched_relations=matched_relations,
        )

    def _effects(self, row, vlans, relations):
        """Return the values that a sync gives to the interface of a row; *vlans* is None when none is written."""
        port, model = row.port, self.state.model
        return InterfaceRowEffects(
            name=row.name,
            type=row.type,
            speed=convert_speed_to_kbps(port.get("ifSpeed")) if model is Interface else None,
            description=synced_description(port, model),
            mtu=coerce_interface_mtu(port.get("ifMtu")),
            enabled=interface_enabled_from_port(port),
            mac_address=syncable_mac_address(port.get("ifPhysAddress")),
            mode=vlans.mode if vlans is not None else None,
            vlans=vlans.digest() if vlans is not None else None,
            **{relation: relations.get(relation, NO_RELATION) for relation in RELATION_LABELS},
        )

    def _operation(self, row, effects):
        """Return the operation of a row that the page offers."""
        interface = row.interface
        target = None
        if interface is not None:
            bound = normalize_librenms_port_id(read_mapping(interface).own_id(self.state.server_key))
            target = InterfaceTarget(interface.pk, interface.name, bound)
        if row.kept_name is not None and not row.kept_name.holder_shown:
            # The page tells of no interface that keeps the name, so its token holds what the page tells.
            effects = replace(effects, name=NameOutcome("rename", row.kept_name.reported))
        return InterfaceRowSync(
            identity=InterfaceRowIdentity(row.port_id, OOB_INVENTORY_SOURCE if row.is_oob else MAIN_INVENTORY_SOURCE),
            choices=InterfaceRowOwner(row.owner._meta.label_lower, row.owner.pk),
            assumptions=InterfaceRowAssumptions(target),
            effects=effects,
        )


def plan_interface_rows(assessment, choices, state, *, name_field):
    """
    Plan every row of an assessment once, against one state and the choices of the user.

    Args:
        assessment (dict): The result of :func:`assess_interfaces`.
        choices (InterfaceChoices): The members and VLAN scopes that the user chose.
        state (InterfaceState): The NetBox facts.
        name_field (str): The port field that names an interface.

    Returns:
        dict[int, InterfaceRowPlan]: The plan of each row by its normalized LibreNMS port ID.

    """
    return _RowPlanner(assessment, choices, state, name_field).plan()
