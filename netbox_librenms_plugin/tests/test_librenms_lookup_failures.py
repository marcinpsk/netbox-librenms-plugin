"""
A failed LibreNMS lookup must say which failure it was.

A device that LibreNMS does not have, a device LibreNMS errors on, and a server that cannot be
reached are three different problems with three different fixes. Reporting all of them as
"device not found" sends the user to remove a custom field that is correct.
"""

from html import unescape

import pytest
from django.contrib.messages import get_messages
from django.urls import reverse

from netbox_librenms_plugin.tests.conftest import (
    configure_librenms_servers,
    make_device,
    make_superuser,
    make_vm,
)
from netbox_librenms_plugin.tests.mapping_fixtures import mapping_summary, seed_mapping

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


def _match_by_name(server, target, librenms_id):
    """Make the LibreNMS fake answer a lookup of *target* by its name with *librenms_id*."""
    server.register(
        f"/api/v0/devices/{target.name}",
        {"status": "ok", "devices": [{"device_id": librenms_id}]},
        method="GET",
    )


@pytest.mark.django_db
def test_the_sync_page_names_the_owner_of_a_matched_id_and_offers_no_link(client, librenms_server, settings):
    """A match that another object owns is shown with its owner, and nothing is stored."""
    server_key = _point_plugin_at(settings, librenms_server.url)
    owner = seed_mapping(make_device("librenms-conflict-owner"), server_key, own=CONFLICTING_DEVICE_ID)
    target = make_device("librenms-conflict-target.example.com")
    _match_by_name(librenms_server, target, CONFLICTING_DEVICE_ID)
    client.force_login(make_superuser("librenms-conflict-page-user"))

    response = client.get(reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[target.pk]))
    body = unescape(response.content.decode())

    assert response.status_code == 200
    assert response.context["link"]["state"] == "owned"
    assert response.context["link"]["token"] is None
    assert f"device '{owner.name}'" in body
    target.refresh_from_db()
    assert mapping_summary(target) == {}


@pytest.mark.django_db
def test_the_name_sync_ignores_a_stored_host_id_that_is_the_oob_controller_id(client, librenms_server, settings):
    """Older discovery could store the controller ID in both slots; the name sync must not copy the controller name."""
    from netbox_librenms_plugin.views.sync.device_fields import DEVICE_NOT_IN_LIBRENMS

    server_key = _point_plugin_at(settings, librenms_server.url)
    both_slots = {server_key: {"id": CONFLICTING_DEVICE_ID, "oob": {"id": CONFLICTING_DEVICE_ID, "type": "idrac"}}}
    # The writers refuse this shape, so only a raw seed stores it.
    target = seed_stored_mapping(make_device("librenms-own-is-oob-host"), both_slots, save=True)
    librenms_server.register(
        f"/api/v0/devices/{CONFLICTING_DEVICE_ID}",
        {
            "status": "ok",
            "devices": [{"device_id": CONFLICTING_DEVICE_ID, "hostname": "idrac-ctl", "sysName": "idrac-ctl"}],
        },
        method="GET",
    )
    client.force_login(make_superuser("librenms-own-is-oob-user"))

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:update_device_name", args=[target.pk]),
        {"server_key": server_key, "use_sysname": "on"},
    )
    target.refresh_from_db()

    assert response.status_code == 302
    assert target.name == "librenms-own-is-oob-host"
    assert stored_mapping_for_test(target) == both_slots
    assert [str(message) for message in get_messages(response.wsgi_request)] == [DEVICE_NOT_IN_LIBRENMS]
    assert f"/api/v0/devices/{CONFLICTING_DEVICE_ID}" not in {request["path"] for request in librenms_server.requests}


@pytest.mark.django_db
def test_a_vm_that_cannot_store_a_mapping_does_not_cache_a_device_s_oob_controller_id(
    client, librenms_server, settings
):
    """The cache fallback must refuse an ID that a Device owns, as the stored mapping does."""
    from dcim.models import Platform
    from django.contrib.contenttypes.models import ContentType
    from django.core.cache import cache
    from extras.models import CustomField
    from virtualization.models import VirtualMachine

    from netbox_librenms_plugin.librenms_api import librenms_id_cache_key
    from netbox_librenms_plugin.server_mappings import can_store_device_mapping

    server_key = _point_plugin_at(settings, librenms_server.url)
    owner = seed_mapping(
        make_device("librenms-vm-cache-oob-owner"), server_key, oob=CONFLICTING_DEVICE_ID, oob_type="idrac"
    )
    mapping_field = CustomField.objects.get(name="librenms_id")
    mapping_field.object_types.remove(ContentType.objects.get_for_model(VirtualMachine))
    vm = make_vm("librenms-vm-cache-target.example.com")
    assert not can_store_device_mapping(vm)
    cache.delete(librenms_id_cache_key(vm, server_key))
    Platform.objects.create(name="idrac", slug="idrac")
    librenms_server.register(
        f"/api/v0/devices/{vm.name}",
        {"status": "ok", "devices": [{"device_id": CONFLICTING_DEVICE_ID}]},
        method="GET",
    )
    librenms_server.device_info_response(device_id=CONFLICTING_DEVICE_ID, hostname="idrac-ctl", os="idrac")
    client.force_login(make_superuser("librenms-vm-cache-oob-user"))

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:update_vm_platform", args=[vm.pk]),
        {"server_key": server_key},
    )
    vm.refresh_from_db()

    assert response.status_code == 302
    assert vm.platform is None
    assert cache.get(librenms_id_cache_key(vm, server_key)) is None
    assert [str(message) for message in get_messages(response.wsgi_request)] == [
        f"LibreNMS ID {CONFLICTING_DEVICE_ID} is already assigned to device '{owner.name}'"
    ]


@pytest.mark.django_db
def test_a_vm_that_cannot_store_a_mapping_refuses_a_warm_cached_id_that_a_device_claims_later(
    client, librenms_server, settings
):
    """The VM cached the ID before a Device linked it as its OOB controller; the cache hit must refuse it too."""
    from dcim.models import Platform
    from django.contrib.contenttypes.models import ContentType
    from django.core.cache import cache
    from extras.models import CustomField
    from virtualization.models import VirtualMachine

    from netbox_librenms_plugin.librenms_api import librenms_id_cache_key
    from netbox_librenms_plugin.server_mappings import can_store_device_mapping

    server_key = _point_plugin_at(settings, librenms_server.url)
    mapping_field = CustomField.objects.get(name="librenms_id")
    mapping_field.object_types.remove(ContentType.objects.get_for_model(VirtualMachine))
    vm = make_vm("librenms-vm-warm-cache-target.example.com")
    assert not can_store_device_mapping(vm)
    cache_key = librenms_id_cache_key(vm, server_key)
    cache.set(cache_key, CONFLICTING_DEVICE_ID, timeout=300)
    owner = seed_mapping(
        make_device("librenms-vm-warm-cache-oob-owner"), server_key, oob=CONFLICTING_DEVICE_ID, oob_type="idrac"
    )
    Platform.objects.create(name="idrac", slug="idrac")
    librenms_server.register(
        f"/api/v0/devices/{vm.name}",
        {"status": "ok", "devices": [{"device_id": CONFLICTING_DEVICE_ID}]},
        method="GET",
    )
    librenms_server.device_info_response(device_id=CONFLICTING_DEVICE_ID, hostname="idrac-ctl", os="idrac")
    client.force_login(make_superuser("librenms-vm-warm-cache-user"))

    try:
        response = client.post(
            reverse("plugins:netbox_librenms_plugin:update_vm_platform", args=[vm.pk]),
            {"server_key": server_key},
        )
    finally:
        cache.delete(cache_key)
    vm.refresh_from_db()

    assert response.status_code == 302
    assert vm.platform is None
    assert [str(message) for message in get_messages(response.wsgi_request)] == [
        f"LibreNMS ID {CONFLICTING_DEVICE_ID} is already assigned to device '{owner.name}'"
    ]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url_name",
    ["update_device_name", "update_device_serial", "update_device_type", "update_device_platform"],
)
def test_the_device_field_handlers_refuse_an_unlinked_device_without_asking_librenms(
    client, librenms_server, settings, url_name
):
    """A device-field sync reads the stored link only, so a device that LibreNMS would match is still refused."""
    server_key = _point_plugin_at(settings, librenms_server.url)
    target = make_device("librenms-field-unlinked-target.example.com")
    _match_by_name(librenms_server, target, CONFLICTING_DEVICE_ID)
    client.force_login(make_superuser("librenms-field-unlinked-user"))

    response = client.post(
        reverse(f"plugins:netbox_librenms_plugin:{url_name}", args=[target.pk]),
        {"server_key": server_key},
    )
    rendered_messages = [str(message) for message in get_messages(response.wsgi_request)]

    assert response.status_code == 302
    assert rendered_messages == [f"Not linked to {server_key}."]
    assert librenms_server.requests == []
    target.refresh_from_db()
    assert mapping_summary(target) == {}


@pytest.mark.django_db
def test_a_match_owner_outside_the_view_scope_is_not_named(client, librenms_server, settings):
    """The owner search is unrestricted, so naming its result would disclose an unviewable object."""
    from dcim.models import Device

    from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

    server_key = _point_plugin_at(settings, librenms_server.url)
    owner = seed_mapping(make_device("librenms-hidden-conflict-owner"), server_key, own=CONFLICTING_DEVICE_ID)
    target = make_device("librenms-hidden-conflict-target.example.com")
    _match_by_name(librenms_server, target, CONFLICTING_DEVICE_ID)
    # Device view is constrained to the target, so this user cannot see the owner at all.
    viewer = make_user_with_perms("librenms-hidden-conflict-viewer", [("view", Device)], constraints={"pk": target.pk})
    client.force_login(viewer)

    response = client.get(reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[target.pk]))
    body = unescape(response.content.decode())

    assert response.status_code == 200
    assert response.context["link"]["state"] == "owned"
    assert owner.name not in body, "the page named an object this user may not view"


@pytest.mark.django_db
def test_a_match_of_an_id_with_two_owners_names_neither_and_offers_no_link(client, librenms_server, settings):
    """Two NetBox owners of one LibreNMS ID make the match owned; the page names no owner and no pk."""
    server_key = _point_plugin_at(settings, librenms_server.url)
    owner_a = seed_mapping(make_device("librenms-ambiguous-owner-a"), server_key, own=AMBIGUOUS_DEVICE_ID)
    owner_b = seed_mapping(make_device("librenms-ambiguous-owner-b"), server_key, own=AMBIGUOUS_DEVICE_ID)
    target = make_device("librenms-ambiguous-target.example.com")
    _match_by_name(librenms_server, target, AMBIGUOUS_DEVICE_ID)
    client.force_login(make_superuser("librenms-ambiguous-page-user"))

    response = client.get(reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[target.pk]))
    body = unescape(response.content.decode())

    assert response.status_code == 200
    assert response.context["link"]["state"] == "owned"
    assert response.context["link"]["token"] is None
    for owner in (owner_a, owner_b):
        assert owner.name not in body
        assert f"pk={owner.pk}" not in body


@pytest.mark.django_db
def test_a_location_update_of_an_unlinked_device_makes_no_librenms_request(client, librenms_server, settings):
    """A POST action on an unlinked device redirects with the refusal before any LibreNMS request."""
    server_key = _point_plugin_at(settings, librenms_server.url)
    target = make_device("librenms-action-unlinked-target.example.com")
    _match_by_name(librenms_server, target, CONFLICTING_DEVICE_ID)
    client.force_login(make_superuser("librenms-unlinked-action-user"))

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:update_device_location", args=[target.pk]),
        {"server_key": server_key},
    )

    assert response.status_code == 302
    assert [str(message) for message in get_messages(response.wsgi_request)] == [f"Not linked to {server_key}."]
    assert librenms_server.requests == []


@pytest.mark.django_db
@pytest.mark.parametrize(("object_type", "url_name"), [("device", "device_status_list"), ("vm", "vm_status_list")])
def test_status_lists_show_an_owned_match_without_naming_a_hidden_owner(
    client, librenms_server, settings, object_type, url_name
):
    """Two rows that match an owned ID show it as owned; the list names the owner only to a viewer of it."""
    from dcim.models import Device
    from virtualization.models import VirtualMachine

    from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

    server_key = _point_plugin_at(settings, librenms_server.url)
    prefix = f"duplicate-{object_type}-conflict"
    if object_type == "device":
        model, owner = (
            Device,
            seed_mapping(make_device("duplicate-device-owner"), server_key, own=CONFLICTING_DEVICE_ID),
        )
        targets = [make_device(f"{prefix}-{suffix}") for suffix in ("a", "b")]
    else:
        model, owner = VirtualMachine, make_vm("duplicate-vm-owner")
        seed_mapping(owner, server_key, own=CONFLICTING_DEVICE_ID, save=False)
        owner.save()
        targets = [make_vm(f"{prefix}-{suffix}") for suffix in ("a", "b")]
    for target in targets:
        _match_by_name(librenms_server, target, CONFLICTING_DEVICE_ID)
    viewer = make_user_with_perms(f"{prefix}-viewer", [("view", model)], constraints={"name__startswith": prefix})
    client.force_login(viewer)

    response = client.get(reverse(f"plugins:netbox_librenms_plugin:{url_name}"), {"q": prefix})
    rows = response.context["table"].link_rows

    assert response.status_code == 200
    assert [rows[target.pk].state for target in targets] == ["owned", "owned"]
    assert owner.name not in response.content.decode()


@pytest.mark.django_db
def test_a_cable_refresh_of_an_oob_only_device_reads_the_oob_rows_without_matching(
    client,
    librenms_server,
    settings,
):
    """An OOB link alone acquires cables; the host is not looked up, so a matching LibreNMS device is not asked."""
    oob_id = 1277
    server_key = _point_plugin_at(settings, librenms_server.url)
    target = seed_mapping(make_device("cable-oob-only-target.example.test"), server_key, oob=oob_id, oob_type="bmc")
    _match_by_name(librenms_server, target, CONFLICTING_DEVICE_ID)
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
    client.force_login(make_superuser("cable-oob-only-user"))

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:device_cable_sync", args=[target.pk]),
        {"server_key": server_key},
        headers={"HX-Request": "true"},
    )

    assert response.status_code == 200
    assert not any(request["path"] == f"/api/v0/devices/{target.name}" for request in librenms_server.requests)
    rows = [row.record for row in response.context["cable_sync"]["table"].rows]
    assert [(row["local_port"], row["remote_port"], row["remote_device"]) for row in rows] == [
        ("console0", "console1", "peer.example.test")
    ]
    target.refresh_from_db()
    assert mapping_summary(target) == {server_key: {"oob": oob_id, "oob_type": "bmc"}}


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
    assert stored_own_id(target, server_key) is None
    assert stored_mapping_for_test(target) == {server_key: {"oob": {"id": oob_id, "type": "bmc"}}}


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
    records = [row.record for row in response.context["table"].page.object_list]
    assert [record.pk for record in records] == ([device.pk] if matches else [])
    # Without a usable server the stored link state is unknown, not a state that a lookup found.
    assert all(record.librenms_status is None for record in records)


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
