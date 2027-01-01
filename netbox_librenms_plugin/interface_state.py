"""Load the NetBox state that one interface row plan reads (``assessment.interfaces.plan_interface_rows``)."""

from virtualization.models import VirtualMachine, VMInterface

from dcim.models import Device, Interface

from netbox_librenms_plugin.assessment.interfaces import InterfaceState
from netbox_librenms_plugin.interface_relationships import with_validated_relations
from netbox_librenms_plugin.server_mappings import (
    MappingRole,
    identity_q,
    port_holders,
    prefetch_mappings,
    read_mappings,
)
from netbox_librenms_plugin.sync_view_scope import visible_to

_RELATIONS = {Interface: ("lag", "parent", "bridge"), VMInterface: ("parent", "bridge")}


def shown_foreign_ports(holders, own_interfaces, user, server_key):
    """
    Return the ports of *holders* that no single interface of *own_interfaces* holds, when the user may view each holder.

    The owner of each holder must be viewable too. Without such a port no query runs.
    """
    foreign = {port_id for port_id, holder in holders.items() if holder is None or holder not in own_interfaces}
    if not foreign:
        return frozenset()
    hidden = set()
    for model, owner in ((Interface, Device), (VMInterface, VirtualMachine)):
        owner_field = "device" if owner is Device else "virtual_machine"
        viewable = visible_to(model.objects.all(), user).filter(
            **{f"{owner_field}__in": visible_to(owner.objects.all(), user)}
        )
        held = model.objects.filter(
            identity_q(model, server=server_key, identities=sorted(foreign), roles=(MappingRole.OWN, MappingRole.OOB))
        )
        for record in read_mappings(held.exclude(pk__in=viewable.values("pk")), fields=("pk",)):
            hidden |= {record.mapping.own_id(server_key), record.mapping.oob_id(server_key)}
    return frozenset(foreign - hidden)


def load_interface_state(subject, *, members, visible_ids, user, server_key, ports, rules, vlan_scopes, compared=False):
    """
    Return the state of every interface of *members*, in a number of queries that does not depend on the rows.

    Args:
        subject (Device | VirtualMachine): The page object.
        members (Iterable): Every owner of the subject: the chassis members, or the subject alone.
        visible_ids (Iterable[int]): The pks of the members whose interfaces the user may see or write.
        user: The user whose view and change scopes apply.
        server_key (str): The LibreNMS server of the snapshot.
        ports (list[dict]): The rows of the snapshot.
        rules (InterfaceRuleMatcher): The interface rules of the request.
        vlan_scopes (dict[int, VLANScope]): The VLAN scope by owner pk.
        compared (bool): Whether the caller compares every row with its interface, as the tab does.

    Returns:
        InterfaceState: The state.

    """
    members = tuple(members)
    model = VMInterface if isinstance(subject, VirtualMachine) else Interface
    owner = "virtual_machine" if model is VMInterface else "device"
    queryset = model.objects.filter(**{f"{owner}_id__in": [member.pk for member in members]})
    relations = _RELATIONS[model]
    loaded = with_validated_relations(queryset)
    if model is Interface:
        # A planned type change asks each interface whether it has LAG members.
        loaded = loaded.prefetch_related("member_interfaces")
    if compared:
        loaded = loaded.prefetch_related("tagged_vlans__group", "mac_addresses")
    interfaces = list(loaded)
    related = [target for interface in interfaces for name in relations if (target := getattr(interface, name))]
    prefetch_mappings([*interfaces, *related])
    holders = port_holders([port.get("port_id") for port in ports], server=server_key)
    scoped = queryset.filter(**{f"{owner}_id__in": list(visible_ids)})
    viewable_ids = frozenset(visible_to(scoped, user).values_list("pk", flat=True))
    own_interfaces = {(model._meta.label_lower, interface.pk) for interface in interfaces}
    shown_own_ports = {
        port for port, holder in holders.items() if holder in own_interfaces and holder[1] in viewable_ids
    }
    return InterfaceState(
        subject=subject,
        model=model,
        server_key=server_key,
        members=members,
        visible_ids=frozenset(visible_ids),
        interfaces=tuple(interfaces),
        viewable_ids=viewable_ids,
        changeable_ids=frozenset(scoped.restrict(user, "change").values_list("pk", flat=True)),
        port_holders=holders,
        shown_holder_ports=shown_foreign_ports(holders, own_interfaces, user, server_key) | shown_own_ports,
        rules=rules,
        vlan_scopes=vlan_scopes,
    )
