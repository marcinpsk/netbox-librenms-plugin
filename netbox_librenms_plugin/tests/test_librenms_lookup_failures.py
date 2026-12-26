"""
A failed LibreNMS lookup must say which failure it was.

A device that LibreNMS does not have, a device LibreNMS errors on, and a server that cannot be
reached are three different problems with three different fixes. Reporting all of them as
"device not found" sends the user to remove a custom field that is correct.
"""

from html import unescape

import pytest
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.urls import reverse
from ipam.models import IPAddress

from netbox_librenms_plugin.librenms_api import LIBRENMS_ID_OWNED_MESSAGE
from netbox_librenms_plugin.tests.conftest import (
    configure_librenms_servers,
    make_device,
    make_serial_device,
    make_superuser,
    make_virtual_chassis,
    make_vm,
)
from netbox_librenms_plugin.tests.mapping_fixtures import mapping_summary, retire_into, seed_mapping

ABSENT_DEVICE_ID = 4041
ERRORING_DEVICE_ID = 1255
CONFLICTING_DEVICE_ID = 1266
AMBIGUOUS_DEVICE_ID = 1277


def _point_plugin_at(settings, url):
    """Configure one server and return the key, so no test hardcodes an environment's key."""
    configure_librenms_servers(
        settings, {"default": {"librenms_url": url, "api_token": "test-token", "verify_ssl": False}}
    )
    return "default"


def _api_for(server_key):
    from netbox_librenms_plugin.librenms_api import LibreNMSAPI

    return LibreNMSAPI(server_key=server_key)


@pytest.mark.django_db
def test_a_missing_device_is_still_reported_as_missing(librenms_server, settings):
    """The existing contract: LibreNMS answering 404 means the device is genuinely absent."""
    server_key = _point_plugin_at(settings, librenms_server.url)
    librenms_server.register(
        f"/api/v0/devices/{ABSENT_DEVICE_ID}",
        {"status": "error", "message": "Device does not exist"},
        status=404,
    )

    assert _api_for(server_key).get_device_info(ABSENT_DEVICE_ID) == (False, None)


@pytest.mark.django_db
def test_a_server_error_is_not_reported_as_a_missing_device(librenms_server, settings):
    """LibreNMS answering 500 says nothing about whether the device exists."""
    from netbox_librenms_plugin.librenms_api import LibreNMSLookupError

    server_key = _point_plugin_at(settings, librenms_server.url)
    librenms_server.register(
        f"/api/v0/devices/{ERRORING_DEVICE_ID}",
        {"message": "Server Error"},
        status=500,
    )

    success, failure = _api_for(server_key).get_device_info(ERRORING_DEVICE_ID)

    assert success is False
    assert isinstance(failure, LibreNMSLookupError)
    assert failure.status_code == 500


@pytest.mark.django_db
def test_an_unreachable_server_is_not_reported_as_a_missing_device(librenms_server, settings):
    """Nothing answered at all, so the device's existence is unknown rather than denied."""
    from netbox_librenms_plugin.librenms_api import LibreNMSLookupError

    # Take a port that was really bound, then stop listening on it, so the refusal is not a
    # guess about which ports happen to be free.
    server_key = _point_plugin_at(settings, librenms_server.url)
    librenms_server.stop()

    success, failure = _api_for(server_key).get_device_info(ERRORING_DEVICE_ID)

    assert success is False
    assert isinstance(failure, LibreNMSLookupError)
    assert failure.status_code is None, "an HTTP answer arrived, so this did not test a transport failure"


@pytest.mark.django_db
def test_the_sync_page_does_not_tell_the_user_to_clear_a_correct_custom_field(client, librenms_server, settings):
    """End to end: the page must not blame the custom field for a LibreNMS server error."""
    server_key = _point_plugin_at(settings, librenms_server.url)
    librenms_server.register(
        f"/api/v0/devices/{ERRORING_DEVICE_ID}",
        {"message": "Server Error"},
        status=500,
    )
    device = seed_mapping(make_device("librenms-500-device"), server_key, own=ERRORING_DEVICE_ID)
    client.force_login(make_superuser("librenms-500-user"))

    response = client.get(reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk]))
    body = response.content.decode()

    assert response.status_code == 200
    assert "LibreNMS lookup failed" in body
    assert str(ERRORING_DEVICE_ID) in body
    # Every place the page could still call the device missing, not just the banner.
    assert "Device not found" not in body, "a server error was reported as a missing device"
    assert "Remove the custom field value" not in body, "the page told the user to clear a correct value"
    assert "Not found" not in body, "the status row still called the device missing"
    # The control itself, not the phrase: the phrase also appears in a template comment.
    assert 'data-bs-target="#add-device-modal"' not in body, "the page offered to add a device it could not look up"
    assert 'id="add-device-modal"' not in body, "the add-device modal was rendered for a failed lookup"


@pytest.mark.django_db
def test_the_sync_page_still_reports_a_genuinely_missing_device(client, librenms_server, settings):
    """The 404 path must keep its message, including the advice to clear the custom field."""
    server_key = _point_plugin_at(settings, librenms_server.url)
    librenms_server.register(
        f"/api/v0/devices/{ABSENT_DEVICE_ID}",
        {"status": "error", "message": "Device does not exist"},
        status=404,
    )
    device = seed_mapping(make_device("librenms-404-device"), server_key, own=ABSENT_DEVICE_ID)
    client.force_login(make_superuser("librenms-404-user"))

    response = client.get(reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk]))
    body = response.content.decode()

    assert response.status_code == 200
    assert "Device not found" in body
    assert "Remove the custom field value" in body


@pytest.mark.django_db
def test_the_sync_page_reports_a_discovered_id_conflict(client, librenms_server, settings):
    """A discovery conflict must render its owner instead of raising a server error."""
    server_key = _point_plugin_at(settings, librenms_server.url)
    owner = seed_mapping(make_device("librenms-conflict-owner"), server_key, own=CONFLICTING_DEVICE_ID)
    target = make_device("librenms-conflict-target.example.com")
    librenms_server.register(
        f"/api/v0/devices/{target.name}",
        {"status": "ok", "devices": [{"device_id": CONFLICTING_DEVICE_ID}]},
        method="GET",
    )
    client.force_login(make_superuser("librenms-conflict-page-user"))

    response = client.get(reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[target.pk]))
    body = unescape(response.content.decode())

    assert response.status_code == 200
    assert f"LibreNMS ID {CONFLICTING_DEVICE_ID} is already assigned to device '{owner.name}'" in body


@pytest.mark.django_db
@pytest.mark.parametrize("lookup", ["ipv4-finds-the-controller", "ipv6-finds-the-controller", "dns-names"])
def test_discovery_stores_the_host_id_when_the_other_primary_lookup_finds_the_own_oob_controller(
    librenms_server, settings, lookup
):
    """The own controller ID is no answer inside the lookup pair, so the pair names one host and no conflict."""
    from dcim.models import Device

    from netbox_librenms_plugin.server_mappings import read_mapping
    from netbox_librenms_plugin.tests.conftest import ip_on

    oob_id, host_id = 1340, 1341
    server_key = _point_plugin_at(settings, librenms_server.url)
    device = make_device(f"discovery-dual-stack-{lookup}.example.test")
    seed_mapping(device, server_key, oob=oob_id, oob_type="bmc")
    device.primary_ip4 = ip_on(device, "198.18.34.10/24", "mgmt0")
    device.primary_ip6 = ip_on(device, "2001:db8:34::10/64", "mgmt1")
    keys = [str(address.address.ip) for address in (device.primary_ip4, device.primary_ip6)]
    if lookup == "dns-names":
        keys = [f"controller-{lookup}.example.test", f"host-{lookup}.example.test"]
        for address, dns_name in zip((device.primary_ip4, device.primary_ip6), keys, strict=True):
            address.dns_name = dns_name
            address.save()
    elif lookup == "ipv6-finds-the-controller":
        keys.reverse()
    device.save()
    for key, row in zip(keys, ({"device_id": oob_id}, {"device_id": host_id, "ip": "198.18.34.10"}), strict=True):
        librenms_server.register(f"/api/v0/devices/{key}", {"status": "ok", "devices": [row]}, method="GET")
    device = Device.objects.get(pk=device.pk)

    assert _api_for(server_key).get_librenms_id(device, store=True) == host_id
    device.refresh_from_db()
    assert read_mapping(device).own_id(server_key) == host_id
    assert read_mapping(device).oob_id(server_key) == oob_id


def _vm_with_a_cached_id(settings, librenms_server, tag):
    """Return a VM that cannot store a mapping and keeps its discovered ID in the cache, with the server key."""
    from django.contrib.contenttypes.models import ContentType
    from extras.models import CustomField
    from virtualization.models import VirtualMachine

    from netbox_librenms_plugin.librenms_api import librenms_id_cache_key
    from netbox_librenms_plugin.server_mappings import can_store_device_mapping

    server_key = _point_plugin_at(settings, librenms_server.url)
    mapping_field = CustomField.objects.get(name="librenms_id")
    mapping_field.object_types.remove(ContentType.objects.get_for_model(VirtualMachine))
    vm = make_vm(f"{tag}.example.com")
    assert not can_store_device_mapping(vm)
    cache.set(librenms_id_cache_key(vm, server_key), CONFLICTING_DEVICE_ID, timeout=300)
    librenms_server.register(
        f"/api/v0/devices/{vm.name}",
        {"status": "ok", "devices": [{"device_id": CONFLICTING_DEVICE_ID}]},
        method="GET",
    )
    return vm, server_key


def _claim_the_vm_id_as_an_oob_controller(vm, server_key, tag, *, warm_id=True):
    """Link the cached ID of *vm* as the OOB controller of a new Device; return the conflict message."""
    from netbox_librenms_plugin.librenms_api import librenms_id_cache_key

    if not warm_id:
        cache.delete(librenms_id_cache_key(vm, server_key))
    owner = seed_mapping(make_device(f"{tag}-oob-owner"), server_key, oob=CONFLICTING_DEVICE_ID, oob_type="idrac")
    return f"LibreNMS ID {CONFLICTING_DEVICE_ID} is already assigned to device '{owner.name}'"


def _vm_whose_cached_id_a_device_claims(settings, librenms_server, tag, *, warm_id=True):
    """Return a VM that cannot store a mapping, whose discovered ID a Device linked as its OOB controller later."""
    vm, server_key = _vm_with_a_cached_id(settings, librenms_server, tag)
    return vm, _claim_the_vm_id_as_an_oob_controller(vm, server_key, tag, warm_id=warm_id)


def _device_whose_cached_id_a_vm_claims(settings, librenms_server, name, make=make_device, before_claim=lambda _: None):
    """Return a Device that cannot store a mapping, whose discovered ID a VM linked later, and the text of the refusal."""
    from dcim.models import Device
    from django.contrib.contenttypes.models import ContentType
    from extras.models import CustomField

    from netbox_librenms_plugin.librenms_api import librenms_id_cache_key

    server_key = _point_plugin_at(settings, librenms_server.url)
    mapping_field = CustomField.objects.get(name="librenms_id")
    mapping_field.object_types.remove(ContentType.objects.get_for_model(Device))
    made = make(name)
    device = Device.objects.get(name=name)
    cache.set(librenms_id_cache_key(device, server_key), CONFLICTING_DEVICE_ID, timeout=300)
    before_claim(device)
    owner = seed_mapping(make_vm(f"{name}-owner"), server_key, own=CONFLICTING_DEVICE_ID)
    return made, f"LibreNMS ID {CONFLICTING_DEVICE_ID} is already assigned to VM '{owner.name}'"


@pytest.mark.django_db
def test_the_vlan_sync_refuses_the_vlans_of_an_id_that_a_vm_claims_later(client, librenms_server, settings):
    from ipam.models import VLAN

    from netbox_librenms_plugin.tests.vlan_intent_helpers import assessed_tokens, seed_vlans, sync

    user = make_superuser("librenms-claimed-vlans-user")
    offered = {}

    def open_the_tab(device):
        seed_vlans(device, [{"vlan_vlan": 3091, "vlan_name": "Application"}])
        offered.update(assessed_tokens(device, user))

    device, conflict = _device_whose_cached_id_a_vm_claims(
        settings, librenms_server, "claimed-vlans", before_claim=open_the_tab
    )
    client.force_login(user)

    response = sync(client, device, [offered[3091]], htmx=False)

    assert response.status_code == 302
    assert not VLAN.objects.filter(vid=3091).exists()
    assert [str(message) for message in get_messages(response.wsgi_request)] == [conflict]


@pytest.mark.django_db
def test_the_cable_writers_refuse_the_links_of_an_id_that_a_vm_claims_later(client, librenms_server, settings):
    from netbox_librenms_plugin.tests.source_snapshot_helpers import sensor_row

    remote, _, _ = make_serial_device("claimed-cables-remote", cp_names=["console"])
    client.force_login(make_superuser("librenms-claimed-cables-user"))
    shown = {}

    def refresh_cables(device):
        sensor = sensor_row(1, 1, device_id=CONFLICTING_DEVICE_ID, sensor_descr=remote.name)
        for path, part, rows in (
            (f"devices/{CONFLICTING_DEVICE_ID}/links", "links", []),
            (f"devices/{CONFLICTING_DEVICE_ID}/ports", "ports", []),
            ("resources/sensors", "sensors", [sensor]),
        ):
            librenms_server.register(f"/api/v0/{path}", {"status": "ok", part: rows}, method="GET")
        page = client.post(
            reverse("plugins:netbox_librenms_plugin:device_cable_sync", args=[device.pk]),
            {"server_key": "default"},
            headers={"HX-Request": "true"},
        )
        (row,) = page.context["cable_sync"]["table"].rows
        shown.update(row.record)

    (local, (server_port,), _), conflict = _device_whose_cached_id_a_vm_claims(
        settings,
        librenms_server,
        "claimed-cables",
        make=lambda name: make_serial_device(name, csp_names=["ttyS1"]),
        before_claim=refresh_cables,
    )
    row_id = shown["row_id"]
    assert shown["can_create_cable"]

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:sync_device_cables", args=[local.pk]),
        {
            "server_key": "default",
            "sync_one": row_id,
            f"expected_local_id_{row_id}": shown["netbox_local_interface_id"],
            f"expected_local_device_id_{row_id}": shown["netbox_local_device_id"],
            f"expected_remote_id_{row_id}": shown["netbox_remote_interface_id"],
            f"expected_remote_device_id_{row_id}": shown["netbox_remote_device_id"],
        },
    )

    assert response.status_code == 302
    server_port.refresh_from_db()
    assert server_port.cable_id is None
    assert [str(message) for message in get_messages(response.wsgi_request)] == [conflict]

    created = client.post(
        reverse("plugins:netbox_librenms_plugin:cable_remote_create", args=[local.pk]),
        {"server_key": "default", "row_id": row_id, "expected_local_id": server_port.pk},
    )

    assert (created.status_code, created.content.decode()) == (409, conflict)


@pytest.mark.django_db
@pytest.mark.parametrize("warm_id", [True, False], ids=["warm-id-cache", "cold-id-cache"])
def test_the_vm_interface_sync_refuses_the_ports_of_an_id_that_a_device_claims_later(
    client, librenms_server, settings, warm_id
):
    """The VM cached its ports before a Device linked their ID as its OOB controller; the sync must write nothing."""
    from virtualization.models import VMInterface

    from netbox_librenms_plugin.tests.interface_sync_post_helpers import post_interface_sync, seed_ports, sync_port

    vm, server_key = _vm_with_a_cached_id(settings, librenms_server, "vm-ports")
    seed_ports(vm, [sync_port(7, "mgmt0")])
    conflict = _claim_the_vm_id_as_an_oob_controller(vm, server_key, "vm-ports", warm_id=warm_id)
    client.force_login(make_superuser("librenms-vm-ports-user"))

    response = post_interface_sync(client, vm, [7], htmx=False)

    assert response.status_code == 302
    assert not VMInterface.objects.filter(virtual_machine=vm).exists()
    assert [str(message) for message in get_messages(response.wsgi_request)] == [conflict]


@pytest.mark.django_db
def test_the_vm_parent_link_refuses_the_ports_of_an_id_that_a_device_claims_later(client, librenms_server, settings):
    """The inline parent link reads the same port snapshot, so it must refuse it the same way."""
    from virtualization.models import VMInterface

    from netbox_librenms_plugin.tests.interface_sync_post_helpers import SERVER_KEY, seed_ports, sync_port
    from netbox_librenms_plugin.tests.source_snapshot_helpers import port_pair

    vm, server_key = _vm_with_a_cached_id(settings, librenms_server, "vm-parent")
    source = VMInterface(virtual_machine=vm, name="eth1.100")
    seed_mapping(source, SERVER_KEY, own=11, save=False)
    source.save()
    parent = VMInterface(virtual_machine=vm, name="eth1")
    seed_mapping(parent, SERVER_KEY, own=10, save=False)
    parent.save()
    seed_ports(vm, [{**sync_port(11, "eth1.100"), "ifType": "ipForward"}, sync_port(10, "eth1")], [port_pair(11, 10)])
    conflict = _claim_the_vm_id_as_an_oob_controller(vm, server_key, "vm-parent")
    client.force_login(make_superuser("librenms-vm-parent-user"))

    response = client.post(
        reverse(
            "plugins:netbox_librenms_plugin:sync_interface_parent",
            kwargs={"object_type": "virtualmachine", "object_id": vm.pk},
        ),
        {"port_id": "11", "parent_port_id": "10", "server_key": SERVER_KEY},
    )
    source.refresh_from_db()

    assert response.status_code == 409
    assert response.json() == {"error": conflict}
    assert source.parent_id is None


@pytest.mark.django_db
def test_the_vm_ip_sync_refuses_the_addresses_of_an_id_that_a_device_claims_later(client, librenms_server, settings):
    """The IP snapshot of the VM came from the same ID, so the IP sync must refuse it the same way."""
    from virtualization.models import VMInterface

    from netbox_librenms_plugin.tests.interface_sync_post_helpers import SERVER_KEY, sync_port
    from netbox_librenms_plugin.tests.source_snapshot_helpers import ip_address_row, seed_ip_snapshot

    vm, conflict = _vm_whose_cached_id_a_device_claims(settings, librenms_server, "vm-ips")
    interface = VMInterface(virtual_machine=vm, name="eth0")
    seed_mapping(interface, SERVER_KEY, own=8351, save=False)
    interface.save()
    row_id = "198.18.125.10/24"
    addresses = [ip_address_row("198.18.125.10", 8351)]
    seed_ip_snapshot(vm, addresses, [sync_port(8351, "eth0")], source_id=CONFLICTING_DEVICE_ID)
    client.force_login(make_superuser("librenms-vm-ips-user"))

    response = client.post(
        reverse(
            "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
            kwargs={"object_type": "virtualmachine", "pk": vm.pk},
        ),
        {"server_key": SERVER_KEY, "select": row_id, f"vrf_{row_id}": ""},
    )

    assert response.status_code == 302
    assert not IPAddress.objects.filter(address=row_id).exists()
    assert [str(message) for message in get_messages(response.wsgi_request)] == [conflict]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url_name",
    ["update_device_name", "update_device_serial", "update_device_type", "update_device_platform"],
)
def test_the_device_field_handlers_name_a_conflict_owner_the_caller_may_view(
    client, librenms_server, settings, url_name
):
    """These four rendered the generic message even for a caller who may view the owner."""
    server_key = _point_plugin_at(settings, librenms_server.url)
    owner = seed_mapping(make_device("librenms-field-conflict-owner"), server_key, own=CONFLICTING_DEVICE_ID)
    target = make_device("librenms-field-conflict-target.example.com")
    librenms_server.register(
        f"/api/v0/devices/{target.name}",
        {"status": "ok", "devices": [{"device_id": CONFLICTING_DEVICE_ID}]},
        method="GET",
    )
    client.force_login(make_superuser("librenms-field-conflict-user"))

    response = client.post(
        reverse(f"plugins:netbox_librenms_plugin:{url_name}", args=[target.pk]),
        {"server_key": server_key},
    )
    rendered_messages = [str(message) for message in get_messages(response.wsgi_request)]

    assert f"LibreNMS ID {CONFLICTING_DEVICE_ID} is already assigned to device '{owner.name}'" in rendered_messages


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url_name",
    ["update_device_name", "update_device_serial", "update_device_type", "update_device_platform"],
)
def test_the_device_field_handlers_withhold_an_owner_outside_the_view_scope(
    client, librenms_server, settings, url_name
):
    """Upgrading the message must stay scoped: the search behind it is unrestricted."""
    from dcim.models import Device

    from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

    server_key = _point_plugin_at(settings, librenms_server.url)
    owner = seed_mapping(make_device("librenms-field-hidden-owner"), server_key, own=CONFLICTING_DEVICE_ID)
    target = make_device("librenms-field-hidden-target.example.com")
    librenms_server.register(
        f"/api/v0/devices/{target.name}",
        {"status": "ok", "devices": [{"device_id": CONFLICTING_DEVICE_ID}]},
        method="GET",
    )
    viewer = make_user_with_perms(
        f"librenms-field-hidden-{url_name}",
        [("view", Device), ("change", Device)],
        constraints={"pk": target.pk},
    )
    client.force_login(viewer)

    response = client.post(
        reverse(f"plugins:netbox_librenms_plugin:{url_name}", args=[target.pk]),
        {"server_key": server_key},
    )
    rendered_messages = " ".join(str(message) for message in get_messages(response.wsgi_request))

    assert owner.name not in rendered_messages
    assert LIBRENMS_ID_OWNED_MESSAGE in rendered_messages
    assert str(CONFLICTING_DEVICE_ID) not in rendered_messages


@pytest.mark.django_db
def test_a_conflict_owner_outside_the_view_scope_is_not_named(client, librenms_server, settings):
    """The conflict search is unrestricted, so naming its owner would disclose an unviewable object."""
    from dcim.models import Device

    from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

    server_key = _point_plugin_at(settings, librenms_server.url)
    owner = seed_mapping(make_device("librenms-hidden-conflict-owner"), server_key, own=CONFLICTING_DEVICE_ID)
    target = make_device("librenms-hidden-conflict-target.example.com")
    librenms_server.register(
        f"/api/v0/devices/{target.name}",
        {"status": "ok", "devices": [{"device_id": CONFLICTING_DEVICE_ID}]},
        method="GET",
    )
    # Device view is constrained to the target, so this user cannot see the owner at all.
    viewer = make_user_with_perms("librenms-hidden-conflict-viewer", [("view", Device)], constraints={"pk": target.pk})
    client.force_login(viewer)

    response = client.get(reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[target.pk]))
    body = unescape(response.content.decode())

    assert response.status_code == 200
    assert owner.name not in body, "the conflict named an object this user may not view"
    assert LIBRENMS_ID_OWNED_MESSAGE in body


@pytest.mark.django_db
def test_the_sync_page_reports_an_ambiguous_id_claim(client, librenms_server, settings):
    """Two NetBox owners of one LibreNMS ID must read as a conflict, not a server error."""
    # lock_librenms_id_assignment raises AmbiguousLibreNMSIdError for this state, and
    # resolve_librenms_id converts only LibreNMSIDConflictError, so the page used to 500.
    server_key = _point_plugin_at(settings, librenms_server.url)
    owner_a = seed_mapping(make_device("librenms-ambiguous-owner-a"), server_key, own=AMBIGUOUS_DEVICE_ID)
    owner_b = seed_mapping(make_device("librenms-ambiguous-owner-b"), server_key, own=AMBIGUOUS_DEVICE_ID)
    target = make_device("librenms-ambiguous-target.example.com")
    librenms_server.register(
        f"/api/v0/devices/{target.name}",
        {"status": "ok", "devices": [{"device_id": AMBIGUOUS_DEVICE_ID}]},
        method="GET",
    )
    client.force_login(make_superuser("librenms-ambiguous-page-user"))

    response = client.get(reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[target.pk]))
    body = unescape(response.content.decode())

    assert response.status_code == 200
    assert LIBRENMS_ID_OWNED_MESSAGE in body
    # The ambiguity text names the competing owners by pk and the search that produced them is
    # unrestricted, so it belongs in the log, never in the response.
    assert "matches multiple Device host records" not in body
    for owner in (owner_a, owner_b):
        assert f"pk={owner.pk}" not in body


@pytest.mark.django_db
def test_ip_refresh_reports_a_discovered_id_conflict(client, librenms_server, settings):
    """An IP refresh must render the discovered LibreNMS ID conflict."""
    server_key = _point_plugin_at(settings, librenms_server.url)
    owner = seed_mapping(make_device("librenms-ip-refresh-owner"), server_key, own=CONFLICTING_DEVICE_ID)
    target = make_device("librenms-ip-refresh-target.example.test")
    librenms_server.register(
        f"/api/v0/devices/{target.name}",
        {"status": "ok", "devices": [{"device_id": CONFLICTING_DEVICE_ID}]},
        method="GET",
    )
    client.force_login(make_superuser("librenms-ip-refresh-user"))

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[target.pk]),
        {"server_key": server_key},
        headers={"HX-Request": "true"},
    )
    body = unescape(response.content.decode())

    assert response.status_code == 200
    assert f"LibreNMS ID {CONFLICTING_DEVICE_ID} is already assigned to device '{owner.name}'" in body


@pytest.mark.django_db
def test_location_update_reports_a_discovered_id_conflict(client, librenms_server, settings):
    """A POST action must redirect with the discovery conflict and make no LibreNMS write."""
    server_key = _point_plugin_at(settings, librenms_server.url)
    owner = seed_mapping(make_device("librenms-action-conflict-owner"), server_key, own=CONFLICTING_DEVICE_ID)
    target = make_device("librenms-action-conflict-target.example.com")
    librenms_server.register(
        f"/api/v0/devices/{target.name}",
        {"status": "ok", "devices": [{"device_id": CONFLICTING_DEVICE_ID}]},
        method="GET",
    )
    client.force_login(make_superuser("librenms-conflict-action-user"))

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:update_device_location", args=[target.pk]),
        {"server_key": server_key},
    )
    rendered_messages = [str(message) for message in get_messages(response.wsgi_request)]

    assert response.status_code == 302
    assert f"LibreNMS ID {CONFLICTING_DEVICE_ID} is already assigned to device '{owner.name}'" in rendered_messages
    # The docstring's no-write claim: the conflict must abort before any LibreNMS mutation, so
    # only the identity lookup may reach the server. A GET-only route would answer an unexpected
    # PATCH with 404 and leave this test green without it.
    assert {request["method"] for request in librenms_server.requests} == {"GET"}, librenms_server.requests


@pytest.mark.django_db
def test_a_name_sync_answers_a_busy_identity_claim(client, librenms_server, settings):
    """A claim of the discovered ID that another transaction holds gives the try-again redirect and no write."""
    from netbox_librenms_plugin.middleware import TRY_AGAIN_MESSAGE
    from netbox_librenms_plugin.tests.claim_race_helpers import held_device_claim

    server_key = _point_plugin_at(settings, librenms_server.url)
    target = make_device("librenms-busy-claim-target.example.com")
    librenms_server.register_device_row(target.name, CONFLICTING_DEVICE_ID)
    client.force_login(make_superuser("librenms-busy-claim-user"))

    with held_device_claim(server_key, CONFLICTING_DEVICE_ID):
        response = client.post(
            reverse("plugins:netbox_librenms_plugin:update_device_name", args=[target.pk]),
            {"server_key": server_key},
        )

    assert response.status_code == 302
    assert [str(message) for message in get_messages(response.wsgi_request)] == [TRY_AGAIN_MESSAGE]
    before = (target.name, mapping_summary(target))
    target.refresh_from_db()
    assert (target.name, mapping_summary(target)) == before


@pytest.mark.django_db
@pytest.mark.parametrize("matches", [False, True])
def test_the_device_status_list_answers_with_a_server_that_has_no_api_token(client, settings, matches):
    """A configured server without an API token does not turn the filtered Device Status page into a 500."""
    configure_librenms_servers(settings, {"default": {"librenms_url": "https://librenms.invalid", "api_token": ""}})
    device = make_device("status-no-token")
    client.force_login(make_superuser())

    query = device.name if matches else "no-such-device-name"
    response = client.get(reverse("plugins:netbox_librenms_plugin:device_status_list"), {"q": query})

    assert response.status_code == 200
    assert (device.name in response.content.decode()) is matches


@pytest.mark.django_db
def test_the_batch_reader_gives_a_device_the_same_id_as_the_single_reader(librenms_server, settings):
    """A merge retired one chassis, and one device got a stored link after its discovery cached another ID."""
    from netbox_librenms_plugin.librenms_api import librenms_id_cache_key

    server_key = _point_plugin_at(settings, librenms_server.url)
    master, member = make_device("batch-cache-merged-master"), make_device("batch-cache-marked-member")
    retire_into(member, make_device("batch-cache-merge-winner"), server_key)
    make_virtual_chassis("batch-cache-merged", master, member)
    clean, linked = make_device("batch-cache-clean"), make_device("batch-cache-linked")
    seed_mapping(linked, server_key, own=7104)
    for device, cached_id in ((master, 7101), (clean, 7102), (linked, 7103)):
        cache.set(librenms_id_cache_key(device, server_key), cached_id)
    api, devices = _api_for(server_key), (master, clean, linked)

    assert api.get_cached_librenms_ids(device for device in devices) == [None, 7102, 7104]
    assert [api.get_stored_librenms_id(device) for device in devices] == [None, 7102, 7104]


@pytest.mark.django_db
def test_device_status_reports_a_discovered_id_conflict(client, librenms_server, settings):
    """A status lookup must identify the conflicting owner instead of only showing unlinked."""
    server_key = _point_plugin_at(settings, librenms_server.url)
    owner = seed_mapping(make_device("librenms-status-conflict-owner"), server_key, own=CONFLICTING_DEVICE_ID)
    target = make_device("librenms-status-conflict-target.example.com")
    librenms_server.register(
        f"/api/v0/devices/{target.name}",
        {"status": "ok", "devices": [{"device_id": CONFLICTING_DEVICE_ID}]},
        method="GET",
    )
    client.force_login(make_superuser("librenms-conflict-status-user"))

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_status_list"),
        {"device": target.pk},
    )
    rendered_messages = [str(message) for message in get_messages(response.wsgi_request)]

    assert response.status_code == 200
    # The conflict lookup is unrestricted, so the list view must not name the other object.
    assert any("already assigned to another NetBox object" in message for message in rendered_messages), (
        rendered_messages
    )
    assert not [message for message in rendered_messages if owner.name in message], rendered_messages


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("object_type", "object_label", "url_name"),
    [("device", "device", "device_status_list"), ("virtualmachine", "VM", "vm_status_list")],
)
def test_status_lists_report_each_discovery_conflict_once(
    client,
    librenms_server,
    settings,
    object_type,
    object_label,
    url_name,
):
    """Two rows with the same conflict must produce one actionable alert."""
    server_key = _point_plugin_at(settings, librenms_server.url)
    prefix = f"duplicate-{object_type}-conflict"
    if object_type == "device":
        owner = seed_mapping(make_device("duplicate-device-owner"), server_key, own=CONFLICTING_DEVICE_ID)
        targets = [make_device(f"{prefix}-{suffix}") for suffix in ("a", "b")]
    else:
        owner = make_vm("duplicate-vm-owner")
        seed_mapping(owner, server_key, own=CONFLICTING_DEVICE_ID, save=False)
        owner.save()
        targets = [make_vm(f"{prefix}-{suffix}") for suffix in ("a", "b")]

    for target in targets:
        librenms_server.register(
            f"/api/v0/devices/{target.name}",
            {"status": "ok", "devices": [{"device_id": CONFLICTING_DEVICE_ID}]},
            method="GET",
        )
    client.force_login(make_superuser(f"{prefix}-user"))

    response = client.get(reverse(f"plugins:netbox_librenms_plugin:{url_name}"), {"q": prefix})
    rendered_messages = [str(message) for message in get_messages(response.wsgi_request)]

    assert response.status_code == 200
    assert rendered_messages.count(LIBRENMS_ID_OWNED_MESSAGE) == 1
    assert not [message for message in rendered_messages if owner.name in message], rendered_messages


@pytest.mark.django_db
def test_cable_refresh_keeps_the_oob_rows_and_reports_a_host_discovery_conflict(
    client,
    librenms_server,
    settings,
):
    """Another object holds the found host ID: no host rows, the linked controller's rows stay, and a message says why."""
    oob_id = 1277
    server_key = _point_plugin_at(settings, librenms_server.url)
    owner = seed_mapping(make_device("cable-conflict-owner"), server_key, own=CONFLICTING_DEVICE_ID)
    target = seed_mapping(make_device("cable-conflict-target.example.test"), server_key, oob=oob_id, oob_type="bmc")
    librenms_server.register(
        f"/api/v0/devices/{target.name}",
        {"status": "ok", "devices": [{"device_id": CONFLICTING_DEVICE_ID}]},
        method="GET",
    )
    librenms_server.register(
        f"/api/v0/devices/{oob_id}/links",
        {
            "status": "ok",
            "links": [
                {
                    "local_port_id": 71,
                    "local_port": "console0",
                    "remote_port": "console1",
                    "remote_hostname": "peer.example.test",
                    "remote_port_id": 72,
                    "remote_device_id": 1278,
                }
            ],
        },
        method="GET",
    )
    librenms_server.register(
        f"/api/v0/devices/{oob_id}/ports",
        {"status": "ok", "ports": [{"port_id": 71, "ifName": "console0", "ifDescr": "console0"}]},
        method="GET",
    )
    librenms_server.register(
        "/api/v0/devices/1278/ports",
        {"status": "ok", "ports": [{"port_id": 72, "ifName": "console1", "ifDescr": "console1"}]},
        method="GET",
    )
    client.force_login(make_superuser("cable-conflict-user"))

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:device_cable_sync", args=[target.pk]),
        {"server_key": server_key},
        headers={"HX-Request": "true"},
    )
    rendered_messages = [str(message) for message in get_messages(response.wsgi_request)]

    assert response.status_code == 200
    rows = [row.record for row in response.context["cable_sync"]["table"].rows]
    assert [(row["local_port"], row["remote_port"], row["remote_device"]) for row in rows] == [
        ("console0", "console1", "peer.example.test")
    ]
    assert f"LibreNMS ID {CONFLICTING_DEVICE_ID} is already assigned to device '{owner.name}'" in rendered_messages


@pytest.mark.django_db
def test_cable_refresh_reports_a_host_discovery_conflict_and_a_controller_failure(client, librenms_server, settings):
    """Another object holds the found host ID and the controller fails: the user gets both causes."""
    oob_id = 1277
    server_key = _point_plugin_at(settings, librenms_server.url)
    owner = seed_mapping(make_device("cable-both-owner"), server_key, own=CONFLICTING_DEVICE_ID)
    target = seed_mapping(make_device("cable-both-target.example.test"), server_key, oob=oob_id, oob_type="bmc")
    librenms_server.register(
        f"/api/v0/devices/{target.name}",
        {"status": "ok", "devices": [{"device_id": CONFLICTING_DEVICE_ID}]},
        method="GET",
    )
    librenms_server.register(f"/api/v0/devices/{oob_id}/links", {"status": "error"}, method="GET", status=500)
    client.force_login(make_superuser("cable-both-user"))

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:device_cable_sync", args=[target.pk]),
        {"server_key": server_key},
        headers={"HX-Request": "true"},
    )
    rendered_messages = [str(message) for message in get_messages(response.wsgi_request)]

    assert [message for message in rendered_messages if owner.name in message], rendered_messages
    assert [message for message in rendered_messages if f"devices/{oob_id}/links" in message], rendered_messages


def _serve_one_cable(librenms_server, device_id, *, port_id, name):
    """Serve one link of *device_id* from its port *port_id*, called *name*, to a device that LibreNMS polls."""
    peer_id, peer_port_id = device_id + 1000, port_id + 1000
    link = {
        "local_port_id": port_id,
        "local_port": name,
        "remote_port": f"peer-{name}",
        "remote_hostname": "peer.example.test",
        "remote_port_id": peer_port_id,
        "remote_device_id": peer_id,
    }
    librenms_server.register(f"/api/v0/devices/{device_id}/links", {"status": "ok", "links": [link]}, method="GET")
    for owner_id, port, port_name in ((device_id, port_id, name), (peer_id, peer_port_id, f"peer-{name}")):
        librenms_server.register(
            f"/api/v0/devices/{owner_id}/ports",
            {"status": "ok", "ports": [{"port_id": port, "ifName": port_name, "ifDescr": port_name}]},
            method="GET",
        )


@pytest.mark.django_db
def test_cable_refresh_reports_a_host_discovery_conflict_when_the_snapshot_is_not_stored(
    client, librenms_server, settings, monkeypatch
):
    """The cache drops the snapshot of the controller rows; the user still learns why the host has no link."""
    from django.core.cache import caches

    from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab

    oob_id = 1290
    server_key = _point_plugin_at(settings, librenms_server.url)
    owner = seed_mapping(make_device("cable-uncached-owner"), server_key, own=CONFLICTING_DEVICE_ID)
    target = seed_mapping(make_device("cable-uncached-target.example.test"), server_key, oob=oob_id, oob_type="bmc")
    librenms_server.register(
        f"/api/v0/devices/{target.name}",
        {"status": "ok", "devices": [{"device_id": CONFLICTING_DEVICE_ID}]},
        method="GET",
    )
    _serve_one_cable(librenms_server, oob_id, port_id=91, name="bmc0")
    client.force_login(make_superuser("cable-uncached-user"))
    snapshot_key = SyncCacheConsistency(target).snapshot_key(SyncTab.CABLES, server_key)
    real_set, dropped = cache.set, []

    def drop_the_snapshot(key, *args, **kwargs):
        if key == snapshot_key:
            dropped.append(key)
            return
        real_set(key, *args, **kwargs)

    monkeypatch.setattr(caches["default"], "set", drop_the_snapshot)

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:device_cable_sync", args=[target.pk]),
        {"server_key": server_key},
        headers={"HX-Request": "true"},
    )
    rendered_messages = [str(message) for message in get_messages(response.wsgi_request)]

    assert dropped == [snapshot_key]
    assert response.context["cable_sync"]["table"] is None
    # The refusal, and the error of the snapshot.
    assert len(rendered_messages) == 2
    assert f"LibreNMS ID {CONFLICTING_DEVICE_ID} is already assigned to device '{owner.name}'" in rendered_messages


@pytest.mark.django_db
def test_cable_refresh_of_an_oob_only_device_stores_its_discovered_host_and_reads_both_rows(
    client, librenms_server, settings
):
    """A refresh discovers the host of a device that links only its controller, and reads the cables of both."""
    from netbox_librenms_plugin.server_mappings import read_mapping

    host_id, oob_id = 1292, 1293
    server_key = _point_plugin_at(settings, librenms_server.url)
    target = seed_mapping(make_device("cable-discovered-host.example.test"), server_key, oob=oob_id, oob_type="bmc")
    librenms_server.register_device_row(target.name, host_id, hostname=target.name, ip="198.18.36.10", os="ios")
    _serve_one_cable(librenms_server, host_id, port_id=101, name="eth0")
    _serve_one_cable(librenms_server, oob_id, port_id=102, name="bmc0")
    client.force_login(make_superuser("cable-discovered-host-user"))

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:device_cable_sync", args=[target.pk]),
        {"server_key": server_key},
        headers={"HX-Request": "true"},
    )

    target.refresh_from_db()
    mapping = read_mapping(target)
    assert response.status_code == 200
    assert (mapping.own_id(server_key), mapping.oob_id(server_key)) == (host_id, oob_id)
    assert {row.record["local_port"] for row in response.context["cable_sync"]["table"].rows} == {"eth0", "bmc0"}


@pytest.mark.django_db
def test_cable_refresh_keeps_the_oob_rows_when_host_discovery_finds_the_own_controller(
    client, librenms_server, settings
):
    """The hostname of an OOB-only device resolves to its own controller: no host ID, and the OOB rows stay."""
    from netbox_librenms_plugin.identity_rule import REFUSALS, Reason

    oob_id = 1288
    server_key = _point_plugin_at(settings, librenms_server.url)
    target = seed_mapping(make_device("cable-own-controller.example.test"), server_key, oob=oob_id, oob_type="bmc")
    librenms_server.register_device_row(target.name, oob_id)
    librenms_server.register(
        f"/api/v0/devices/{oob_id}/links",
        {
            "status": "ok",
            "links": [
                {
                    "local_port_id": 81,
                    "local_port": "bmc0",
                    "remote_port": "ge-0/0/9",
                    "remote_hostname": "oob-switch.example.test",
                    "remote_port_id": 82,
                    "remote_device_id": 1289,
                }
            ],
        },
        method="GET",
    )
    librenms_server.register(
        f"/api/v0/devices/{oob_id}/ports",
        {"status": "ok", "ports": [{"port_id": 81, "ifName": "bmc0", "ifDescr": "bmc0"}]},
        method="GET",
    )
    librenms_server.register(
        "/api/v0/devices/1289/ports",
        {"status": "ok", "ports": [{"port_id": 82, "ifName": "ge-0/0/9", "ifDescr": "ge-0/0/9"}]},
        method="GET",
    )
    client.force_login(make_superuser("cable-own-controller-user"))

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:device_cable_sync", args=[target.pk]),
        {"server_key": server_key},
        headers={"HX-Request": "true"},
    )

    target.refresh_from_db()
    assert response.status_code == 200
    assert [row.record["local_port"] for row in response.context["cable_sync"]["table"].rows] == ["bmc0"]
    assert "oob-switch.example.test" in response.content.decode()
    assert REFUSALS[Reason.OWN_CONTROLLER_ID] in [str(message) for message in get_messages(response.wsgi_request)]
    assert mapping_summary(target) == {server_key: {"oob": oob_id, "oob_type": "bmc"}}


def _chassis_member_whose_master_has_a_cached_id(settings, librenms_server, tag):
    """Return a chassis member whose devices cannot store a mapping; the master keeps its discovered ID in the cache."""
    from dcim.models import Device
    from django.contrib.contenttypes.models import ContentType
    from extras.models import CustomField

    from netbox_librenms_plugin.librenms_api import librenms_id_cache_key
    from netbox_librenms_plugin.mapping_owner import mapping_owner
    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis

    server_key = _point_plugin_at(settings, librenms_server.url)
    CustomField.objects.get(name="librenms_id").object_types.remove(ContentType.objects.get_for_model(Device))
    master = make_device(f"{tag}-master.example.com")
    member = make_device(f"{tag}-member.example.com")
    make_virtual_chassis(f"{tag}-vc", master, member)
    member.refresh_from_db()
    assert mapping_owner(member) == master
    cache.set(librenms_id_cache_key(master, server_key), CONFLICTING_DEVICE_ID, timeout=300)
    return member


@pytest.mark.django_db
def test_a_chassis_member_syncs_the_interfaces_of_the_master_s_cached_id(client, librenms_server, settings):
    """The snapshot belongs to the chassis sync device, so the member's own missing ID does not refuse the sync."""
    from dcim.models import Interface

    from netbox_librenms_plugin.tests.interface_sync_post_helpers import post_interface_sync, seed_ports, sync_port

    member = _chassis_member_whose_master_has_a_cached_id(settings, librenms_server, "vc-cached-sync")
    seed_ports(member, [sync_port(7, "mgmt0")])
    client.force_login(make_superuser("librenms-vc-cached-sync-user"))

    response = post_interface_sync(client, member, [7], htmx=False, extra={"device_selection_7": str(member.pk)})

    assert response.status_code == 302
    assert "Device not found in LibreNMS." not in [str(message) for message in get_messages(response.wsgi_request)]
    assert Interface.objects.filter(device=member, name="mgmt0").exists()


@pytest.mark.django_db
def test_a_chassis_member_links_a_parent_from_the_master_s_cached_id(client, librenms_server, settings):
    """The inline parent link reads the same chassis snapshot, so the member's own missing ID does not refuse it."""
    from netbox_librenms_plugin.tests.interface_sync_post_helpers import (
        SERVER_KEY,
        bound_interface,
        seed_ports,
        sync_port,
    )
    from netbox_librenms_plugin.tests.source_snapshot_helpers import port_pair

    member = _chassis_member_whose_master_has_a_cached_id(settings, librenms_server, "vc-cached-parent")
    source = bound_interface(member, "eth1.100", 11, iface_type="virtual")
    parent = bound_interface(member, "eth1", 10)
    seed_ports(
        member, [{**sync_port(11, "eth1.100"), "ifType": "ipForward"}, sync_port(10, "eth1")], [port_pair(11, 10)]
    )
    client.force_login(make_superuser("librenms-vc-cached-parent-user"))

    response = client.post(
        reverse(
            "plugins:netbox_librenms_plugin:sync_interface_parent",
            kwargs={"object_type": "device", "object_id": member.pk},
        ),
        {"port_id": "11", "parent_port_id": "10", "server_key": SERVER_KEY},
    )
    source.refresh_from_db()

    assert response.status_code == 200, response.content
    assert source.parent_id == parent.pk


@pytest.mark.django_db
@pytest.mark.parametrize("writer", ["bulk-sync", "inline-parent-link"])
def test_a_member_only_writer_does_not_see_the_discovery_conflict_of_the_hidden_master(
    client, librenms_server, settings, writer
):
    """The hidden master's primary IPs name two LibreNMS devices; neither ID reaches a user who may view only a member."""
    from dcim.models import Device, Interface
    from django.contrib.contenttypes.models import ContentType
    from extras.models import CustomField

    from netbox_librenms_plugin.mapping_owner import mapping_owner
    from netbox_librenms_plugin.tests.conftest import ip_on, make_virtual_chassis
    from netbox_librenms_plugin.tests.interface_sync_post_helpers import SERVER_KEY, post_interface_sync
    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
    from netbox_librenms_plugin.views.mixins import NOT_LINKED_MESSAGE

    ipv4_id, ipv6_id = 1350, 1351
    _point_plugin_at(settings, librenms_server.url)
    CustomField.objects.get(name="librenms_id").object_types.remove(ContentType.objects.get_for_model(Device))
    master = make_device(f"hidden-master-{writer}.example.com")
    master.primary_ip4 = ip_on(master, "198.18.35.10/24", "mgmt0")
    master.primary_ip6 = ip_on(master, "2001:db8:35::10/64", "mgmt1")
    master.save()
    member = make_device(f"visible-member-{writer}.example.com")
    make_virtual_chassis(f"hidden-master-{writer}-vc", master, member)
    member.refresh_from_db()
    assert mapping_owner(member) == master
    for address, librenms_id in (("198.18.35.10", ipv4_id), ("2001:db8:35::10", ipv6_id)):
        librenms_server.register(
            f"/api/v0/devices/{address}", {"status": "ok", "devices": [{"device_id": librenms_id}]}, method="GET"
        )
    user = make_user_with_perms(f"member-only-{writer}", [("view", Device)], constraints={"pk": member.pk})
    for action in ("view", "add", "change"):
        user = grant(user, action, Interface)
    client.force_login(user)

    if writer == "bulk-sync":
        response = post_interface_sync(client, member, [7], htmx=False, extra={"device_selection_7": str(member.pk)})
    else:
        response = client.post(
            reverse(
                "plugins:netbox_librenms_plugin:sync_interface_parent",
                kwargs={"object_type": "device", "object_id": member.pk},
            ),
            {"port_id": "11", "parent_port_id": "10", "server_key": SERVER_KEY},
        )
    shown = response.content.decode() + " ".join(str(message) for message in get_messages(response.wsgi_request))

    # The writer runs no discovery for the hidden master, so LibreNMS gets no lookup of its IPs.
    assert librenms_server.requests == []
    # The refusal is the one of a missing snapshot; it does not tell whether the hidden master has a link.
    assert NOT_LINKED_MESSAGE not in shown
    assert response.status_code in (302, 409)
    assert str(ipv4_id) not in shown
    assert str(ipv6_id) not in shown
    assert not Interface.objects.filter(device=member).exists()


@pytest.mark.django_db
def test_a_member_only_viewer_runs_no_discovery_for_the_hidden_master(client, librenms_server, settings):
    """The member page reads the master; a viewer who may not see the master runs no discovery, so nothing is stored."""
    from dcim.models import Device

    from netbox_librenms_plugin.tests.conftest import ip_on, make_virtual_chassis
    from netbox_librenms_plugin.tests.mapping_fixtures import mapping_summary
    from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

    _point_plugin_at(settings, librenms_server.url)
    master = make_device("hidden-master-page.example.com")
    master.primary_ip4 = ip_on(master, "198.18.36.10/24", "mgmt0")
    master.save()
    member = make_device("visible-member-page.example.com")
    make_virtual_chassis("hidden-master-page-vc", master, member)
    librenms_server.register(
        "/api/v0/devices/198.18.36.10", {"status": "ok", "devices": [{"device_id": 1360}]}, method="GET"
    )
    client.force_login(make_user_with_perms("member-only-page", [("view", Device)], constraints={"pk": member.pk}))

    response = client.get(reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[member.pk]))

    assert response.status_code == 200
    assert not [request for request in librenms_server.requests if request["path"].startswith("/api/v0/devices/")]
    assert mapping_summary(Device.objects.get(pk=master.pk)) == {}
    assert "1360" not in response.content.decode()
