"""
The interfaces tab refreshes a source snapshot and assesses it at read time, with the name rules stored now.

Each test refreshes the real tab from a loopback LibreNMS, then renders or syncs it through real requests,
with real NetBox rows and real permissions.
"""

import pytest

SERVER_KEY = "default"
HOST_ID = 4401
OOB_ID = 4402


def _port(port_id, name, if_type="ethernetCsmacd", **fields):
    from netbox_librenms_plugin.tests.interface_sync_post_helpers import sync_port

    return sync_port(port_id, name, if_type=if_type, **fields)


def _serve(server, ports, mappings=(), *, os_name="linux", device_id=HOST_ID):
    server.register(f"/api/v0/devices/{device_id}/ports", {"status": "ok", "ports": list(ports)})
    server.register(f"/api/v0/devices/{device_id}/port_stack", {"status": "ok", "mappings": list(mappings)})
    server.register(
        f"/api/v0/devices/{device_id}", {"status": "ok", "devices": [{"device_id": device_id, "os": os_name}]}
    )


def _device(name, *, oob=None):
    from netbox_librenms_plugin.tests.conftest import make_device
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping

    return seed_mapping(make_device(name), SERVER_KEY, own=HOST_ID, oob=oob, oob_type="idrac")


def _corrupt_oob_device(name):
    from netbox_librenms_plugin.tests.conftest import make_device
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_stored_mapping

    stored = {SERVER_KEY: {"id": HOST_ID, "oob": {"id": "not-an-id", "type": "idrac"}}}
    return seed_stored_mapping(make_device(name), stored, save=True)


def _refresh(client, device):
    from django.urls import reverse

    return client.post(
        reverse("plugins:netbox_librenms_plugin:device_interface_sync", args=[device.pk]),
        {"server_key": SERVER_KEY},
        HTTP_HX_REQUEST="true",
    )


def _fragment(client, device):
    from django.urls import reverse

    from netbox_librenms_plugin.sync_cache import SyncTab

    url = reverse(
        "plugins:netbox_librenms_plugin:sync_cache_fragment",
        kwargs={"object_type": "device", "pk": device.pk, "tab": SyncTab.INTERFACES.value},
    )
    return client.get(url, {"server_key": SERVER_KEY})


def _messages(response, level):
    from django.contrib.messages import get_messages

    return [str(message) for message in get_messages(response.wsgi_request) if message.level == level]


def _status(device):
    from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab

    return SyncCacheConsistency(device).status(SERVER_KEY)[SyncTab.INTERFACES.value]


def _refreshed(response):
    """Return whether a refresh answered with a success notice and no error."""
    from django.contrib import messages

    return _messages(response, messages.ERROR) == [] and len(_messages(response, messages.SUCCESS)) == 1


def _rows(response):
    return {row.record["port_id"]: row.record for row in response.context["interface_sync"]["table"].rows}


@pytest.mark.django_db
def test_a_refresh_stores_source_facts_and_the_tab_assesses_them(client, live_librenms):
    from netbox_librenms_plugin import source_cache
    from netbox_librenms_plugin.acquisition.registry import Resource
    from netbox_librenms_plugin.tests.conftest import make_superuser
    from netbox_librenms_plugin.tests.source_snapshot_helpers import port_pair

    device = _device("iface-snap-refresh")
    client.force_login(make_superuser("iface-snap-refresh-user"))
    ports = [
        _port(1, "eth1", vlans=[{"vlan": 10, "untagged": 1}], ifVlan="10"),
        _port(100, "bond0", "ieee8023adLag"),
    ]
    _serve(live_librenms.server, ports, [port_pair(1, 100)])

    response = _refresh(client, device)

    assert _refreshed(response)
    snapshot = source_cache.read(device, Resource.INTERFACES, SERVER_KEY)
    assert snapshot.value(Resource.INTERFACES, "ports") == ports
    rows = _rows(response)
    assert (rows[1]["untagged_vlan"], rows[1]["mode"], rows[1]["_source"]) == (10, "access", "main")
    # The aggregate has no VLANs of its own, so the LAG fill copies its member's.
    assert rows[100]["untagged_vlan"] == 10
    assert response.context["interface_sync"]["last_fetched"] == snapshot.finished_at
    assert _status(device)["snapshot_available"]
    # A render from the cache shows the same rows.
    assert _rows(_fragment(client, device)).keys() == rows.keys()


@pytest.mark.django_db
def test_a_port_that_reports_vlan_zero_shows_no_vlan_whatever_the_json_type(client, live_librenms):
    from netbox_librenms_plugin.tests.conftest import make_superuser

    device = _device("iface-snap-vlan-zero")
    client.force_login(make_superuser("iface-snap-vlan-zero-user"))
    _serve(live_librenms.server, [_port(1, "eth1", ifVlan=0), _port(2, "eth2", ifVlan="0")])

    rows = _rows(_refresh(client, device))

    assert [(rows[port]["mode"], rows[port]["untagged_vlan"]) for port in (1, 2)] == [(None, None), (None, None)]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("break_source", "failed"),
    [
        (
            lambda server: server.register(f"/api/v0/devices/{HOST_ID}/port_stack", {"status": "error"}, status=500),
            f"devices/{HOST_ID}/port_stack",
        ),
        (
            lambda server: server.register(f"/api/v0/devices/{HOST_ID}", {"status": "ok", "devices": [{"os": ""}]}),
            f"devices/{HOST_ID}",
        ),
    ],
    ids=["port-stack-fails", "pairs-without-os"],
)
def test_a_refresh_without_the_host_relationship_data_fails_and_drops_the_older_snapshot(
    client, live_librenms, break_source, failed
):
    from django.contrib import messages

    from netbox_librenms_plugin import source_cache
    from netbox_librenms_plugin.acquisition.registry import Resource
    from netbox_librenms_plugin.tests.conftest import make_superuser
    from netbox_librenms_plugin.tests.source_snapshot_helpers import port_pair

    device = _device("iface-snap-blocked")
    client.force_login(make_superuser("iface-snap-blocked-user"))
    _serve(live_librenms.server, [_port(1, "eth1"), _port(100, "bond0", "ieee8023adLag")], [port_pair(1, 100)])
    assert _refreshed(_refresh(client, device))

    break_source(live_librenms.server)
    response = _refresh(client, device)

    assert response.status_code == 200
    assert _messages(response, messages.SUCCESS) == []
    (error,) = _messages(response, messages.ERROR)
    assert failed in error
    assert source_cache.read(device, Resource.INTERFACES, SERVER_KEY) is None
    assert not _status(device)["snapshot_available"]
    assert response.context["interface_sync"]["table"] is None


@pytest.mark.django_db
@pytest.mark.parametrize("oob_corrupt", [False, True], ids=["oob-ports-fail", "oob-id-corrupt"])
def test_an_oob_failure_keeps_the_host_rows_and_shows_the_oob_notice(client, live_librenms, oob_corrupt):
    from django.contrib import messages

    from netbox_librenms_plugin import source_cache
    from netbox_librenms_plugin.acquisition.registry import Resource
    from netbox_librenms_plugin.acquisition.resources import blocked_scopes
    from netbox_librenms_plugin.tests.conftest import make_superuser

    name = "iface-snap-oob-blocked"
    device = _corrupt_oob_device(name) if oob_corrupt else _device(name, oob=OOB_ID)
    client.force_login(make_superuser("iface-snap-oob-blocked-user"))
    _serve(live_librenms.server, [_port(1, "eth1")])
    live_librenms.server.register(f"/api/v0/devices/{OOB_ID}/ports", {"status": "error"}, status=500)

    response = _refresh(client, device)

    assert _refreshed(response)
    assert list(_rows(response)) == [1]
    # Each notice names the source that blocks the OOB rows.
    snapshot = source_cache.read(device, Resource.INTERFACES, SERVER_KEY)
    (blocker,) = blocked_scopes(snapshot, Resource.INTERFACES)["oob"]
    if oob_corrupt:
        assert blocker.path == "oob"
        assert f"/api/v0/devices/{OOB_ID}/ports" not in [entry["path"] for entry in live_librenms.server.requests]
    assert _messages(response, messages.WARNING) == []
    assert response.content.count(b'class="alert alert-warning d-flex align-items-center noprint"') == 1
    assert response.context["interface_sync"]["oob_incomplete"]
    # The banner belongs to the snapshot, so a later render from the cache names the source too.
    fragment = _fragment(client, device)
    assert fragment.context["interface_sync"]["oob_incomplete"]
    assert blocker.message in fragment.content.decode()
    assert _status(device)["snapshot_available"]


@pytest.mark.django_db
def test_a_failed_refresh_names_every_source_that_blocks_it(client, live_librenms):
    from django.contrib import messages

    from netbox_librenms_plugin.tests.conftest import make_superuser

    device = _device("iface-snap-every-blocker")
    client.force_login(make_superuser("iface-snap-every-blocker-user"))
    _serve(live_librenms.server, [_port(1, "eth1")])
    live_librenms.server.register(f"/api/v0/devices/{HOST_ID}/ports", {"status": "error"}, status=500)
    live_librenms.server.register(f"/api/v0/devices/{HOST_ID}/port_stack", {"status": "error"}, status=500)

    (error,) = _messages(_refresh(client, device), messages.ERROR)

    assert f"devices/{HOST_ID}/ports" in error
    assert f"devices/{HOST_ID}/port_stack" in error


@pytest.mark.django_db
def test_an_oob_only_device_fails_the_refresh_because_interfaces_need_a_host_mapping(client, live_librenms):
    from django.contrib import messages

    from netbox_librenms_plugin import source_cache
    from netbox_librenms_plugin.acquisition.registry import Resource
    from netbox_librenms_plugin.tests.conftest import make_device, make_superuser
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping

    device = seed_mapping(make_device("iface-snap-oob-only"), SERVER_KEY, oob=OOB_ID, oob_type="idrac")
    client.force_login(make_superuser("iface-snap-oob-only-user"))
    live_librenms.server.register(f"/api/v0/devices/{OOB_ID}/ports", {"status": "ok", "ports": [_port(91, "idrac0")]})

    response = _refresh(client, device)

    assert len(_messages(response, messages.ERROR)) == 1
    assert source_cache.read(device, Resource.INTERFACES, SERVER_KEY) is None
    assert f"/api/v0/devices/{OOB_ID}/ports" not in [request["path"] for request in live_librenms.server.requests]
    assert not _status(device)["snapshot_available"]


@pytest.mark.django_db
def test_oob_rows_join_the_host_rows_and_a_shared_mac_is_flagged(client, live_librenms):
    from django.contrib import messages

    from netbox_librenms_plugin.tests.conftest import make_superuser
    from netbox_librenms_plugin.tests.source_snapshot_helpers import interface_rows

    device = _device("iface-snap-oob", oob=OOB_ID)
    client.force_login(make_superuser("iface-snap-oob-user"))
    _serve(live_librenms.server, [_port(1, "eth0", ifPhysAddress="AA-BB-CC-DD-EE-01"), _port(2, "eth1")])
    live_librenms.server.register(
        f"/api/v0/devices/{OOB_ID}/ports",
        {"status": "ok", "ports": [_port(91, "idrac0", ifPhysAddress="aa:bb:cc:dd:ee:01")]},
    )

    response = _refresh(client, device)

    assert _refreshed(response) and _messages(response, messages.WARNING) == []
    assessed = {port["port_id"]: port for port in interface_rows(device)["ports"]}
    assert {port_id: port["_source"] for port_id, port in assessed.items()} == {1: "main", 2: "main", 91: "oob"}
    assert {port_id for port_id, port in assessed.items() if port.get("_dedup_conflict")} == {1, 91}
    assert not response.context["interface_sync"]["oob_incomplete"]


@pytest.mark.django_db
def test_the_sync_writes_the_rows_that_the_tab_assessed(client, live_librenms):
    from dcim.models import Interface
    from django.contrib import messages
    from ipam.models import VLAN

    from netbox_librenms_plugin.tests.conftest import make_superuser
    from netbox_librenms_plugin.tests.interface_sync_post_helpers import post_interface_sync

    device = _device("iface-snap-sync")
    client.force_login(make_superuser("iface-snap-sync-user"))
    vlan = VLAN.objects.create(vid=10, name="iface-snap-sync-vlan")
    _serve(live_librenms.server, [_port(1, "eth1", vlans=[{"vlan": 10, "untagged": 1}], ifVlan="10")])
    _refresh(client, device)

    response = post_interface_sync(client, device, [1], htmx=False, exclude_columns=("mac_address",))

    interface = Interface.objects.get(device=device, name="eth1")
    assert (interface.mode, interface.untagged_vlan_id) == ("access", vlan.pk)
    assert _messages(response, messages.ERROR) == [] and _messages(response, messages.WARNING) == []


@pytest.mark.django_db
def test_a_pattern_edit_reaches_the_table_and_the_sync_without_a_refresh(client, live_librenms):
    from netbox_librenms_plugin.models import PortStackLagPattern
    from netbox_librenms_plugin.tests.conftest import make_superuser
    from netbox_librenms_plugin.tests.interface_sync_post_helpers import bound_interface, post_interface_sync
    from netbox_librenms_plugin.tests.source_snapshot_helpers import interface_rows, port_pair

    device = _device("iface-snap-pattern")
    client.force_login(make_superuser("iface-snap-pattern-user"))
    member = bound_interface(device, "Gi0/1", 1, iface_type="1000base-t")
    aggregate = bound_interface(device, "Po1", 2, iface_type="lag")
    # A Cisco port-channel is not typed ieee8023adLag, so only a name rule makes it a LAG.
    _serve(
        live_librenms.server, [_port(1, "Gi0/1"), _port(2, "Po1", "propVirtual")], [port_pair(1, 2)], os_name="ztestos"
    )
    _refresh(client, device)
    assert _rows(_fragment(client, device))[1].get("librenms_lag_port_id") is None
    assert interface_rows(device)["port_stack_relationships"]["stacked_ports"] == {1: [2], 2: [1]}

    PortStackLagPattern.objects.create(librenms_os="ztestos", lag_name_pattern=r"^Po\d+$")

    # The rows cache keys on the name rules, so the table shows the new relationship at once.
    fragment = _fragment(client, device)
    assert _rows(fragment)[1]["librenms_lag_port_id"] == 2
    assert fragment.context["interface_sync"]["relationship_diagnostics"]["patterns"]["lag"] == [r"^Po\d+$"]
    # The sync reads the same assessment, so it sets the LAG that the table shows.
    post_interface_sync(client, device, [1], htmx=False)
    member.refresh_from_db()
    assert member.lag_id == aggregate.pk


@pytest.mark.django_db
def test_a_cables_refresh_leaves_the_interfaces_snapshot_as_it_was(client, live_librenms):
    from django.urls import reverse

    from netbox_librenms_plugin import source_cache
    from netbox_librenms_plugin.acquisition.registry import Resource
    from netbox_librenms_plugin.tests.conftest import make_superuser

    device = _device("iface-snap-cables")
    client.force_login(make_superuser("iface-snap-cables-user"))
    _serve(live_librenms.server, [_port(1, "eth1")])
    live_librenms.server.register(f"/api/v0/devices/{HOST_ID}/links", {"status": "ok", "links": []})
    _refresh(client, device)
    snapshot = source_cache.read(device, Resource.INTERFACES, SERVER_KEY)

    client.post(
        reverse("plugins:netbox_librenms_plugin:device_cable_sync", args=[device.pk]),
        {"server_key": SERVER_KEY},
        HTTP_HX_REQUEST="true",
    )

    # The cables tab fetched its own host ports instead of reading the interfaces snapshot.
    port_requests = [r for r in live_librenms.server.requests if r["path"] == f"/api/v0/devices/{HOST_ID}/ports"]
    assert len(port_requests) == 2
    assert source_cache.read(device, Resource.INTERFACES, SERVER_KEY) == snapshot
    assert _status(device)["snapshot_available"]


@pytest.mark.django_db
def test_a_hidden_chassis_source_owner_refuses_before_interface_discovery(client, live_librenms):
    from dcim.models import Device

    from netbox_librenms_plugin.server_mappings import read_mappings
    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
    from core.models import ObjectChange

    from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

    _chassis, (owner, member) = make_virtual_chassis_members("iface-hidden-source")
    seed_mapping(owner, SERVER_KEY, own=HOST_ID)
    user = make_user_with_perms("iface-hidden-source", [("view", Device)], constraints={"pk": member.pk})
    client.force_login(user)

    def persisted_state():
        rows = read_mappings(Device.objects.order_by("pk"), fields=("pk", "last_updated"))
        return rows, ObjectChange.objects.count()

    before = persisted_state()

    response = _refresh(client, member)

    assert response.status_code == 404
    assert live_librenms.server.requests == []
    assert persisted_state() == before


@pytest.mark.django_db
def test_a_member_refreshes_from_a_chassis_master_that_the_user_may_only_change(client, live_librenms):
    from dcim.models import Device

    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

    _chassis, (owner, member) = make_virtual_chassis_members("iface-change-source")
    seed_mapping(owner, SERVER_KEY, own=HOST_ID)
    _serve(live_librenms.server, [_port(1, "eth1")])
    user = make_user_with_perms("iface-change-source", [("view", Device)], constraints={"pk": member.pk})
    client.force_login(grant(user, "change", Device, constraints={"pk": owner.pk}))

    assert _refreshed(_refresh(client, member))


@pytest.mark.django_db
def test_an_interface_sync_on_a_member_refuses_the_snapshot_of_a_hidden_chassis_master(client, live_librenms):
    """The tab hides a snapshot whose owner the user cannot view, so the writer refuses to use it too."""
    from dcim.models import Device, Interface
    from django.contrib import messages

    from netbox_librenms_plugin.tests.conftest import make_superuser, make_virtual_chassis_members
    from netbox_librenms_plugin.tests.interface_sync_post_helpers import (
        choose_member,
        interface_sync_url,
        interface_tab,
    )
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

    _chassis, (master, member) = make_virtual_chassis_members("iface-hidden-master")
    seed_mapping(master, SERVER_KEY, own=HOST_ID)
    _serve(live_librenms.server, [_port(1, "eth1")])
    client.force_login(make_superuser("iface-hidden-master-admin"))
    assert _refreshed(_refresh(client, member))
    choose_member(client, interface_tab(client, member), 1, member.pk)
    tab = interface_tab(client, member)
    token = tab.rows["1"]["data-evidence"]

    user = make_user_with_perms(
        "iface-hidden-master", [("view", Device), ("change", Device)], constraints={"pk": member.pk}
    )
    for action in ("view", "add", "change"):
        user = grant(user, action, Interface)
    client.force_login(user)

    response = client.post(interface_sync_url(tab), {"server_key": SERVER_KEY, "sync_one": "1", "evidence": token})

    assert not Interface.objects.filter(device__in=(master, member)).exists()
    assert _messages(response, messages.SUCCESS) == []
    assert _messages(response, messages.WARNING) == ["No cached data found. Please refresh the data before syncing."]
