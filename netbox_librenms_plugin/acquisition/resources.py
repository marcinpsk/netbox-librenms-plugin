"""What each resource requests from LibreNMS, and which of its responses each scope needs."""

from dataclasses import dataclass, replace
from time import monotonic

from dcim.models import Device, Interface
from django.db.models import Q

from netbox_librenms_plugin.acquisition import responses
from netbox_librenms_plugin.acquisition.registry import Resource
from netbox_librenms_plugin.acquisition.snapshot import MappingState, Outcome
from netbox_librenms_plugin.cable_scope import cable_port_owner_ids, resolve_remote_device
from netbox_librenms_plugin.librenms_ids import coerce_librenms_id
from netbox_librenms_plugin.inventory_identity import select_vc_parent_index
from netbox_librenms_plugin.serial_utils import (
    SerialSensorProjection,
    get_serial_sensor_type_patterns,
    project_serial_sensors,
)
from netbox_librenms_plugin.server_mappings import MappingRole, identity_q, prefetch_mappings, read_mapping
from netbox_librenms_plugin.server_selection import chassis_sync_devices

REMOTE_ALIAS_FETCH_BUDGET_SECONDS = 15.0
NEIGHBOUR_PORTS_PREFIX = "neighbour_ports:"
NEIGHBOUR_BUDGET_EXHAUSTED_REASON = f"The {REMOTE_ALIAS_FETCH_BUDGET_SECONDS:g} s neighbour request budget was spent."


@dataclass(frozen=True)
class Blocker:
    """One source that a scope cannot use, and the notice that names it."""

    path: str
    message: str

    @classmethod
    def of(cls, record):
        """Return the blocker of a response that was not obtained."""
        return cls(record.request.path, f"{record.request.path} was not obtained ({record.reason})")


# The one blocker that a refresh cannot repair.
OOB_LINK_BLOCKER = Blocker("oob", "the linked OOB controller has no valid LibreNMS id")


@dataclass(frozen=True)
class CableSourceState:
    """Cable scopes and the serial projection used to decide their readiness."""

    scopes: dict
    serial: SerialSensorProjection | None = None

    @property
    def blocked_scopes(self):
        return {scope: blockers for scope, blockers in self.scopes.items() if blockers}


def neighbor_scope_key(scope, device_id):
    """Return the scope of rows that need one neighbour's ports."""
    return f"{scope}:neighbour:{device_id}"


def port_vrf_id(port):
    """Return the LibreNMS VRF id a port row names, or None; LibreNMS reports 0 for no VRF."""
    return coerce_librenms_id(port.get("ifVrf"))


def device_os(device_record):
    """Return the LibreNMS OS that a device record names, stripped, or "" when it names none."""
    os_name = device_record.get("os")
    return os_name.strip() if isinstance(os_name, str) else ""


def _vlans(fetch, librenms_id):
    return {"vlans": fetch(responses.vlans(librenms_id))}


def _ip_addresses(fetch, librenms_id):
    parts = {
        "addresses": fetch(responses.ip_addresses(librenms_id)),
        "ports": fetch(responses.ports(librenms_id, with_vlans=False)),
        "device": fetch(responses.device(librenms_id)),
    }
    vrfs = responses.vrfs(librenms_id)
    ports = parts["ports"]
    if not ports.obtained:
        parts["vrfs"] = fetch.skip(vrfs, Outcome.NOT_REQUESTED, "The ports were not obtained.")
    elif any(port_vrf_id(port) is not None for port in ports.value):
        parts["vrfs"] = fetch(vrfs)
    else:
        parts["vrfs"] = fetch.skip(vrfs, Outcome.NOT_APPLICABLE, "No port names a VRF.")
    return parts


def _interfaces(fetch, librenms_id):
    return {
        "ports": fetch(responses.ports(librenms_id, with_vlans=True)),
        "port_stack": fetch(responses.port_stack(librenms_id)),
        "device": fetch(responses.device(librenms_id)),
    }


def _oob_interfaces(fetch, librenms_id):
    return {"ports": fetch(responses.ports(librenms_id, with_vlans=True))}


def _displaced_owner_ids(server_key, source_ids, resolved_devices):
    """Return source identities for endpoints in the refresh scope and the cables they can replace."""
    sources = Device.objects.filter(
        identity_q(Device, server=server_key, identities=source_ids, roles=(MappingRole.OWN, MappingRole.OOB))
        | Q(pk__in=[device.pk for device in resolved_devices])
    )
    scope = Q(pk__in=sources.values("pk")) | Q(
        virtual_chassis_id__in=sources.exclude(virtual_chassis_id=None).values("virtual_chassis_id")
    )
    return cable_port_owner_ids(
        *Interface.objects.filter(device__in=Device.objects.filter(scope)), server_key=server_key
    )


def fetch_cable_ports(fetch, owner_ids):
    """Acquire each owner's ports once under the shared neighbour budget."""
    parts = {}
    for owner_id in dict.fromkeys(owner_ids):
        endpoint = responses.ports(owner_id, with_vlans=False)
        if endpoint.request.key in fetch.responses:
            record = fetch.responses[endpoint.request.key]
        else:
            if fetch.neighbour_deadline is None:
                fetch.neighbour_deadline = monotonic() + REMOTE_ALIAS_FETCH_BUDGET_SECONDS
            remaining = fetch.neighbour_deadline - monotonic()
            if remaining <= 0:
                record = fetch.skip(endpoint, Outcome.FAILED, NEIGHBOUR_BUDGET_EXHAUSTED_REASON)
            else:
                record = fetch(endpoint, timeout=remaining)
        parts[f"{NEIGHBOUR_PORTS_PREFIX}{owner_id}"] = record
    return parts


def _modules(fetch, librenms_id, *, inventory_probes=False):
    parts = {
        "inventory": fetch(responses.inventory(librenms_id)),
        "ports": fetch(responses.ports(librenms_id, with_vlans=False)),
        "transceivers": fetch(responses.transceivers(librenms_id)),
    }
    if inventory_probes:
        root = fetch(responses.inventory_filtered(librenms_id, 0))
        parts["inventory_root"] = root
        roots = responses.effective_inventory(
            root, parts["inventory"], params=root.request.params, http_status=root.http_status
        )
        parent = select_vc_parent_index(roots.value) if roots.outcome is Outcome.OBTAINED else None
        children = responses.inventory_filtered(librenms_id, parent)
        if roots.outcome is not Outcome.OBTAINED:
            parts["inventory_children"] = fetch.skip(
                children, Outcome.NOT_REQUESTED, "The effective root was not obtained."
            )
        elif parent is None:
            parts["inventory_children"] = fetch.skip(children, Outcome.NOT_APPLICABLE, "No root holds VC members.")
        else:
            parts["inventory_children"] = fetch(children)
    return parts


def _oob_modules(fetch, librenms_id):
    return {"inventory": fetch(responses.inventory(librenms_id))}


def _cable_parts(fetch, librenms_id):
    parts = {
        "links": fetch(responses.links(librenms_id)),
        "ports": fetch(responses.ports(librenms_id, with_vlans=False)),
    }
    links = parts["links"]
    if not links.obtained:
        return parts
    neighbours = dict.fromkeys(
        neighbour_id
        for link in links.value
        if (neighbour_id := coerce_librenms_id(link.get("remote_device_id"))) is not None
    )
    resolved_devices = []
    resolved_links = [dict(link) for link in links.value]
    identities = {}
    for link in resolved_links:
        identity = (coerce_librenms_id(link.get("remote_device_id")), link.get("remote_hostname"))
        identities.setdefault(identity, []).append(link)
    hostname_devices = []
    for (device_id, hostname), device_links in identities.items():
        device, found, _error = resolve_remote_device(device_id, hostname, server_key=fetch.server_key)
        if found:
            resolved_devices.append(device)
            if device_id is None:
                hostname_devices.append((device, device_links))
    # One member load serves every chassis of the host-name neighbours.
    sync_by_chassis = chassis_sync_devices([device for device, _links in hostname_devices], server_key=fetch.server_key)
    hostname_owners = [
        (sync_by_chassis.get(device.virtual_chassis_id) or device, device_links)
        for device, device_links in hostname_devices
    ]
    prefetch_mappings(owner for owner, _links in hostname_owners)
    for owner, device_links in hostname_owners:
        neighbour_id = read_mapping(owner).own_id(fetch.server_key)
        if neighbour_id is not None:
            neighbours[neighbour_id] = None
            for link in device_links:
                link["resolved_remote_device_id"] = neighbour_id
    parts["links"] = fetch.responses[links.request.key] = replace(links, value=resolved_links)
    neighbours.update(
        dict.fromkeys(_displaced_owner_ids(fetch.server_key, (librenms_id, *neighbours), resolved_devices))
    )
    parts.update(fetch_cable_ports(fetch, neighbours))
    return parts


def _cables(fetch, librenms_id, *, include_serial=False):
    parts = _cable_parts(fetch, librenms_id)
    endpoint = responses.sensors(librenms_id)
    parts["sensors"] = (
        fetch(endpoint)
        if include_serial
        else fetch.skip(endpoint, Outcome.NOT_REQUESTED, "Serial sensors were not requested.")
    )
    return parts


ACQUIRERS = {
    Resource.MODULES: _modules,
    Resource.INTERFACES: _interfaces,
    Resource.CABLES: _cables,
    Resource.IP_ADDRESSES: _ip_addresses,
    Resource.VLANS: _vlans,
}

# The parts acquired from the owner's out-of-band controller, for a resource that shows its rows.
OOB_ACQUIRERS = {
    Resource.MODULES: _oob_modules,
    Resource.INTERFACES: _oob_interfaces,
    Resource.CABLES: _cable_parts,
}


def oob_link_invalid(snapshot, resource):
    """Return whether the resource's owner links an OOB controller with no valid id, which a refresh cannot repair."""
    oob = snapshot.resources[resource].oob
    return oob is not None and oob.state is MappingState.INVALID


def _blockers(snapshot, resource, parts, role=MappingRole.OWN):
    """Return a blocker for each part that was not obtained; a part that is not applicable blocks nothing."""
    if role is MappingRole.OOB and oob_link_invalid(snapshot, resource):
        return (OOB_LINK_BLOCKER,)
    return tuple(
        Blocker.of(record)
        for record in (snapshot.record(resource, part, role) for part in parts)
        if record.outcome not in (Outcome.OBTAINED, Outcome.NOT_APPLICABLE)
    )


def _ip_address_scopes(snapshot):
    return {"addresses": _blockers(snapshot, Resource.IP_ADDRESSES, ("addresses", "ports", "device", "vrfs"))}


def _vlan_scopes(snapshot):
    return {"vlans": _blockers(snapshot, Resource.VLANS, ("vlans",))}


def _module_scopes(snapshot):
    resource = Resource.MODULES
    host = _blockers(snapshot, resource, ("inventory", "ports", "transceivers"))
    scopes = {"host": host}
    if snapshot.resources[resource].oob is not None:
        scopes["oob"] = host + _blockers(snapshot, resource, ("inventory",), MappingRole.OOB)
    return scopes


def _interface_scopes(snapshot):
    resource = Resource.INTERFACES
    host = _blockers(snapshot, resource, ("ports", "port_stack"))
    port_stack = snapshot.record(resource, "port_stack")
    if port_stack.obtained and port_stack.value:
        # The OS scopes the name rules that classify the pairs.
        device = snapshot.record(resource, "device")
        if not device.obtained:
            host += (Blocker.of(device),)
        elif not device_os(device.value):
            path = device.request.path
            host += (Blocker(path, f"{path} names no device OS, which the port_stack pairs need"),)
    scopes = {"host": host}
    if snapshot.resources[resource].oob is not None:
        # The OOB rows are compared with the host rows, so they need the host scope too.
        scopes["oob"] = _blockers(snapshot, resource, ("ports",), MappingRole.OOB) or host
    return scopes


def cable_port_source_ids(snapshot):
    """Return identities whose port tables the snapshot obtained."""
    identities = set()
    source = snapshot.resources[Resource.CABLES]
    for mapping in (source.host, source.oob):
        if mapping is None:
            continue
        for part, key in mapping.parts:
            if not snapshot.responses[key].obtained:
                continue
            if part == "ports" and mapping.librenms_id is not None:
                identities.add(mapping.librenms_id)
            elif part.startswith(NEIGHBOUR_PORTS_PREFIX):
                identities.add(int(part.removeprefix(NEIGHBOUR_PORTS_PREFIX)))
    return identities


def cable_source_state(snapshot):
    """Compute cable scope blockers and project serial sensors once."""
    resource = Resource.CABLES
    source = snapshot.resources[resource]
    scopes = {}
    for name, mapping in (("host", source.host), ("oob", source.oob)):
        if mapping is None:
            continue
        scopes[name] = _blockers(snapshot, resource, ("links", "ports"), mapping.role)
        for part, _key in mapping.parts:
            if part.startswith(NEIGHBOUR_PORTS_PREFIX):
                neighbour_id = part.removeprefix(NEIGHBOUR_PORTS_PREFIX)
                scopes[neighbor_scope_key(name, neighbour_id)] = scopes[name] + _blockers(
                    snapshot, resource, (part,), mapping.role
                )
    sensors = snapshot.record(resource, "sensors") if source.host is not None else None
    projection = None
    if sensors is not None and sensors.outcome not in (Outcome.NOT_APPLICABLE, Outcome.NOT_REQUESTED):
        serial = _blockers(snapshot, resource, ("sensors",))
        if sensors.obtained:
            projection = project_serial_sensors(sensors.value, get_serial_sensor_type_patterns())
            if not projection.ready:
                path = sensors.request.path
                serial = (Blocker(path, f"{path} was not usable ({projection.reason})"),)
        scopes["serial"] = serial
    return CableSourceState(scopes, projection)


def _cable_scopes(snapshot):
    return cable_source_state(snapshot).scopes


# Resource -> a function that returns each scope with its blockers; a scope without blockers is ready.
SCOPES = {
    Resource.MODULES: _module_scopes,
    Resource.INTERFACES: _interface_scopes,
    Resource.CABLES: _cable_scopes,
    Resource.IP_ADDRESSES: _ip_address_scopes,
    Resource.VLANS: _vlan_scopes,
}


def blocked_scopes(snapshot, resource):
    """Return each blocked scope of a resource with the blockers that name its failed sources."""
    return {scope: blockers for scope, blockers in SCOPES[resource](snapshot).items() if blockers}


def is_ready(snapshot, resource):
    """Return whether at least one scope of the resource can be used."""
    return any(not blockers for blockers in SCOPES[resource](snapshot).values())
