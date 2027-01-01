"""Assess raw module sources without HTTP, shared cache or writes."""

from dcim.models import Device

from netbox_librenms_plugin.acquisition.registry import Resource
from netbox_librenms_plugin.acquisition.resources import blocked_scopes
from netbox_librenms_plugin.acquisition.snapshot import Outcome
from netbox_librenms_plugin.constants import MAIN_INVENTORY_SOURCE, OOB_INVENTORY_SOURCE, is_librenms_placeholder
from netbox_librenms_plugin.inventory_identity import inventory_parents
from netbox_librenms_plugin.inventory_tree import (
    TRANSCEIVER_API_ROW_KEY,
    entity_index,
    entity_number,
    repair_dangling_parents,
)
from netbox_librenms_plugin.librenms_ids import normalize_librenms_port_id
from netbox_librenms_plugin.serial_identity import (
    Comparison,
    SerialContext,
    compare,
    display,
    group,
    is_identity,
    is_serial_value,
)
from netbox_librenms_plugin.server_mappings import MappingRole
from netbox_librenms_plugin.utils import librenms_text

_SKIP_TRANSCEIVER_TYPES = {"Port Container", "Port", ""}
TRANSCEIVER_API_MATCH = "_transceiver_api_match"


def _normalize_inventory_indices(rows):
    """Normalize validated ENTITY-MIB indices on assessment's copies of source rows."""
    for item in rows:
        for field in ("entPhysicalIndex", "entPhysicalContainedIn"):
            value = item.get(field)
            if isinstance(value, str):
                item[field] = int(value)


def assess(snapshot, *, subject, serial_context: SerialContext):
    """
    Return the assessed inventory and its blocked scopes for the synchronization subject.

    The transceiver merge compares serials under *serial_context*, the chassis context of the page's
    inventory policy, so each read decides under the current rules and DeviceType.
    """
    resource = Resource.MODULES
    blocked = blocked_scopes(snapshot, resource)
    if "host" in blocked:
        return {"inventory": [], "blocked": blocked}
    # A deleted source owner makes the snapshot unusable; the readers refuse it.
    Device.objects.get(pk=snapshot.resources[resource].owner.pk)
    inventory = snapshot.value(resource, "inventory")
    _normalize_inventory_indices(inventory)
    repair_dangling_parents(inventory)
    ports = snapshot.value(resource, "ports")
    transceivers = snapshot.record(resource, "transceivers")
    _merge_transceiver_data(
        inventory,
        snapshot.value(resource, "transceivers") if transceivers.outcome is not Outcome.NOT_APPLICABLE else [],
        ports,
        serial_context=serial_context,
    )
    for item in inventory:
        item["_source"] = MAIN_INVENTORY_SOURCE
    _enrich_inventory_port_identity(inventory, ports)
    if snapshot.resources[resource].oob is not None and "oob" not in blocked:
        oob = snapshot.value(resource, "inventory", MappingRole.OOB)
        _normalize_inventory_indices(oob)
        # The offset clears every host index and every host parent index, so no parent lookup crosses the sources.
        maximum = max(
            (
                value
                for item in inventory
                for value in (item.get("entPhysicalIndex"), item.get("entPhysicalContainedIn"))
                if value is not None
            ),
            default=0,
        )
        offset = ((maximum // 1000) + 1) * 1000
        repair_dangling_parents(oob)
        for item in oob:
            item["_source"] = OOB_INVENTORY_SOURCE
            if item.get("entPhysicalIndex") is not None:
                item["entPhysicalIndex"] += offset
            if (parent := entity_index(item.get("entPhysicalContainedIn"))) is not None:
                item["entPhysicalContainedIn"] = parent + offset
        inventory.extend(oob)
    for item in inventory:
        for field in ("entPhysicalName", "entPhysicalModelName"):
            value = item.get(field)
            if value is not None and not isinstance(value, str):
                item[field] = librenms_text(value)
    return {"inventory": inventory, "blocked": blocked}


def clean_librenms_value(value) -> str:
    """Return trimmed text with LibreNMS placeholders removed."""
    text = librenms_text(value)
    return "" if is_librenms_placeholder(text) else text


def _serials_not_one_part(item: dict, transceiver: dict, context: SerialContext) -> bool:
    """Return whether an entity and a transceiver both report a serial and the serials do not prove one part."""
    entity_serial, optic_serial = item.get("entPhysicalSerialNum"), transceiver.get("serial")
    # Equal text of a serial without an identity proves no part, so only the SAME identity keeps the merge.
    return (
        bool(display(entity_serial))
        and bool(display(optic_serial))
        and compare(entity_serial, optic_serial, context) is not Comparison.SAME
    )


# ENTITY-MIB classes of hardware that never holds a port or an optic.
_NO_PORT_HOLDER_CLASSES = frozenset({"cpu", "fan", "powerSupply", "sensor"})
# ENTITY-MIB classes of hardware that is never an optic; a port, module, container or other entity can be.
_NON_OPTIC_CLASSES = _NO_PORT_HOLDER_CLASSES | {"backplane", "chassis", "stack"}


def _never_an_optic(item: dict) -> bool:
    """Return whether an entity is never a transceiver: its class names other hardware, or its serial is a bool."""
    # A serial field that holds no serial (a JSON bool) proves no part, so the entity takes no optic data.
    return librenms_text(item.get("entPhysicalClass")) in _NON_OPTIC_CLASSES or not is_serial_value(
        item.get("entPhysicalSerialNum")
    )


def _ifindex_entity_is_the_optic(item: dict, transceiver: dict, context: SerialContext) -> bool:
    """Return whether an entity matched only by port ifIndex has the optic serial identity, or no model or serial."""
    if _never_an_optic(item) or _serials_not_one_part(item, transceiver, context):
        return False
    serial = item.get("entPhysicalSerialNum")
    if is_identity(serial, context):
        return compare(serial, transceiver.get("serial"), context) is Comparison.SAME
    # Equal text of a serial without an identity names no part, so it does not link by ifIndex.
    if display(serial):
        return False
    return not clean_librenms_value(item.get("entPhysicalModelName"))


def _same_ifindex(entity_value, port_value) -> bool:
    """Return whether two reported ifIndex values are one readable number; 0 is a number, as in the reviewed merge."""
    number = entity_number(entity_value)
    return number is not None and number == entity_number(port_value)


def _merge_transceiver_data(inventory_data, transceivers, ports, *, serial_context: SerialContext):  # noqa: C901
    """Merge transceiver facts into copied entity inventory."""
    if not transceivers:
        return inventory_data

    inv_by_index = {
        idx: item for item in inventory_data if (idx := entity_index(item.get("entPhysicalIndex"))) is not None
    }
    inv_serials = group(inventory_data, serial_context, serial=lambda item: item.get("entPhysicalSerialNum"))
    inv_by_ifindex = {}
    for item in inventory_data:
        if (if_index := entity_index(item.get("ifIndex"))) is not None:
            inv_by_ifindex[if_index] = None if if_index in inv_by_ifindex else item

    port_name_map = _build_port_name_map(transceivers, ports)

    for txr in transceivers:
        ent_idx = entity_index(txr.get("entity_physical_index"))
        if ent_idx is None:
            continue
        port_id = normalize_librenms_port_id(txr.get("port_id"))
        port_meta = port_name_map.get(port_id, {}) if port_id else {}
        ifname = (port_meta.get("ifName") or "").strip() or None
        ifdescr = (port_meta.get("ifDescr") or "").strip() or None
        port_ifindex = entity_index(port_meta.get("ifIndex"))

        existing = inv_by_index.get(ent_idx)
        index_taken = existing is not None
        if existing is not None and (
            _never_an_optic(existing)
            or _serials_not_one_part(existing, txr, serial_context)
            # Only a null or absent ifIndex on either side skips the check; an unreadable value matches no ifIndex.
            or (
                port_meta.get("ifIndex") is not None
                and existing.get("ifIndex") is not None
                and not _same_ifindex(existing["ifIndex"], port_meta["ifIndex"])
            )
        ):
            existing = None
        if existing is None and port_ifindex is not None:
            by_ifindex = inv_by_ifindex.get(port_ifindex)
            if by_ifindex is not None and _ifindex_entity_is_the_optic(by_ifindex, txr, serial_context):
                existing = by_ifindex
        if existing is None and index_taken:
            continue

        model = clean_librenms_value(txr.get("model"))
        serial = display(txr.get("serial"))
        txr_type = clean_librenms_value(txr.get("type"))

        if txr_type in _SKIP_TRANSCEIVER_TYPES and not model and not serial:
            continue

        display_model = model or (txr_type if txr_type not in _SKIP_TRANSCEIVER_TYPES else "")

        if existing is not None:
            existing[TRANSCEIVER_API_MATCH] = True
            existing_model = clean_librenms_value(existing.get("entPhysicalModelName"))
            if not existing_model and display_model:
                existing["entPhysicalModelName"] = display_model
            existing_serial = display(existing.get("entPhysicalSerialNum"))
            if not existing_serial and serial:
                existing["entPhysicalSerialNum"] = serial
                inv_serials.add(serial, existing)
            if port_id:
                existing["_librenms_port_id"] = port_id
            if ifname:
                existing["_librenms_ifname"] = ifname
            if ifdescr:
                existing["_librenms_ifdescr"] = ifdescr
        else:
            if inv_serials.contains(serial):
                continue
            if ifname:
                name = ifname
            elif ifdescr:
                name = ifdescr
            elif port_id:
                name = f"Transceiver (port {port_id})"
            else:
                name = f"Transceiver {ent_idx}"

            synthetic = {
                "entPhysicalIndex": ent_idx,
                "entPhysicalName": name,
                "entPhysicalClass": "port",
                "entPhysicalModelName": display_model,
                "entPhysicalSerialNum": serial,
                "entPhysicalDescr": txr_type,
                "entPhysicalContainedIn": 0,
                TRANSCEIVER_API_ROW_KEY: True,
                "_librenms_port_id": port_id,
                "_librenms_ifname": ifname,
                "_librenms_ifdescr": ifdescr,
            }
            inventory_data.append(synthetic)
            inv_by_index[ent_idx] = synthetic
            inv_serials.add(serial, synthetic)

    _nest_synthetic_transceivers(inventory_data)

    return inventory_data


def _nest_synthetic_transceivers(inventory_data):
    """Set synthetic transceiver parents from their interface path; a fan, power supply, sensor or CPU is no parent."""
    # Every named row that can hold an optic counts toward a match, so a row without an index can still make a
    # name shared.
    named_rows = [
        (name, row)
        for row in inventory_data
        if librenms_text(row.get("entPhysicalClass")) not in _NO_PORT_HOLDER_CLASSES
        and (name := librenms_text(row.get("entPhysicalName")))
    ]
    # Only an ENTITY-MIB row with a valid index can hold a row, so another transceiver API row is never a parent.
    parents = {id(row): index for index, row in inventory_parents(inventory_data).items()}

    for it in inventory_data:
        if not it.get(TRANSCEIVER_API_ROW_KEY):
            continue
        if it.get("entPhysicalContainedIn"):
            continue
        name = librenms_text(it.get("entPhysicalName"))
        if not name or "/" not in name:
            continue
        parts = name.split("/")
        for i in range(len(parts) - 1, 0, -1):
            prefix = "/".join(parts[:i])
            matches = [
                row
                for name, row in named_rows
                if row is not it and (name == prefix or name.endswith(" " + prefix) or name.endswith("/" + prefix))
            ]
            if not matches:
                continue
            # Two members of one model both report "MDA 1/1", so a shared name names no parent.
            if len(matches) == 1 and id(matches[0]) in parents:
                it["entPhysicalContainedIn"] = parents[id(matches[0])]
            break


def _enrich_inventory_port_identity(inventory_data, ports):
    """Fill port identities from the obtained ports."""
    label_to_port_id = {}
    ambiguous_labels = set()
    port_meta_by_id = {}

    for port in ports:
        port_id = normalize_librenms_port_id(port.get("port_id"))

        ifname = (port.get("ifName") or "").strip()
        ifdescr = (port.get("ifDescr") or "").strip()
        port_meta_by_id[port_id] = {"ifName": ifname, "ifDescr": ifdescr}

        for label in [ifname, ifdescr]:
            if not label:
                continue
            existing = label_to_port_id.get(label)
            if existing is None:
                label_to_port_id[label] = port_id
            elif existing != port_id:
                ambiguous_labels.add(label)

    for label in ambiguous_labels:
        label_to_port_id.pop(label, None)

    for item in inventory_data:
        if librenms_text(item.get("entPhysicalClass")).lower() != "port":
            continue

        port_id = normalize_librenms_port_id(item.get("_librenms_port_id"))

        if port_id is None:
            candidates = interface_name_candidates(item)

            matched_ids = [label_to_port_id[label] for label in candidates if label in label_to_port_id]
            matched_ids = sorted(set(matched_ids))
            if len(matched_ids) != 1:
                continue
            port_id = matched_ids[0]
            item["_librenms_port_id"] = port_id

        meta = port_meta_by_id.get(port_id)
        if not meta:
            continue
        if meta.get("ifName") and not item.get("_librenms_ifname"):
            item["_librenms_ifname"] = meta["ifName"]
        if meta.get("ifDescr") and not item.get("_librenms_ifdescr"):
            item["_librenms_ifdescr"] = meta["ifDescr"]


def _build_port_name_map(transceivers, ports):
    """Return interface labels of transceiver ports."""
    # Normalize first: a set of raw ids keeps True and drops 1, which True equals.
    port_ids = {
        port_id for row in transceivers if (port_id := normalize_librenms_port_id(row.get("port_id"))) is not None
    }
    return {
        port_id: {
            "ifName": port.get("ifName"),
            "ifDescr": port.get("ifDescr"),
            "ifIndex": port.get("ifIndex"),
        }
        for port in ports
        if (port_id := normalize_librenms_port_id(port.get("port_id"))) in port_ids
    }


def interface_name_candidates(item):
    """Return unique interface label candidates for bay matching."""
    candidates = []
    for value in [
        item.get("_librenms_ifname"),
        item.get("_librenms_ifdescr"),
        item.get("entPhysicalName"),
        item.get("entPhysicalDescr"),
    ]:
        label = librenms_text(value)
        if label and label not in candidates:
            candidates.append(label)
    return candidates
