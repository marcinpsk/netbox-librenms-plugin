"""Database resolution and port owners shared by cable acquisition and writes."""

from dcim.models import CableTermination, Device, Interface
from django.contrib.contenttypes.models import ContentType
from virtualization.models import VirtualMachine

from netbox_librenms_plugin.breakout_cables import is_channel
from netbox_librenms_plugin.librenms_ids import coerce_librenms_id
from netbox_librenms_plugin.mapping_owner import chassis_ownerships
from netbox_librenms_plugin.server_mappings import (
    MappingRole,
    identity_q,
    port_holders,
    prefetch_mappings,
    read_mapping,
    read_mappings,
)


def remote_name_candidates(hostname):
    """Return the trimmed full name and its short-name fallback."""
    if not isinstance(hostname, str) or not (hostname := hostname.strip()):
        return ()
    return hostname, hostname.split(".")[0]


def hostless_link_ids(remote_ids, server_key):
    """Return the IDs in *remote_ids* that a Device or VM stores for its OOB controller, or keeps after its merge."""
    remote_ids = {remote_id for remote_id in remote_ids if remote_id is not None}
    if not remote_ids:
        return set()
    hostless_ids = set()
    for model in (Device, VirtualMachine):
        holders = model.objects.filter(
            identity_q(model, server=server_key, identities=remote_ids, roles=(MappingRole.OWN, MappingRole.OOB))
        )
        for record in read_mappings(holders, fields=()):
            hostless_ids.add(record.mapping.oob_id(server_key))
            if record.mapping.merged(server_key):
                hostless_ids.add(record.mapping.own_id(server_key))
    return hostless_ids & remote_ids


def _matches(kind, value, server_key, catalog):
    if catalog is not None:
        by_name, by_id = catalog[0], catalog[1]
        return by_id.get(value, []) if kind == "id" else by_name.get(value.lower(), [])
    if kind == "id":
        id_q = identity_q(Device, server=server_key, identities=(value,), roles=(MappingRole.OWN,))
        devices = prefetch_mappings(Device.objects.filter(id_q).order_by("pk"))
        return [device for device in devices if read_mapping(device).host_id(server_key) is not None][:2]
    return list(Device.objects.filter(name__iexact=value).order_by("pk"))


def _pick(matches, ambiguous, queryset, catalog):
    """Return the resolution of one lookup, or None when the lookup matched no device."""
    if not matches:
        return None
    visible = {device.pk for device in matches}
    if catalog is not None:
        visible &= catalog[2]
    if queryset is not None:
        visible = set(queryset.filter(pk__in=visible).values_list("pk", flat=True))
    if len(matches) > 1:
        # The text tells that the devices exist, so only a viewer who may see two of them gets it.
        return None, False, ambiguous if len(visible) > 1 else None
    return (matches[0], True, None) if visible else (None, False, None)


def bound_port_owner_ids(port_ids, server_key):
    """
    Map each bound LibreNMS port ID to the device that owns its one bound Interface, for attribution only.

    A port bound to a VMInterface, or held twice, maps to None. An unbound port is absent.
    """
    holders = port_holders(port_ids, server=server_key)
    interface_owner_ids = dict(
        Interface.objects.filter(
            pk__in=[holder[1] for holder in holders.values() if holder is not None and holder[0] == "dcim.interface"]
        ).values_list("pk", "device_id")
    )
    return {
        port_id: interface_owner_ids.get(holder[1]) if holder is not None and holder[0] == "dcim.interface" else None
        for port_id, holder in holders.items()
    }


def resolve_remote_device(remote_device_id, hostname, *, server_key, queryset=None, catalog=None):
    """
    Resolve an id, full name or short name; a hidden or ambiguous match stops resolution.

    *catalog* is ``(by_name, by_id, visible_ids, hostless_link_ids)``, preloaded for a page of rows.
    """
    remote_device_id = coerce_librenms_id(remote_device_id)
    if remote_device_id is not None:
        id_matches = _matches("id", remote_device_id, server_key, catalog)
        ambiguous_id = f"Multiple devices found with the same LibreNMS ID: {remote_device_id}."
        if (result := _pick(id_matches, ambiguous_id, queryset, catalog)) is not None:
            return result
        link_ids = catalog[3] if catalog is not None else hostless_link_ids((remote_device_id,), server_key)
        # The name beside such an ID names no neighbour: it can be the name of the host, of the merged device or of any device.
        if remote_device_id in link_ids:
            return None, False, None
    name_matches = [_matches("name", name, server_key, catalog) for name in remote_name_candidates(hostname)]
    for matches in name_matches:
        if result := _pick(matches, f"Multiple devices found with the same name: {hostname}.", queryset, catalog):
            return result
    return None, False, None


def displaced_interfaces(*terminations):
    """Return interfaces a replacement detaches, keyed by model and id with their owner ids."""
    cable_ids = {term.cable_id for term in terminations if term.cable_id is not None and not is_channel(term)}
    if not cable_ids:
        return {}
    endpoints = {(type(term), term.pk) for term in terminations}
    far_ids = CableTermination.objects.filter(
        cable_id__in=cable_ids, termination_type=ContentType.objects.get_for_model(Interface)
    ).values_list("termination_id", flat=True)
    return {
        (Interface, pk): device_id
        for pk, device_id in Interface.objects.filter(pk__in=far_ids).values_list("pk", "device_id")
        if (Interface, pk) not in endpoints
    }


def cable_rule_interfaces(*terminations):
    """Return the interfaces a cable write can attach or detach before it takes locks."""
    interfaces = {term.pk: term for term in terminations if isinstance(term, Interface)}
    interfaces.update(
        (interface.pk, interface)
        for interface in Interface.objects.filter(pk__in=[pk for _model, pk in displaced_interfaces(*terminations)])
    )
    return tuple(interfaces.values())


def cable_port_owner_ids(*terminations, server_key):
    """Return each host, chassis or controller identity whose ports a cable write can need."""
    owner_ids = {interface.device_id for interface in cable_rule_interfaces(*terminations)}
    identities = set()
    owners = prefetch_mappings(Device.objects.filter(pk__in=owner_ids).order_by("pk"))
    # One member load serves every chassis of the owners.
    ownerships = chassis_ownerships(owners)
    for owner in owners:
        # A chassis with no mapping owner adds only the identities of the device itself.
        chassis_owner = ownerships[owner.virtual_chassis_id].owner if owner.virtual_chassis_id is not None else None
        for candidate in (owner, chassis_owner):
            if candidate is None:
                continue
            mapping = read_mapping(candidate)
            identities.update(
                device_id
                for device_id in (mapping.own_id(server_key), mapping.oob_id(server_key))
                if device_id is not None
            )
    return tuple(sorted(identities))
