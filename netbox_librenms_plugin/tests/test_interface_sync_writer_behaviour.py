"""What one interface sync writes, refuses and reports: each test posts the form and reads the database and the messages."""

import pytest
from dcim.models import Interface
from django.db import connection
from django.test.utils import CaptureQueriesContext

from netbox_librenms_plugin.models import InterfaceTypeMapping
from netbox_librenms_plugin.server_mappings import read_mapping
from netbox_librenms_plugin.tests.conftest import (
    configure_default_librenms_server,
    make_device,
    make_interface,
    make_superuser,
    make_virtual_chassis_members,
)
from netbox_librenms_plugin.tests.interface_sync_post_helpers import (
    SERVER_KEY,
    SYNCED,
    bound_interface,
    post_interface_sync,
    seed_ports,
    sync_port,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.source_snapshot_helpers import port_pair
from netbox_librenms_plugin.tests.view_test_helpers import messages_on

pytestmark = pytest.mark.django_db
LAG_TYPE = "ieee8023adLag"


@pytest.fixture(autouse=True)
def _signed_in(settings, client):
    configure_default_librenms_server(settings)
    client.force_login(make_superuser("sync-writer-user"))


def _device(name):
    return seed_mapping(make_device(name), SERVER_KEY, own=501)


def _port_of(interface):
    return read_mapping(interface).own_id(SERVER_KEY)


def _warnings(response):
    return [text for level, text in messages_on(response.wsgi_request) if level == "warning"]


def test_a_refused_row_does_not_stop_the_other_rows(client):
    """A binding on another device, an ambiguous binding and a taken name each refuse only their own row."""
    device, other = _device("writer-partial"), make_device("writer-partial-other")
    foreign = bound_interface(other, "eth1", 1)
    twins = [bound_interface(device, name, 2) for name in ("twin-a", "twin-b")]
    holder = bound_interface(device, "eth3", 30)
    seed_ports(device, [sync_port(1, "eth1"), sync_port(2, "eth2"), sync_port(3, "eth3"), sync_port(4, "eth4")])

    response = post_interface_sync(client, device, [1, 2, 3, 4], htmx=False)

    created = Interface.objects.get(device=device, name="eth4")
    assert _port_of(created) == 4
    assert created.mtu == 1500
    for refused in (foreign, *twins, holder):
        before = refused.last_updated
        refused.refresh_from_db()
        assert refused.last_updated == before
    assert set(device.interfaces.values_list("name", flat=True)) == {"twin-a", "twin-b", "eth3", "eth4"}
    [skipped] = _warnings(response)
    assert skipped.startswith("3 interface(s) skipped")
    assert ("success", SYNCED) in messages_on(response.wsgi_request)


def test_each_excluded_column_keeps_only_its_own_value(client):
    """A sync writes every column except the one that the form excludes."""
    InterfaceTypeMapping.objects.create(librenms_type="ethernetCsmacd", netbox_type="10gbase-t")
    mac = "00:11:22:33:44:55"
    written = {
        "name": "eth1",
        "type": "10gbase-t",
        "speed": 1_000_000,
        "description": "uplink",
        "mtu": 1500,
        "enabled": True,
        "mac_address": mac,
    }
    before = {
        "name": "old1",
        "type": "other",
        "speed": None,
        "description": "",
        "mtu": None,
        "enabled": False,
        "mac_address": None,
    }
    device = _device("writer-excluded")
    for excluded in (*written, None):
        Interface.objects.filter(device=device).delete()
        interface = bound_interface(device, "old1", 1)
        Interface.objects.filter(pk=interface.pk).update(enabled=False)
        seed_ports(device, [sync_port(1, "eth1", alias="uplink", mac=mac)])

        post_interface_sync(client, device, [1], htmx=False, exclude_columns=("vlans", excluded or "vlans"))

        interface.refresh_from_db()
        stored = {field: getattr(interface, field) for field in written if field != "mac_address"}
        primary = interface.primary_mac_address
        stored["mac_address"] = str(primary.mac_address).lower() if primary else None
        assert stored == {**written, **({excluded: before[excluded]} if excluded else {})}, excluded


def test_a_created_row_keeps_its_reported_name_when_the_name_is_excluded(client):
    device = _device("writer-create-name-excluded")
    seed_ports(device, [sync_port(1, "eth1")])

    post_interface_sync(client, device, [1], htmx=False, exclude_columns=("vlans", "name"))

    assert _port_of(device.interfaces.get()) == 1
    assert device.interfaces.get().name == "eth1"


def test_a_name_that_a_later_row_frees_is_not_taken_in_the_same_sync(client):
    """Port 1 wants the name that port 2 gives up later in the same submit, so port 1 keeps its name."""
    device = _device("writer-name-freed-later")
    first, second = bound_interface(device, "eth-a", 1), bound_interface(device, "eth-b", 2)
    seed_ports(device, [sync_port(1, "eth-b", alias="one"), sync_port(2, "eth-c", alias="two")])

    response = post_interface_sync(client, device, [1, 2], htmx=False)

    first.refresh_from_db()
    second.refresh_from_db()
    assert (first.name, first.description, second.name, second.description) == ("eth-a", "one", "eth-c", "two")
    [kept] = _warnings(response)
    assert "'eth-a'" in kept and "'eth-b'" in kept


def test_a_member_whose_aggregate_does_not_exist_syncs_without_a_link(client):
    """The aggregate has no interface and is not selected: the member gets its attributes and no LAG."""
    device = _device("writer-no-aggregate")
    member = bound_interface(device, "eth1", 1)
    seed_ports(
        device, [sync_port(1, "eth1", alias="uplink"), sync_port(100, "Po1", if_type=LAG_TYPE)], [port_pair(1, 100)]
    )

    response = post_interface_sync(client, device, [1], htmx=False)

    member.refresh_from_db()
    assert (member.description, member.lag_id) == ("uplink", None)
    assert device.interfaces.count() == 1
    assert ("success", SYNCED) in messages_on(response.wsgi_request)


def test_rows_that_one_sync_creates_are_linked_and_typed(client):
    """A selected aggregate, member, parent and child do not exist yet: the sync creates, links and types them."""
    device = _device("writer-create-linked")
    seed_ports(
        device,
        [
            sync_port(1, "eth1"),
            sync_port(100, "Po1", if_type=LAG_TYPE),
            sync_port(2, "eth2"),
            sync_port(3, "eth2.10", if_type="l2vlan"),
        ],
        [port_pair(1, 100)],
    )

    post_interface_sync(client, device, [1, 100, 2, 3], htmx=False)

    rows = {interface.name: interface for interface in device.interfaces.all()}
    assert set(rows) == {"eth1", "Po1", "eth2", "eth2.10"}
    assert rows["eth1"].lag_id == rows["Po1"].pk
    assert rows["Po1"].type == "lag"
    assert rows["eth2.10"].parent_id == rows["eth2"].pk
    assert rows["eth2.10"].type == "virtual"


@pytest.mark.parametrize(("relation", "source_port"), [("lag", 1), ("parent", 3)])
def test_a_link_that_needs_a_type_is_refused_and_reported_when_type_is_excluded(client, relation, source_port):
    """The type column is excluded, so neither the type nor the link that needs it is written."""
    device = _device(f"writer-promotion-{relation}")
    rows = {
        port: bound_interface(device, name, port, iface_type="1000base-t")
        for port, name in ((1, "eth1"), (3, "eth2.10"))
    }
    targets = {1: bound_interface(device, "Po1", 100), 3: bound_interface(device, "eth2", 2)}
    seed_ports(
        device,
        [
            sync_port(1, "eth1", alias="uplink"),
            sync_port(100, "Po1", if_type=LAG_TYPE),
            sync_port(2, "eth2"),
            sync_port(3, "eth2.10", alias="uplink"),
        ],
        [port_pair(1, 100)],
    )

    response = post_interface_sync(client, device, [source_port], htmx=False, exclude_columns=("vlans", "type"))

    source, target = rows[source_port], targets[source_port]
    source.refresh_from_db()
    target.refresh_from_db()
    assert getattr(source, f"{relation}_id") is None
    assert (source.type, target.type, source.description) == ("1000base-t", "other", "uplink")
    [skipped] = _warnings(response)
    assert source.name in skipped and "type is excluded" in skipped


def test_a_chassis_row_without_a_member_is_refused(client):
    """No binding and no name evidence give the row an owner, so the sync asks for the member and writes nothing."""
    _chassis, (page, _other) = make_virtual_chassis_members("writer-no-member")
    seed_mapping(page, SERVER_KEY, own=501)
    seed_ports(page, [sync_port(1, "mgmt0", if_type="other")])

    response = post_interface_sync(client, page, [1], htmx=False)

    assert not Interface.objects.filter(name="mgmt0").exists()
    assert len(_warnings(response)) == 1


def test_a_sync_claims_its_ports_after_the_owner_locks_and_before_it_writes(client):
    """The owner rows are locked first, then the ports are claimed, and the first interface write follows."""
    device = _device("writer-lock-order")
    make_interface(device, "eth1")
    seed_ports(device, [sync_port(1, "eth1", alias="uplink")])

    with CaptureQueriesContext(connection) as captured:
        post_interface_sync(client, device, [1], htmx=False)

    def first(*marks):
        return next(
            index
            for index, query in enumerate(captured.captured_queries)
            if all(mark in query["sql"] for mark in marks)
        )

    owner_lock = first("dcim_device", "FOR UPDATE")
    claim = first("pg_try_advisory_xact_lock")
    write = first('UPDATE "dcim_interface"')
    assert owner_lock < claim < write
