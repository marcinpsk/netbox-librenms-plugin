"""Refresh and read cable sources through the real web adapter and loopback LibreNMS."""

import pytest
from django.contrib import messages
from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils.html import escape

from netbox_librenms_plugin import source_cache
from netbox_librenms_plugin.acquisition.registry import Resource
from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab
from netbox_librenms_plugin.tests.conftest import make_device, make_interface, make_superuser, map_device_to_librenms
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping, seed_stored_mapping

HOST_ID = 5401
OOB_ID = 5402
NEIGHBOUR_ID = 5403
SERVER_KEY = "default"


def _port(port_id=1, name="eth1", **fields):
    return {"port_id": port_id, "ifName": name, "ifDescr": name, **fields}


def _link(local_port_id=1, **fields):
    return {
        "id": local_port_id,
        "local_port_id": local_port_id,
        "local_port": "advertised-local",
        "remote_hostname": "peer.example.test",
        "remote_port": "eth2",
        "protocol": "lldp",
        **fields,
    }


def _serve(server, *, device_id=HOST_ID, links=None, ports=None):
    server.register(
        f"/api/v0/devices/{device_id}/links", {"status": "ok", "links": [_link()] if links is None else links}
    )
    server.register(
        f"/api/v0/devices/{device_id}/ports", {"status": "ok", "ports": [_port()] if ports is None else ports}
    )


def _device(name, *, oob=None):
    return seed_mapping(make_device(name), SERVER_KEY, own=HOST_ID, oob=oob, oob_type="idrac")


def _refresh(client, device):
    return client.post(
        reverse("plugins:netbox_librenms_plugin:device_cable_sync", args=[device.pk]),
        {"server_key": SERVER_KEY},
        HTTP_HX_REQUEST="true",
    )


def _fragment(client, device):
    return client.get(
        reverse(
            "plugins:netbox_librenms_plugin:sync_cache_fragment",
            kwargs={
                "object_type": "device",
                "pk": device.pk,
                "tab": "cables",
            },
        ),
        {"server_key": SERVER_KEY},
    )


def _rows(response):
    table = response.context["cable_sync"]["table"]
    return [row.record for row in table.rows] if table is not None else []


def _messages(response, level):
    return [str(message) for message in get_messages(response.wsgi_request) if message.level == level]


@pytest.mark.django_db
def test_hostname_only_link_resolves_remote_interface_from_acquired_aliases(client, live_librenms):
    device = _device("cable-hostname-source")
    remote_device = map_device_to_librenms(make_device("cable-hostname-peer"), NEIGHBOUR_ID, server_key=SERVER_KEY)
    make_interface(device, "eth1")
    remote = make_interface(remote_device, "GigabitEthernet0/1")
    client.force_login(make_superuser("cable-hostname-user"))
    link = _link(remote_hostname=remote_device.name, remote_port="Gi0/1", remote_port_id=999)
    _serve(
        live_librenms.server,
        links=[link],
    )
    remote_ports = [_port(8, "Gi0/1", ifDescr=remote.name)]
    _serve(live_librenms.server, device_id=NEIGHBOUR_ID, ports=remote_ports, links=[])

    response = _refresh(client, device)

    assert response.status_code == 200
    snapshot = source_cache.read(device, Resource.CABLES, SERVER_KEY)
    assert snapshot.value(Resource.CABLES, f"neighbour_ports:{NEIGHBOUR_ID}") == remote_ports
    assert snapshot.record(Resource.CABLES, "links").body["links"] == [link]
    assert snapshot.value(Resource.CABLES, "links") == [{**link, "resolved_remote_device_id": NEIGHBOUR_ID}]
    (row,) = _rows(response)
    assert row.get("netbox_remote_interface_id") == remote.pk
    assert row["remote_port_aliases"] == [remote.name]
    assert row["remote_device_id"] is None


@pytest.mark.django_db
def test_failed_host_ports_block_host_rows_and_remove_the_previous_snapshot(client, live_librenms):
    device = _device("cable-snapshot-host-ports")
    client.force_login(make_superuser("cable-snapshot-host-ports-user"))
    _serve(live_librenms.server)
    assert len(_rows(_refresh(client, device))) == 1
    live_librenms.server.register(f"/api/v0/devices/{HOST_ID}/ports", {"status": "error"}, status=500)

    response = _refresh(client, device)

    assert response.status_code == 200
    assert _rows(response) == []
    assert source_cache.read(device, Resource.CABLES, SERVER_KEY) is None
    assert f"devices/{HOST_ID}/ports" in "; ".join(_messages(response, messages.ERROR))
    assert not SyncCacheConsistency(device).status(SERVER_KEY)[SyncTab.CABLES.value]["snapshot_available"]


@pytest.mark.django_db
def test_refresh_stores_raw_facts_and_reads_current_name_options(client, live_librenms):
    device = _device("cable-snapshot-facts")
    client.force_login(make_superuser("cable-snapshot-facts-user"))
    ports = [_port(ifDescr="Ethernet 1")]
    _serve(live_librenms.server, ports=ports)

    response = _refresh(client, device)

    assert _rows(response)[0]["local_port"] == "eth1"
    snapshot = source_cache.read(device, Resource.CABLES, SERVER_KEY)
    assert snapshot is not None
    assert snapshot.value(Resource.CABLES, "links") == [_link()]
    assert snapshot.value(Resource.CABLES, "ports") == ports
    assert response.context["cable_sync"]["last_fetched"] == snapshot.finished_at
    from netbox_librenms_plugin.views.base.cables_view import read_cable_assessment

    assert (
        read_cable_assessment(response.wsgi_request, device, SERVER_KEY, "ifDescr")["links"][0]["local_port"]
        == "Ethernet 1"
    )
    requests_before = list(live_librenms.server.requests)
    assert len(_rows(_fragment(client, device))) == 1
    assert live_librenms.server.requests == requests_before


@pytest.mark.django_db
def test_failed_oob_ports_block_oob_rows_and_keep_host_rows(client, live_librenms):
    device = _device("cable-snapshot-oob", oob=OOB_ID)
    client.force_login(make_superuser("cable-snapshot-oob-user"))
    _serve(live_librenms.server)
    _serve(live_librenms.server, device_id=OOB_ID, links=[_link(9)], ports=[_port(9, "oob9")])
    live_librenms.server.register(f"/api/v0/devices/{OOB_ID}/ports", {"status": "error"}, status=500)

    response = _refresh(client, device)

    assert [row["local_port_id"] for row in _rows(response)] == [1]
    assert _messages(response, messages.WARNING) == []
    assert response.context["cable_sync"]["blockers"]
    assert _fragment(client, device).context["cable_sync"]["blockers"] == response.context["cable_sync"]["blockers"]


@pytest.mark.django_db
def test_an_invalid_oob_link_gets_another_remedy_than_a_failed_fetch(client, live_librenms):
    """A refresh can repair a failed fetch, but not a stored OOB controller ID that is not valid."""
    client.force_login(make_superuser("cable-remedy-user"))
    failed_ports = f"/api/v0/devices/{NEIGHBOUR_ID}/ports"
    live_librenms.server.register(failed_ports, {"status": "error"}, status=500)
    invalid_oob = {"id": "not-an-id", "type": "idrac"}
    remedies = {}
    for number, (name, oob, neighbour) in enumerate(
        (
            ("invalid", invalid_oob, None),
            ("fetch-failed", None, NEIGHBOUR_ID),
            ("both", invalid_oob, NEIGHBOUR_ID),
        )
    ):
        host_id = 5410 + number
        entry = {"id": host_id} if oob is None else {"id": host_id, "oob": oob}
        device = seed_stored_mapping(make_device(f"cable-remedy-{name}"), {SERVER_KEY: entry}, save=True)
        _serve(live_librenms.server, device_id=host_id, links=[_link(1, remote_device_id=neighbour)])

        _refresh(client, device)
        # The stored snapshot gives the same remedies as the refresh.
        response = _fragment(client, device)

        (alert,) = [
            div.partition("</div>")[0]
            for div in response.content.decode().split('<div class="alert alert-warning" role="alert">')[1:]
        ]
        remedy = alert.rpartition(escape(response.context["cable_sync"]["blockers"][-1].message))[2]
        remedies[name] = remedy.split()

    assert remedies["invalid"] and remedies["fetch-failed"]
    assert remedies["both"] == remedies["invalid"] + remedies["fetch-failed"]


@pytest.mark.django_db
def test_failed_neighbour_ports_block_only_that_neighbours_rows(client, live_librenms):
    device = _device("cable-snapshot-neighbours")
    client.force_login(make_superuser("cable-snapshot-neighbours-user"))
    _serve(live_librenms.server, links=[_link(1, remote_device_id=NEIGHBOUR_ID), _link(2)], ports=[_port(), _port(2)])
    live_librenms.server.register(f"/api/v0/devices/{NEIGHBOUR_ID}/ports", {"status": "error"}, status=500)

    response = _refresh(client, device)

    assert [row["local_port_id"] for row in _rows(response)] == [2]
    assert _messages(response, messages.WARNING) == []
    assert response.context["cable_sync"]["blockers"]
    assert _fragment(client, device).context["cable_sync"]["blockers"] == response.context["cable_sync"]["blockers"]


@pytest.mark.django_db
def test_failed_neighbour_ports_block_a_hostname_only_link_to_that_neighbour(client, live_librenms):
    device = _device("cable-snapshot-hostname-neighbour")
    neighbour = map_device_to_librenms(make_device("cable-snapshot-hostname-peer"), NEIGHBOUR_ID, server_key=SERVER_KEY)
    client.force_login(make_superuser("cable-snapshot-hostname-neighbour-user"))
    _serve(live_librenms.server, links=[_link(1, remote_hostname=neighbour.name), _link(2)], ports=[_port(), _port(2)])
    live_librenms.server.register(f"/api/v0/devices/{NEIGHBOUR_ID}/ports", {"status": "error"}, status=500)

    response = _refresh(client, device)

    assert [row["local_port_id"] for row in _rows(response)] == [2]
    assert response.context["cable_sync"]["blockers"]


@pytest.mark.django_db
def test_low_privilege_refresh_removes_old_serial_rows_and_tells_a_serial_reader_to_refresh(client, live_librenms):
    from dcim.models import ConsoleServerPort, Device
    from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

    device = _device("cable-snapshot-serial-gate")
    ConsoleServerPort.objects.create(device=device, name="ttyS1")
    admin = make_superuser("cable-snapshot-serial-admin")
    low_privilege = make_user_with_perms("cable-snapshot-serial-viewer", [("view", Device)])
    _serve(live_librenms.server, links=[], ports=[])
    live_librenms.server.register(
        "/api/v0/resources/sensors",
        {
            "status": "ok",
            "sensors": [
                {
                    "device_id": HOST_ID,
                    "sensor_id": 101,
                    "sensor_type": "acsSerialPortTable",
                    "sensor_index": "acsSerialPortTableStatus.1",
                    "sensor_descr": "serial-peer Status",
                    "sensor_deleted": 0,
                }
            ],
        },
    )
    client.force_login(admin)
    assert [row["_source"] for row in _rows(_refresh(client, device))] == ["serial"]
    before = len(live_librenms.server.requests)

    client.force_login(low_privilege)
    response = _refresh(client, device)

    assert response.status_code == 200
    assert all(r["path"] != "/api/v0/resources/sensors" for r in live_librenms.server.requests[before:])
    assert not response.context["cable_sync"]["blockers"]
    client.force_login(admin)
    fragment = _fragment(client, device)
    assert _rows(fragment) == []
    assert [blocker.path for blocker in fragment.context["cable_sync"]["blockers"]] == ["resources/sensors"]


@pytest.mark.django_db
@pytest.mark.parametrize("method", ["get", "post"])
def test_expired_picker_requires_refresh_without_another_acquisition(client, live_librenms, method):
    device = _device("cable-snapshot-picker-expired")
    client.force_login(make_superuser("cable-snapshot-picker-expired-user"))
    _serve(live_librenms.server)
    response = getattr(client, method)(
        reverse("plugins:netbox_librenms_plugin:cable_remote_picker", args=[device.pk]),
        {"server_key": SERVER_KEY, "row_id": "1"},
    )
    assert response.status_code == 409
    assert live_librenms.server.requests == []


@pytest.mark.django_db
@pytest.mark.parametrize("change", ["host", "link", "unlink"])
def test_snapshot_binding_tracks_host_and_oob_mapping_changes(client, live_librenms, change):
    from dcim.models import Device

    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping, seed_mapping_row, seed_unmapped

    device = _device("cable-snapshot-binding", oob=OOB_ID)
    client.force_login(make_superuser("cable-snapshot-binding-user"))
    _serve(live_librenms.server)
    _serve(live_librenms.server, device_id=OOB_ID, links=[], ports=[])
    _refresh(client, device)
    assert source_cache.read(device, Resource.CABLES, SERVER_KEY) is not None
    own = HOST_ID + 10 if change == "host" else HOST_ID
    oob = {"host": OOB_ID, "link": OOB_ID + 10, "unlink": None}[change]
    seed_unmapped(device, SERVER_KEY, save=False)
    seed_mapping(device, SERVER_KEY, own=own, oob=oob, oob_type="idrac", save=False)
    seed_mapping_row(device, seed_mapping(Device(), SERVER_KEY, own=own, oob=oob, oob_type="idrac", save=False))

    assert source_cache.read(device, Resource.CABLES, SERVER_KEY) is None
    before = list(live_librenms.server.requests)
    assert _fragment(client, device).status_code == 404
    assert live_librenms.server.requests == before


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("second_row", "change"),
    [
        ("new", "host"),
        ("new", "oob"),
        ("new", "oob-unlink"),
        ("serial", "host"),
        ("overwrite", "host"),
    ],
)
def test_a_relink_after_the_first_row_makes_the_next_row_stale(client, live_librenms, monkeypatch, second_row, change):
    from dcim.models import Cable, ConsolePort, ConsoleServerPort, Device

    from netbox_librenms_plugin.server_mappings import read_mapping
    from netbox_librenms_plugin.tests.conftest import cable_together
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping, seed_mapping_row
    from netbox_librenms_plugin.tests.test_cable_overwrite import _confirmed_intent
    from netbox_librenms_plugin.views.sync.cables import SyncCablesView

    device = seed_mapping(_device("cable-relink-local"), SERVER_KEY, oob=OOB_ID, oob_type="idrac")
    peer = make_device("cable-relink-peer")
    first_ends = make_interface(device, "eth1"), make_interface(peer, "far1")
    links = [_link(1, remote_hostname=peer.name, remote_port="far1")]
    ports = [_port(1, "eth1")]
    if second_row == "serial":
        second_ends = (
            ConsoleServerPort.objects.create(device=device, name="ttyS1"),
            ConsolePort.objects.create(device=peer, name="console"),
        )
        sensor = {
            "device_id": HOST_ID,
            "sensor_id": 101,
            "sensor_type": "acsSerialPortTable",
            "sensor_index": "acsSerialPortTableStatus.1",
            "sensor_descr": f"{peer.name} Status",
            "sensor_deleted": 0,
        }
        live_librenms.server.register("/api/v0/resources/sensors", {"status": "ok", "sensors": [sensor]})
    else:
        second_ends = make_interface(device, "eth2"), make_interface(peer, "far2")
        links.append(_link(2, remote_hostname=peer.name, remote_port="far2"))
        ports.append(_port(2, "eth2"))
    present = [cable_together(second_ends[0], make_interface(peer, "old"))] if second_row == "overwrite" else []
    client.force_login(make_superuser("cable-relink-user"))
    _serve(live_librenms.server, links=links, ports=ports)
    _serve(live_librenms.server, device_id=OOB_ID, links=[], ports=[])
    row_ids = {row["local_port"]: row["row_id"] for row in _rows(_refresh(client, device))}
    first, second = row_ids[first_ends[0].name], row_ids[second_ends[0].name]

    data = {"select": [first, second], "server_key": SERVER_KEY}
    for row_id, (local, remote), cables in ((first, first_ends, ()), (second, second_ends, present)):
        data |= {
            f"expected_local_id_{row_id}": local.pk,
            f"expected_local_device_id_{row_id}": device.pk,
            f"expected_remote_id_{row_id}": remote.pk,
            f"expected_remote_device_id_{row_id}": peer.pk,
            f"expected_cable_intent_{row_id}": _confirmed_intent(local, remote, *cables),
        }
    if second_row == "overwrite":
        data["force"] = "on"
    own = HOST_ID + 10 if change == "host" else HOST_ID
    oob = {"host": OOB_ID, "oob": OOB_ID + 10, "oob-unlink": None}[change]
    relinked = seed_mapping(Device(), SERVER_KEY, own=own, oob=oob, oob_type="idrac", save=False)
    results = []
    real_row = SyncCablesView.process_single_interface

    def relink_after_the_first_row(view, *args, **kwargs):
        results.append(real_row(view, *args, **kwargs)["status"])
        if len(results) == 1:
            seed_mapping_row(device, relinked)
        return {"status": results[-1], "interface": ""}

    monkeypatch.setattr(SyncCablesView, "process_single_interface", relink_after_the_first_row)
    response = client.post(reverse("plugins:netbox_librenms_plugin:sync_device_cables", args=[device.pk]), data)

    assert response.status_code == 302
    device.refresh_from_db()
    assert (read_mapping(device).own_id(SERVER_KEY), read_mapping(device).oob_id(SERVER_KEY)) == (own, oob)
    assert results == ["valid", "stale"]
    for end in (*first_ends, *second_ends):
        end.refresh_from_db()
    assert first_ends[0].cable_id is not None and first_ends[0].cable_id == first_ends[1].cable_id
    assert set(Cable.objects.values_list("pk", flat=True)) == {first_ends[0].cable_id, *(old.pk for old in present)}
    assert second_ends[0].cable_id == (present[0].pk if present else None)
    assert second_ends[1].cable_id is None
