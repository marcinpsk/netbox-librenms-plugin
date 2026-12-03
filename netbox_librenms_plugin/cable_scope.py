"""Database resolution and port owners shared by cable acquisition and writes."""

from collections import defaultdict

from dcim.models import CableTermination, Device, Interface
from django.contrib.contenttypes.models import ContentType

from netbox_librenms_plugin.breakout_cables import is_channel
from netbox_librenms_plugin.librenms_ids import coerce_librenms_id
from netbox_librenms_plugin.server_mappings import MappingRole, identity_q, read_mapping
from netbox_librenms_plugin.server_selection import get_librenms_sync_device


def remote_name_candidates(hostname):
    """Return the trimmed full name and its short-name fallback."""
    if not isinstance(hostname, str) or not (hostname := hostname.strip()):
        return ()
    return hostname, hostname.split(".")[0]


def controller_link_ids(devices, server_key):
    """Map each device pk to the OOB and stored host IDs of the device or of a member of its chassis."""
    devices = list(devices)
    chassis_ids = {device.virtual_chassis_id for device in devices if device.virtual_chassis_id is not None}
    members = defaultdict(list)
    for member in Device.objects.filter(virtual_chassis_id__in=chassis_ids).only(
        "pk", "virtual_chassis_id", "custom_field_data"
    ):
        members[member.virtual_chassis_id].append(member)
    link_ids = {}
    for device in devices:
        entries = (
            read_mapping(holder).server(server_key) for holder in members.get(device.virtual_chassis_id, [device])
        )
        link_ids[device.pk] = {
            link_id
            for entry in entries
            if entry is not None
            for link_id in (entry.oob_id, entry.raw_own_id)
            if link_id is not None
        }
    return link_ids


def _matches(kind, value, server_key, catalog):
    if catalog is not None:
        by_name, by_id = catalog[0], catalog[1]
        return by_id.get(value, []) if kind == "id" else by_name.get(value.lower(), [])
    if kind == "id":
        id_q = identity_q(Device, server=server_key, identities=(value,), roles=(MappingRole.OWN,))
        return list(Device.objects.filter(id_q).order_by("pk")[:2])
    return list(Device.objects.filter(name__iexact=value).order_by("pk"))


def _pick(matches, ambiguous, queryset, catalog):
    """Return the resolution of one lookup, or None when the lookup matched no device."""
    if not matches:
        return None
    if len(matches) > 1:
        return None, False, ambiguous
    device = matches[0]
    if catalog is not None and device.pk not in catalog[2]:
        return None, False, None
    if queryset is not None and not queryset.filter(pk=device.pk).exists():
        return None, False, None
    return device, True, None


def resolve_remote_device(remote_device_id, hostname, *, server_key, queryset=None, catalog=None):
    """
    Resolve an id, full name or short name; a hidden or ambiguous match stops resolution.

    *catalog* is ``(by_name, by_id, visible_ids, controller_link_ids)``, preloaded for a page of rows.
    """
    remote_device_id = coerce_librenms_id(remote_device_id)
    if remote_device_id is not None:
        id_matches = _matches("id", remote_device_id, server_key, catalog)
        ambiguous_id = f"Multiple devices found with the same LibreNMS ID: {remote_device_id}."
        if (result := _pick(id_matches, ambiguous_id, queryset, catalog)) is not None:
            return result
    name_matches = [_matches("name", name, server_key, catalog) for name in remote_name_candidates(hostname)]
    if remote_device_id is not None:
        named = [device for matches in name_matches for device in matches]
        link_ids = catalog[3] if catalog is not None else controller_link_ids(named, server_key)
        # A name that the remote controller's host or chassis carries names no neighbour.
        if any(remote_device_id in link_ids[device.pk] for device in named):
            return None, False, None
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
    for owner in Device.objects.filter(pk__in=owner_ids).order_by("pk"):
        source_owner = get_librenms_sync_device(owner, server_key=server_key) or owner
        for candidate in (owner, source_owner):
            mapping = read_mapping(candidate)
            identities.update(
                device_id
                for device_id in (mapping.own_id(server_key), mapping.oob_id(server_key))
                if device_id is not None
            )
    return tuple(sorted(identities))
