"""Load the NetBox state that one interface row plan reads (``assessment.interfaces.plan_interface_rows``)."""

from virtualization.models import VirtualMachine, VMInterface

from dcim.models import Interface

from netbox_librenms_plugin.assessment.interfaces import InterfaceState
from netbox_librenms_plugin.server_mappings import port_holders, prefetch_mappings
from netbox_librenms_plugin.sync_view_scope import visible_to

_RELATIONS = {Interface: ("lag", "parent", "bridge"), VMInterface: ("parent", "bridge")}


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
    loaded = queryset.select_related(owner, "untagged_vlan", *relations)
    if model is Interface:
        # A planned type change asks each interface whether it has LAG members.
        loaded = loaded.prefetch_related("member_interfaces")
    if compared:
        loaded = loaded.prefetch_related("tagged_vlans__group", "mac_addresses")
    interfaces = list(loaded)
    related = [target for interface in interfaces for name in relations if (target := getattr(interface, name))]
    prefetch_mappings([*interfaces, *related])
    scoped = queryset.filter(**{f"{owner}_id__in": list(visible_ids)})
    return InterfaceState(
        subject=subject,
        model=model,
        server_key=server_key,
        members=members,
        visible_ids=frozenset(visible_ids),
        interfaces=tuple(interfaces),
        viewable_ids=frozenset(visible_to(scoped, user).values_list("pk", flat=True)),
        changeable_ids=frozenset(scoped.restrict(user, "change").values_list("pk", flat=True)),
        port_holders=port_holders([port.get("port_id") for port in ports], server=server_key),
        rules=rules,
        vlan_scopes=vlan_scopes,
    )
