"""The interfaces tab and the bulk interface sync read NetBox with the same queries for 2 and for 20 rows."""

import re
from collections import Counter

import pytest
from dcim.models import Interface, MACAddress
from django.db import connection
from django.test.utils import CaptureQueriesContext
from ipam.models import VLAN
from netbox import context

from netbox_librenms_plugin.models import InterfaceTypeMapping
from netbox_librenms_plugin.tests.conftest import (
    configure_default_librenms_server,
    make_device,
    make_superuser,
    make_virtual_chassis_members,
)
from netbox_librenms_plugin.tests.interface_sync_post_helpers import (
    SERVER_KEY,
    bound_interface,
    post_interface_sync,
    seed_ports,
    sync_page,
    sync_port,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.source_snapshot_helpers import port_pair, port_vlans

pytestmark = pytest.mark.django_db
LAG_TYPE = "ieee8023adLag"


@pytest.fixture(autouse=True)
def _signed_in(settings, client):
    configure_default_librenms_server(settings)
    client.force_login(make_superuser("query-count-user"))


def _chassis_with_links(tag, count, *, linked, iface_type):
    """
    Return a chassis with *count* LAG members, sub-interfaces and bridge members, in turn on its two members.

    Each interface has a primary MAC address and an untagged VLAN, so NetBox's clean() reads every relation.
    """
    _chassis, members = make_virtual_chassis_members(f"queries-{tag}-{count}")
    master = seed_mapping(members[0], SERVER_KEY, own=501)
    base = count * 1000
    ports, stack = [], []
    for n in range(count):
        owner, slot = members[n % 2], n % 2 + 1
        names = {"lag": f"Po{slot}/{n}", "parent": f"Ethernet{slot}/{n}", "bridge": f"Vmbr{slot}/{n}"}
        ids = {"lag": base + n, "parent": base + 100 + n, "bridge": base + 200 + n}
        targets = {
            relation: bound_interface(owner, names[relation], ids[relation], iface_type=kind)
            for relation, kind in (("lag", "lag"), ("parent", "1000base-t"), ("bridge", "bridge"))
        }
        member = bound_interface(owner, f"eth{slot}/{n}", base + 300 + n, iface_type=iface_type)
        child = bound_interface(owner, f"Ethernet{slot}/{n}.10", base + 400 + n, iface_type="virtual")
        if linked:
            member.lag, member.bridge = targets["lag"], targets["bridge"]
            child.parent = targets["parent"]
        for interface in (member, child):
            interface.primary_mac_address = MACAddress.objects.create(
                mac_address=f"02:00:00:00:00:{n:02x}", assigned_object=interface
            )
            interface.mode = "access"
            interface.untagged_vlan = VLAN.objects.create(vid=10, name=f"queries-{interface.pk}", site=owner.site)
            interface.save()
        ports += [
            sync_port(ids["lag"], names["lag"], if_type=LAG_TYPE),
            sync_port(ids["parent"], names["parent"]),
            sync_port(ids["bridge"], names["bridge"], if_type="bridge"),
            sync_port(base + 300 + n, member.name),
            sync_port(base + 400 + n, child.name, if_type="l2vlan"),
        ]
        stack += [port_pair(base + 300 + n, ids["lag"]), port_pair(base + 300 + n, ids["bridge"])]
    seed_ports(master, ports, stack)
    return master, [port["port_id"] for port in ports if port["port_id"] >= base + 300]


def _shapes(statements):
    """Count *statements* without their values and without the name of a server-side cursor."""
    selects = (statement[max(statement.find("SELECT"), 0) :] for statement in statements)
    without_values = (re.sub(r"'[^']*'|\b\d+\b", "?", statement) for statement in selects)
    return Counter(re.sub(r"\(\?(, \?)*\)", "(?)", statement) for statement in without_values)


def _growth(small, large):
    """Return the source and both counts of each read that *large* has more often than *small*."""
    small, large = _shapes(small), _shapes(large)
    # A list, because two reads with other columns can have the same source.
    return [(shape[shape.find(" FROM ") :], small[shape], n) for shape, n in large.items() if n > small[shape]]


def test_the_tab_reads_the_same_for_more_rows_with_a_type_change(client):
    """NetBox validates each new type against the MAC address, the VLAN, the owner and the links of the interface."""
    InterfaceTypeMapping.objects.create(name_pattern="^eth", netbox_type="10gbase-t")

    def reads(count):
        page, _selected = _chassis_with_links("tab", count, linked=True, iface_type="1000base-t")
        with CaptureQueriesContext(connection) as captured:
            response = client.get(f"{sync_page(page)}&server_key={SERVER_KEY}&interface_name_field=ifName&per_page=500")
        assert "10gbase-t" in response.content.decode()
        return [query["sql"] for query in captured.captured_queries if "core_configrevision" not in query["sql"]]

    reads(1)
    more_rows = Counter()
    for read, few, many in _growth(reads(2), reads(20)):
        more_rows[re.search(r'"\w+"', read)[0]] += many - few
    # NetBox 4.4 has no query cache, so its clean() looks up the custom fields of the interface model for each row.
    uncached = {} if hasattr(context, "query_cache") else {'"core_objecttype"': 18, '"extras_customfield"': 18}
    assert more_rows == uncached


def test_a_sync_looks_up_no_vlan_for_a_row_and_checks_its_port_once(client):
    """The plan resolved every VID, so a row looks up no VLAN or group, and its write looks for one more holder of its port."""

    def reads(rows, vids):
        device = seed_mapping(make_device(f"queries-vlans-{rows}-{len(vids)}"), SERVER_KEY, own=rows * 100 + len(vids))
        base = rows * 1000 + len(vids) * 10_000
        ports = [sync_port(base + n, f"eth{n}", **port_vlans("tagged", None, vids)) for n in range(rows)]
        for port in ports:
            bound_interface(device, port["ifName"], port["port_id"])
        seed_ports(device, ports)
        extra = {f"vlan_group_{port['port_id']}_{vid}": "global" for port in ports for vid in vids}
        with CaptureQueriesContext(connection) as captured:
            post_interface_sync(
                client,
                device,
                [port["port_id"] for port in ports],
                htmx=False,
                exclude_columns=("mac_address",),
                extra=extra,
            )
        written = Interface.objects.filter(device=device, tagged_vlans__vid=vids[-1])
        assert written.count() == rows
        return [query["sql"] for query in captured.captured_queries if "SELECT" in query["sql"]]

    VLAN.objects.bulk_create(VLAN(vid=vid, name=f"queries-{vid}", status="active") for vid in range(1, 21))
    reads(1, [1])
    few = reads(2, [1, 2])
    more_rows = _growth(few, reads(20, [1, 2]))

    # The write reads and sets the tagged VLANs of its interface through their own table.
    vlan_lookups = [
        read for read, *_ in more_rows if '"ipam_vlan' in read and '"dcim_interface_tagged_vlans"' not in read
    ]
    holder_lookups = [(re.search(r'"\w+"', read)[0], *n) for read, *n in more_rows if "custom_field_data" in read]
    assert vlan_lookups == []
    assert sorted(holder_lookups) == [('"dcim_interface"', 2, 20), ('"virtualization_vminterface"', 2, 20)]
    assert _growth(few, reads(2, list(range(1, 21)))) == []


def test_a_link_of_a_sync_reads_no_related_object(client):
    """The one lock of all linked rows reads every object that NetBox validates a link against."""

    def reads(count):
        page, selected = _chassis_with_links("links", count, linked=False, iface_type="1000base-t")
        with CaptureQueriesContext(connection) as captured:
            post_interface_sync(client, page, selected, htmx=False)
        links = Interface.objects.filter(device__virtual_chassis=page.virtual_chassis)
        assert links.filter(lag__isnull=False).count() == links.filter(parent__isnull=False).count() == count
        statements = [query["sql"] for query in captured.captured_queries]
        [lock] = [
            index for index, sql in enumerate(statements) if re.search(r'"id" IN \(.* FOR (NO KEY )?UPDATE', sql)
        ][-1:]
        assert '"dcim_interface"' in statements[lock]
        return [sql for sql in statements[lock + 1 :] if re.search(r'WHERE "\w+"."id" = \d+ LIMIT', sql)]

    reads(1)
    assert _growth(reads(2), reads(20)) == []
