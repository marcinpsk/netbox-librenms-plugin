"""End-to-end safety tests for LibreNMS IP address synchronization."""

import json
import re

from contextlib import contextmanager
from copy import deepcopy
from functools import partial
from threading import Barrier, BrokenBarrierError
from unittest.mock import patch

import netaddr
import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.db import close_old_connections, connection
from django.db.models.signals import post_save
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from ipam.models import IPAddress, VRF

from netbox_librenms_plugin import source_cache
from netbox_librenms_plugin.acquisition.registry import Resource
from netbox_librenms_plugin.mapping_owner import MISPLACED_MESSAGE
from netbox_librenms_plugin.server_mappings import read_mapping
from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab
from netbox_librenms_plugin.tests.conftest import (
    _PORT_KEYS_UNSET,
    make_device,
    make_interface,
    make_ip,
    make_superuser,
    make_virtual_chassis_members,
    make_vm,
    run_in_threads,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.source_snapshot_helpers import (
    ip_address_row,
    seed_interfaces_snapshot,
    seed_ip_snapshot,
)
from netbox_librenms_plugin.utils import advisory_lock_key
from netbox_librenms_plugin.views.sync.ip_addresses import _ip_host_lock_identity
from netbox_librenms_plugin.tests.view_test_helpers import (
    announced_refresh_failure,
    answers_in_place,
    with_shown,
    assert_update_logged,
    grant,
    ip_tab,
    make_request,
    make_user_with_perms,
    make_view,
    read_ip_row,
    select_ip_rows,
    submit_ip_selection,
    sync_ip_row,
    write_ip_rows,
)

HTMX = {"HTTP_HX_REQUEST": "true"}


@pytest.mark.django_db
class TestIPAddressTableSelectionColumn:
    """
    identify_ip_sync_rows leaves row_id None for a duplicate address with no usable port_id.

    ToggleColumn passes default="" and django-tables2 substitutes a column default whenever the
    accessor resolves to None, so render() never runs and the cell carries no <input> at all.
    That is what keeps the row unselectable, by click and by select-all alike, so the cell must
    stay empty rather than gain a valueless checkbox.
    """

    @staticmethod
    def _rendered_rows(rows):
        from netbox_librenms_plugin.tables.ipaddresses import IPAddressTable
        from netbox_librenms_plugin.utils import identify_ip_sync_rows

        table = IPAddressTable(identify_ip_sync_rows(rows, ()))
        return [row.get_cell("selection") for row in table.rows]

    @staticmethod
    def _row(address, port_id):
        return {
            "ip_with_mask": address,
            "ip_address": address.split("/")[0],
            "prefix_length": int(address.split("/")[1]),
            "port_id": port_id,
            "device": "dup-device",
            "device_url": "/dcim/devices/1/",
            "interface_name": "Ethernet1",
            "vrf_id": None,
            "vrfs": [],
        }

    def test_an_unidentifiable_duplicate_row_renders_no_checkbox_at_all(self):
        """Both rows share an address and neither has a usable port_id, so row_id is None."""
        cells = self._rendered_rows([self._row("192.0.2.10/24", None), self._row("192.0.2.10/24", None)])

        assert len(cells) == 2
        for cell in cells:
            assert cell == "", f"an unselectable row must render no input: {cell!r}"
            assert "<input" not in cell

    def test_an_identifiable_row_stays_selectable(self):
        """The guard must not disable rows the view can actually resolve."""
        cells = self._rendered_rows([self._row("192.0.2.11/24", 7001)])

        assert len(cells) == 1
        assert 'value="192.0.2.11/24"' in cells[0], f"a resolvable row must carry its row_id: {cells[0]!r}"

    def test_distinguishable_duplicates_stay_selectable(self):
        """Duplicates with usable port_ids get distinct row_ids and remain selectable."""
        cells = self._rendered_rows([self._row("192.0.2.12/24", 7002), self._row("192.0.2.12/24", 7003)])

        assert len(cells) == 2
        for cell, port_id in zip(cells, (7002, 7003), strict=True):
            assert f'value="192.0.2.12/24@{port_id}"' in cell, f"duplicate must carry its port id: {cell!r}"


@contextmanager
def _receiver_parses_the_saved_ip_address():
    """Connect a post_save receiver that parses IPAddress.address the way netbox-dns IPAM sync does."""

    def parse_address(sender, instance, **kwargs):
        netaddr.IPAddress(instance.address)  # raises on a str CIDR, accepts a netaddr.IPNetwork

    post_save.connect(parse_address, sender=IPAddress, dispatch_uid="test-parse-saved-ip-address")
    try:
        yield
    finally:
        post_save.disconnect(sender=IPAddress, dispatch_uid="test-parse-saved-ip-address")


def _serve_librenms_ip_response(server, address, prefix_length, *, device_name="ip-prefix-device", port_id=7001):
    """Serve one LibreNMS device IP row over loopback HTTP."""
    _serve_librenms_ip_rows(
        server,
        [{"address": address, "prefix_length": prefix_length, "port_id": port_id, "interface": "Ethernet1"}],
        device_name=device_name,
    )


def _serve_librenms_ip_rows(server, rows, *, device_name, management_ip="198.18.0.254"):
    """Serve a complete LibreNMS device IP snapshot over loopback HTTP."""
    server.register_device_row(device_name, 42, ip=management_ip, hostname=device_name)
    server.register(
        "/api/v0/devices/42/ip",
        {
            "status": "ok",
            "addresses": [
                {
                    "port_id": row["port_id"],
                    "ip_address": row["address"],
                    "prefix_length": row["prefix_length"],
                }
                for row in rows
            ],
        },
    )
    server.register("/api/v0/poller_group", {"status": "ok", "get_poller_group": []})
    device_ports = _device_ports(rows)
    for port in device_ports:
        server.register(f"/api/v0/ports/{port['port_id']}", {"status": "ok", "port": [port]})
    # A real LibreNMS serves both: the per-port route above and the device's whole port list, which
    # is where the IP tab reads each row's interface name from.
    server.register("/api/v0/devices/42/ports", {"status": "ok", "ports": device_ports})
    server.register(
        "/api/v0/devices/42",
        {"status": "ok", "devices": [{"device_id": 42, "ip": management_ip}]},
    )


def _ip_row(address, port_id, interface, prefix_length=24, **port_fields):
    """Return one source row in the shape ``_serve_librenms_ip_rows`` and ``_seed_ip_rows`` take."""
    return {
        "address": address,
        "prefix_length": prefix_length,
        "port_id": port_id,
        "interface": interface,
        "port_fields": port_fields,
    }


def _device_ports(rows):
    """Return the LibreNMS port record of each port that *rows* name, as ``/devices/{id}/ports`` serves it."""
    ports = {}
    for row in rows:
        ports.setdefault(
            row["port_id"],
            {
                **_PORT_KEYS_UNSET,
                "port_id": row["port_id"],
                "ifName": row["interface"],
                "ifDescr": row["interface"],
                **row.get("port_fields", {}),
            },
        )
    return list(ports.values())


def _seed_ip_rows(device, rows):
    """Store the IP snapshot that a refresh of *rows* stores; the device record holds no management IP."""
    seed_ip_snapshot(
        device,
        [ip_address_row(row["address"], row["port_id"], row["prefix_length"]) for row in rows],
        _device_ports(rows),
    )


def _hidden_form_inputs(html):
    """
    Return a rendered form's hidden inputs by name, as a browser would submit them.

    Repeated names collapse, so use this only where one value per name is expected.
    """
    import re

    inputs = {}
    for tag in re.findall(r"<input\b[^>]*>", html):
        attributes = dict(re.findall(r'([\w-]+)="([^"]*)"', tag))
        if attributes.get("type") == "hidden" and "name" in attributes:
            inputs[attributes["name"]] = attributes.get("value", "")
    return inputs


def _configure_test_server(settings):
    """Configure one deterministic LibreNMS server without discarding other plugin settings."""
    plugin_config = deepcopy(settings.PLUGINS_CONFIG)
    configured = plugin_config["netbox_librenms_plugin"].get("servers", {}).get("default", {})
    if not str(configured.get("librenms_url", "")).startswith("http://127.0.0.1:"):
        configured = {"librenms_url": "https://librenms.example.com", "api_token": "test-token"}
    plugin_config["netbox_librenms_plugin"]["servers"] = {"default": configured}
    settings.PLUGINS_CONFIG = plugin_config


def _message_texts(response):
    """Return messages emitted by one real client request."""
    return [str(message) for message in get_messages(response.wsgi_request)]


def _refresh_ip_snapshot(client, device, address, prefix_length, live_librenms):
    """Refresh one IP row through the real view and cache pipeline."""
    refresh_url = reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[device.pk])
    _serve_librenms_ip_response(live_librenms.server, address, prefix_length, device_name=device.name)
    return client.post(
        refresh_url,
        {"server_key": "default", "interface_name_field": "ifName"},
        HTTP_HX_REQUEST="true",
    )


class _IPHostLookupBarrier:
    """Pause concurrent requests after their first destination-host lookup."""

    def __init__(self, barrier):
        self.barrier = barrier
        self.lookup_seen = False

    def __call__(self, execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if (
            not self.lookup_seen
            and sql.lstrip().upper().startswith("SELECT")
            and 'FROM "ipam_ipaddress"' in sql
            and "HOST(" in sql.upper()
        ):
            self.lookup_seen = True
            try:
                self.barrier.wait(timeout=0.25)
            except BrokenBarrierError:
                # The other request waits for the advisory lock. This short pause
                # keeps both requests active without consuming the lock budget.
                pass
        return result


class _FirstHostAdvisoryBarrier:
    """Rendezvous concurrent bulk syncs before each request's first host lock; the draft's own lock does not count."""

    def __init__(self, barrier, host_lock_keys):
        self.barrier = barrier
        self.host_lock_keys = host_lock_keys
        self.lock_seen = False

    def __call__(self, execute, sql, params, many, context):
        if not self.lock_seen and "pg_advisory_xact_lock" in sql and params[0] in self.host_lock_keys:
            self.lock_seen = True
            try:
                self.barrier.wait(timeout=1)
            except BrokenBarrierError:
                pass
        return execute(sql, params, many, context)


def _sync_cached_ip(device_pk, user_pk, draft, lookup_wrapper):
    """Submit the user's draft, which selects one cached IP row, through the public sync endpoint."""
    close_old_connections()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '30s'")
            cursor.execute("SET statement_timeout = '45s'")
        thread_client = Client()
        thread_client.force_login(get_user_model().objects.get(pk=user_pk))
        url = reverse(
            "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
            kwargs={"object_type": "device", "pk": device_pk},
        )
        with connection.execute_wrapper(lookup_wrapper):
            response = thread_client.post(url, {"server_key": "default", **draft})
        return response.status_code
    finally:
        connection.close()


def _sync_cached_ips(device_pk, user_pk, draft, lock_wrapper):
    """Submit the user's draft of cached IP rows as one bulk request through the public sync endpoint."""
    close_old_connections()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '30s'")
            cursor.execute("SET statement_timeout = '45s'")
        thread_client = Client()
        thread_client.force_login(get_user_model().objects.get(pk=user_pk))
        url = reverse(
            "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
            kwargs={"object_type": "device", "pk": device_pk},
        )
        with connection.execute_wrapper(lock_wrapper):
            response = thread_client.post(url, {"server_key": "default", **draft})
        return response.status_code, _message_texts(response)
    finally:
        connection.close()


@pytest.mark.django_db(
    transaction=True,
    available_apps=[app.name for app in apps.get_app_configs()],
)
def test_concurrent_global_ip_sync_creates_one_address(settings):
    """Two requests for one global host must not create duplicate IP rows."""

    _configure_test_server(settings)
    user = make_superuser("global-ip-concurrency-user")
    row_id = "198.18.20.10/24"
    devices = [
        seed_mapping(make_device("global-ip-device-a"), "default", own=42),
        seed_mapping(make_device("global-ip-device-b"), "default", own=43),
    ]
    for port_id, device in enumerate(devices, start=7040):
        interface = make_interface(device, "Ethernet1", iface_type="1000base-t")
        seed_mapping(interface, own=port_id)
        _seed_ip_rows(device, [_ip_row("198.18.20.10", port_id, "Ethernet1")])

    selecting_client = Client()
    selecting_client.force_login(user)
    drafts = [select_ip_rows(selecting_client, device, [row_id]) for device in devices]
    lookup_barrier = Barrier(2, timeout=10)
    lookup_wrappers = [_IPHostLookupBarrier(lookup_barrier) for _device in devices]
    first_owners = []

    def record_first_owner(sender, instance, created, **kwargs):
        if created:
            first_owners.append(instance.assigned_object_id)

    post_save.connect(record_first_owner, sender=IPAddress, dispatch_uid="global-ip-first-owner")
    try:
        statuses = run_in_threads(
            *(
                partial(_sync_cached_ip, device.pk, user.pk, draft, wrapper)
                for device, draft, wrapper in zip(devices, drafts, lookup_wrappers, strict=True)
            ),
            barriers=(lookup_barrier,),
            timeout=60,
        )
    finally:
        post_save.disconnect(dispatch_uid="global-ip-first-owner", sender=IPAddress)

    # The second request finds the address that the first one created, which its user did not approve.
    assert sorted(statuses) == [302, 302]
    assert all(wrapper.lookup_seen for wrapper in lookup_wrappers)
    (address,) = IPAddress.objects.filter(address__net_host="198.18.20.10", vrf=None)
    # The second request leaves the address on the interface of the request that created it.
    assert len(first_owners) == 1
    assert address.assigned_object_id == first_owners[0]


@pytest.mark.django_db(
    transaction=True,
    available_apps=[app.name for app in apps.get_app_configs()],
)
def test_concurrent_bulk_ip_sync_orders_host_locks_before_interface_scope(settings):
    """Opposite bulk orders must not deadlock on host and Device locks."""

    _configure_test_server(settings)
    # One draft per user, so each request claims its own selection order.
    users = [
        get_user_model().objects.create(username=f"bulk-ip-lock-order-user-{index}", is_superuser=True, is_active=True)
        for index in range(2)
    ]
    device = seed_mapping(make_device("bulk-ip-lock-order-device"), "default", own=42)
    interfaces = [
        make_interface(device, "Ethernet1", iface_type="1000base-t"),
        make_interface(device, "Ethernet2", iface_type="1000base-t"),
    ]
    for port_id, interface in zip((7041, 7042), interfaces, strict=True):
        seed_mapping(interface, own=port_id)

    _seed_ip_rows(device, [_ip_row("198.18.22.10", 7041, "Ethernet1"), _ip_row("198.18.22.11", 7042, "Ethernet2")])

    barrier = Barrier(2, timeout=10)
    row_ids = ["198.18.22.10/24", "198.18.22.11/24"]
    host_lock_keys = {advisory_lock_key(_ip_host_lock_identity(netaddr.IPNetwork(row_id), None)) for row_id in row_ids}
    wrappers = [_FirstHostAdvisoryBarrier(barrier, host_lock_keys) for _ in range(2)]
    drafts = []
    for user, selected in zip(users, (row_ids, list(reversed(row_ids))), strict=True):
        selecting_client = Client()
        selecting_client.force_login(user)
        drafts.append(select_ip_rows(selecting_client, device, selected))
    outcomes = run_in_threads(
        *(
            partial(_sync_cached_ips, device.pk, user.pk, draft, wrapper)
            for user, draft, wrapper in zip(users, drafts, wrappers, strict=True)
        ),
        barriers=(barrier,),
        timeout=60,
    )

    assert [status for status, _messages in outcomes] == [302, 302]
    assert all(not any("Failed to sync" in message for message in messages) for _, messages in outcomes)
    assert all(wrapper.lock_seen for wrapper in wrappers)
    assert IPAddress.objects.filter(address__in=row_ids, vrf=None).count() == 2


@pytest.mark.django_db
@pytest.mark.parametrize(
    "address",
    ["198.18.8.10/24", "2001:db8:8::10/64"],
)
def test_device_import_host_match_accepts_prefixed_management_addresses(address):
    """Device import must compare the canonical host while retaining VRF-independent matching."""
    from netbox_librenms_plugin.import_utils.device_operations import resolve_device_by_host_ip

    family = "ipv6" if ":" in address else "ipv4"
    device = make_device(f"prefixed-import-{family}")
    interface = make_interface(device, "Ethernet1", iface_type="1000base-t")
    IPAddress.objects.create(address=address, assigned_object=interface)

    matched, ambiguous, _rows = resolve_device_by_host_ip(address)

    assert matched == device
    assert ambiguous is False


@pytest.mark.django_db
def test_add_as_oob_gives_the_created_ip_a_netaddr_address(client, live_librenms):
    """A post_save receiver that parses the address, as netbox-dns IPAM sync does, must see a netaddr value."""
    device = make_device("oob-netaddr-host", serial="OOB-NETADDR-1")
    interface = make_interface(device, "iDRAC", iface_type="1000base-t")
    live_librenms.server.device_info_response(
        device_id=5302,
        hostname="oob-netaddr-host-idrac",
        hardware="iDRAC9",
        os="idrac",
        serial="OOB-NETADDR-1",
        ip="198.18.31.5",
    )
    client.force_login(make_superuser("oob-netaddr-user"))

    with _receiver_parses_the_saved_ip_address():
        response = client.post(
            reverse("plugins:netbox_librenms_plugin:device_add_as_oob", args=[5302]),
            with_shown(
                client,
                5302,
                {"existing_device_id": str(device.pk), "server_key": "default", "oob_interface_id": str(interface.pk)},
            ),
            HTTP_HX_REQUEST="true",
        )

    assert response.status_code == 200
    device.refresh_from_db()
    assert str(device.oob_ip.address) == "198.18.31.5/32"
    assert device.oob_ip.assigned_object == interface


@pytest.mark.django_db
def test_add_as_oob_accepts_a_primary_ip_match_without_a_serial(client, live_librenms):
    device = make_device("oob-ip-match-host")
    interface = make_interface(device, "iDRAC", iface_type="1000base-t")
    device.oob_ip = make_ip("198.18.32.5/32", assigned_object=interface)
    device.save()
    live_librenms.server.device_info_response(
        device_id=5303,
        hostname="oob-ip-match-controller",
        hardware="iDRAC9",
        os="idrac",
        serial="",
        ip="198.18.32.5",
    )
    client.force_login(make_superuser("oob-ip-match-user"))

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:device_add_as_oob", args=[5303]),
        with_shown(
            client,
            5303,
            {"existing_device_id": str(device.pk), "server_key": "default", "oob_interface_id": str(interface.pk)},
        ),
        HTTP_HX_REQUEST="true",
    )

    assert response.status_code == 200
    device.refresh_from_db()
    assert read_mapping(device).oob_id("default") == 5303
    assert device.oob_ip.assigned_object == interface


@pytest.mark.parametrize(
    "address",
    ["198.18.10.10/24", "2001:db8:10::10/64"],
)
def test_device_name_preserves_prefixed_ip_literals(address):
    """Domain stripping must not truncate a prefixed IP literal as if it were a hostname."""
    from netbox_librenms_plugin.import_utils.device_operations import _determine_device_name

    assert _determine_device_name({"hostname": address}, strip_domain=True) == address


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("device_name", "librenms_address", "prefix_length", "expected_address"),
    [
        ("ip-prefix-v4", "198.18.0.10/24", 24, "198.18.0.10/24"),
        ("ip-prefix-v6", "2001:db8:1::10/64", 64, "2001:db8:1::10/64"),
    ],
)
def test_refresh_and_sync_accepts_an_already_prefixed_address(
    client, settings, live_librenms, device_name, librenms_address, prefix_length, expected_address
):
    """The refresh must not append a second prefix to an already-prefixed address."""
    _configure_test_server(settings)

    device = seed_mapping(make_device(device_name), "default", own=42)
    interface = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(interface, "default", own=7001)
    client.force_login(make_superuser("ip-prefix-user"))

    refresh_response = _refresh_ip_snapshot(client, device, librenms_address, prefix_length, live_librenms)

    assert refresh_response.status_code == 200
    assert source_cache.read(device, Resource.IP_ADDRESSES, "default") is not None, refresh_response.content.decode()
    (row,) = list(refresh_response.context["ip_sync"]["table"].data)
    assert row["ip_with_mask"] == expected_address
    state = cache.get(SyncCacheConsistency(device).state_key(SyncTab.IP_ADDRESSES, "default"))
    assert state is not None
    assert state["state"] == "ready"

    sync_response = submit_ip_selection(client, device, [expected_address])

    assert sync_response.status_code == 302
    synced = IPAddress.objects.get(address=expected_address, vrf=None)
    assert synced.assigned_object == interface


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("tag", "binding", "matches"),
    [
        ("ip-name-other-port", "default", False),
        ("ip-name-unbound", None, True),
        ("ip-name-other-server", "secondary", True),
    ],
)
def test_a_same_name_interface_bound_to_another_port_does_not_take_the_ip(
    client, settings, live_librenms, tag, binding, matches
):
    """Port 7001 has no bound interface, so only the name Ethernet1 can match the row."""
    _configure_test_server(settings)
    device = seed_mapping(make_device(tag), "default", own=42)
    interface = make_interface(device, "Ethernet1", iface_type="1000base-t")
    if binding is not None:
        seed_mapping(interface, binding, own=7999)
    client.force_login(make_superuser(f"{tag}-user"))
    assert _refresh_ip_snapshot(client, device, "198.18.40.10", 24, live_librenms).status_code == 200

    render_response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk]),
        {"tab": "ipaddresses", "server_key": "default"},
    )
    table = render_response.context["ip_sync"]["table"]
    (row,) = list(table.data)
    table_html = table.as_html(render_response.wsgi_request)
    sync_response = submit_ip_selection(client, device, ["198.18.40.10/24"])

    assert sync_response.status_code == 302
    synced = IPAddress.objects.filter(address="198.18.40.10/24").first()
    if matches:
        assert synced.assigned_object == interface
    else:
        assert synced is None
        assert "Skipped (no matching NetBox interface): 198.18.40.10/24" in " ".join(_message_texts(sync_response))
    assert (row.get("interface_url") == interface.get_absolute_url()) is matches
    assert (interface.get_absolute_url() in table_html) is matches


@pytest.mark.django_db
def test_refresh_rejects_conflicting_embedded_and_separate_prefixes(client, settings, live_librenms):
    """Contradictory LibreNMS prefix evidence must not produce a syncable cache entry."""
    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-prefix-conflict"), "default", own=42)
    make_interface(device, "Ethernet1", iface_type="1000base-t")
    client.force_login(make_superuser("ip-prefix-conflict-user"))

    refresh_url = reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[device.pk])
    _serve_librenms_ip_response(live_librenms.server, "198.18.1.10/25", 24, device_name=device.name)
    response = client.post(
        refresh_url,
        {"server_key": "default", "interface_name_field": "ifName"},
        HTTP_HX_REQUEST="true",
    )

    assert response.status_code == 200
    assert b"Failed to fetch IP addresses from LibreNMS" in response.content
    assert source_cache.read(device, Resource.IP_ADDRESSES, "default") is None
    state = cache.get(SyncCacheConsistency(device).state_key(SyncTab.IP_ADDRESSES, "default"))
    assert state is not None
    assert state["state"] == "refresh_failed"
    announced_refresh_failure(response, device, SyncTab.IP_ADDRESSES, "default")
    assert not IPAddress.objects.filter(address="198.18.1.10/25").exists()


@pytest.mark.django_db
def test_sync_requires_confirmation_before_reassigning_an_ip_in_the_same_vrf(client, settings, live_librenms):
    """A selected row must not silently take an IP from another interface."""
    _configure_test_server(settings)

    device = seed_mapping(make_device("ip-reassignment-conflict"), "default", own=42)
    target_interface = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(target_interface, "default", own=7001)
    current_interface = make_interface(device, "Ethernet2", iface_type="1000base-t")
    existing = IPAddress.objects.create(
        address="198.18.2.10/24",
        assigned_object=current_interface,
        status="active",
    )
    client.force_login(make_superuser("ip-reassignment-conflict-user"))

    refresh_response = _refresh_ip_snapshot(client, device, "198.18.2.10", 24, live_librenms)

    assert refresh_response.status_code == 200

    sync_response = submit_ip_selection(client, device, ["198.18.2.10/24"], headers=HTMX)

    assert sync_response.status_code == 200
    assert b"Confirm IP address changes" in sync_response.content
    existing.refresh_from_db()
    assert existing.assigned_object == current_interface
    assert existing.assigned_object != target_interface


@pytest.mark.django_db
def test_native_ip_conflict_response_renders_a_complete_page(client, settings, live_librenms):
    """A native form submission must not replace the browser document with an HTMX fragment."""
    _configure_test_server(settings)
    device = seed_mapping(make_device("native-ip-conflict"), "default", own=42)
    target_interface = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(target_interface, "default", own=7001)
    existing_interface = make_interface(device, "Ethernet2", iface_type="1000base-t")
    existing = IPAddress.objects.create(address="198.18.2.20/24", assigned_object=existing_interface)
    client.force_login(make_superuser("native-ip-conflict-user"))
    assert _refresh_ip_snapshot(client, device, "198.18.2.20", 24, live_librenms).status_code == 200

    response = submit_ip_selection(client, device, ["198.18.2.20/24"])

    assert response.status_code == 200
    assert any(
        template.name == "netbox_librenms_plugin/ip_address_conflicts_page.html" for template in response.templates
    )
    assert b"Confirm IP address changes" in response.content
    existing.refresh_from_db()
    assert existing.assigned_object == existing_interface


def _active_tab_urls(response):
    """Return the href of every active link in the object tab bar of a full page."""
    html = response.content.decode()
    tab_bar = re.search(r'<ul class="nav nav-tabs".*?</ul>', html, re.S).group(0)
    links = re.findall(r"<a\s[^>]*>", tab_bar)
    return [
        re.search(r'href="([^"]*)"', link).group(1)
        for link in links
        if "active" in re.search(r'class="([^"]*)"', link).group(1).split()
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("object_type", ["device", "virtualmachine"])
def test_native_ip_conflict_page_marks_the_sync_tab_active(client, settings, live_librenms, object_type):
    """The full IP conflict page belongs to the LibreNMS Sync tab of its device or VM."""
    from virtualization.models import VMInterface

    _configure_test_server(settings)
    if object_type == "device":
        obj = make_device("ip-conflict-tabbar")
        target = make_interface(obj, "Ethernet1", iface_type="1000base-t")
        holder = make_interface(obj, "Ethernet2", iface_type="1000base-t")
        refresh_name, sync_tab_name = "device_ipaddress_sync", "dcim:device_librenms_sync"
    else:
        obj = make_vm("ip-conflict-tabbar-vm")
        target = VMInterface.objects.create(virtual_machine=obj, name="Ethernet1")
        holder = VMInterface.objects.create(virtual_machine=obj, name="Ethernet2")
        refresh_name, sync_tab_name = "vm_ipaddress_sync", "virtualization:virtualmachine_librenms_sync"
    seed_mapping(obj, "default", own=42)
    seed_mapping(target, "default", own=7001)
    IPAddress.objects.create(address="198.18.2.30/24", assigned_object=holder)
    client.force_login(make_superuser(f"ip-conflict-tabbar-{object_type}"))
    rows = [{"address": "198.18.2.30", "prefix_length": 24, "port_id": 7001, "interface": "Ethernet1"}]
    _serve_librenms_ip_rows(live_librenms.server, rows, device_name=obj.name)
    refresh_url = reverse(f"plugins:netbox_librenms_plugin:{refresh_name}", args=[obj.pk])
    refresh = client.post(
        refresh_url, {"server_key": "default", "interface_name_field": "ifName"}, HTTP_HX_REQUEST="true"
    )
    assert refresh.status_code == 200

    response = submit_ip_selection(client, obj, ["198.18.2.30/24"])

    assert any(template.name.endswith("ip_address_conflicts_page.html") for template in response.templates)
    assert _active_tab_urls(response) == [reverse(sync_tab_name, kwargs={"pk": obj.pk})]


@pytest.mark.django_db
def test_bulk_sync_applies_safe_rows_and_forces_only_selected_conflicts(client, settings, live_librenms):
    """A bulk request must apply safe rows and retain unselected conflicts unchanged."""
    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-bulk-conflicts"), "default", own=42)
    target_one = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(target_one, "default", own=7001)
    target_two = make_interface(device, "Ethernet2", iface_type="1000base-t")
    seed_mapping(target_two, "default", own=7002)
    target_three = make_interface(device, "Ethernet3", iface_type="1000base-t")
    seed_mapping(target_three, "default", own=7003)
    current_one = make_interface(device, "Ethernet4", iface_type="1000base-t")
    current_two = make_interface(device, "Ethernet5", iface_type="1000base-t")
    existing_one = IPAddress.objects.create(address="198.18.5.10/24", assigned_object=current_one)
    existing_two = IPAddress.objects.create(address="198.18.5.11/24", assigned_object=current_two)
    rows = [
        {"address": "198.18.5.10", "prefix_length": 24, "port_id": 7001, "interface": "Ethernet1"},
        {"address": "198.18.5.11", "prefix_length": 24, "port_id": 7002, "interface": "Ethernet2"},
        {"address": "198.18.5.12", "prefix_length": 24, "port_id": 7003, "interface": "Ethernet3"},
    ]
    client.force_login(make_superuser("ip-bulk-conflicts-user"))
    refresh_url = reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[device.pk])
    _serve_librenms_ip_rows(live_librenms.server, rows, device_name=device.name)
    refresh_response = client.post(
        refresh_url,
        {"server_key": "default", "interface_name_field": "ifName"},
        HTTP_HX_REQUEST="true",
    )
    assert refresh_response.status_code == 200

    sync_url = reverse(
        "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
        kwargs={"object_type": "device", "pk": device.pk},
    )
    conflict_response = submit_ip_selection(
        client, device, ["198.18.5.10/24", "198.18.5.11/24", "198.18.5.12/24"], headers=HTMX
    )

    assert conflict_response.status_code == 200
    conflicts = conflict_response.context["conflicts"]
    assert [conflict["row_id"] for conflict in conflicts] == ["198.18.5.10/24", "198.18.5.11/24"]
    safe = IPAddress.objects.get(address="198.18.5.12/24", vrf=None)
    assert safe.assigned_object == target_three
    existing_one.refresh_from_db()
    existing_two.refresh_from_db()
    assert existing_one.assigned_object == current_one
    assert existing_two.assigned_object == current_two

    force_response = client.post(
        sync_url,
        {
            "server_key": "default",
            "force_conflict": conflicts[0]["row_id"],
            "conflict_intent": [conflict["intent"] for conflict in conflicts],
        },
        HTTP_HX_REQUEST="true",
    )

    assert force_response.status_code == 200
    existing_one.refresh_from_db()
    existing_two.refresh_from_db()
    assert existing_one.assigned_object == target_one
    assert existing_two.assigned_object == current_two


@pytest.mark.django_db
def test_confirmation_replays_create_missing_when_the_target_name_turns_ambiguous(client, settings, live_librenms):
    """The confirmation form must replay the create-missing choice, or a newly ambiguous name skips the row."""
    from dcim.models import Interface

    _configure_test_server(settings)
    _chassis, members = make_virtual_chassis_members("ip-conflict-vc", count=3)
    page_device, target_device, sibling = members
    seed_mapping(page_device, "default", own=42)
    # The signed target: an unbound sibling interface, unambiguous by name while the intent is built.
    target = make_interface(target_device, "Ethernet2/1", iface_type="1000base-t")
    holder = make_interface(page_device, "Ethernet1/9", iface_type="1000base-t")
    existing = IPAddress.objects.create(address="198.18.31.10/24", assigned_object=holder)
    rows = [
        {
            "address": "198.18.31.10",
            "prefix_length": 24,
            "port_id": 7101,
            "interface": "Ethernet2/1",
            "port_fields": {"ifType": "ethernetCsmacd"},
        }
    ]
    client.force_login(make_superuser("ip-conflict-vc-user"))
    refresh_url = reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[page_device.pk])
    _serve_librenms_ip_rows(live_librenms.server, rows, device_name=page_device.name)
    assert (
        client.post(
            refresh_url,
            {"server_key": "default", "interface_name_field": "ifName"},
            HTTP_HX_REQUEST="true",
        ).status_code
        == 200
    )

    sync_url = reverse(
        "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
        kwargs={"object_type": "device", "pk": page_device.pk},
    )
    conflict_response = submit_ip_selection(
        client, page_device, ["198.18.31.10/24"], headers=HTMX, **{"create-missing-interfaces-toggle": "on"}
    )
    assert conflict_response.status_code == 200
    conflicts = conflict_response.context["conflicts"]
    assert [conflict["row_id"] for conflict in conflicts] == ["198.18.31.10/24"]

    # A second member gains the same interface name, so the name map turns ambiguous and
    # _match_interface alone can no longer resolve the interface the intent already signed.
    make_interface(sibling, "Ethernet2/1", iface_type="1000base-t")

    # Submit exactly what the rendered form carries, the way a browser would.
    hidden = _hidden_form_inputs(conflict_response.content.decode())
    force_response = client.post(
        sync_url,
        {**hidden, "force_conflict": conflicts[0]["row_id"]},
        HTTP_HX_REQUEST="true",
    )

    assert force_response.status_code == 200
    # resolve_or_create_interface_from_port recovers the signed interface itself, so its PK still
    # satisfies the intent and the confirmed move lands on it.
    existing.refresh_from_db()
    assert existing.assigned_object == target
    assert Interface.objects.filter(device=target_device, name="Ethernet2/1").count() == 1


@pytest.mark.django_db
def test_row_action_syncs_only_its_ip_when_another_row_is_checked(client, settings, live_librenms):
    """A row action must not submit unrelated bulk selections from the outer form."""
    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-row-action"), "default", own=42)
    first_interface = make_interface(device, "Ethernet1", iface_type="1000base-t")
    second_interface = make_interface(device, "Ethernet2", iface_type="1000base-t")
    seed_mapping(first_interface, "default", own=7030)
    seed_mapping(second_interface, "default", own=7031)
    rows = [
        {
            "address": "198.18.30.10",
            "prefix_length": 24,
            "port_id": 7030,
            "interface": "Ethernet1",
        },
        {
            "address": "198.18.31.10",
            "prefix_length": 24,
            "port_id": 7031,
            "interface": "Ethernet2",
        },
    ]
    client.force_login(make_superuser("ip-row-action-user"))
    refresh_url = reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[device.pk])
    _serve_librenms_ip_rows(live_librenms.server, rows, device_name=device.name)
    refresh_response = client.post(
        refresh_url,
        {"server_key": "default", "interface_name_field": "ifName"},
        HTTP_HX_REQUEST="true",
    )

    assert refresh_response.status_code == 200
    rendered = refresh_response.content.decode()
    assert 'name="sync_one" value="198.18.31.10/24"' in rendered
    # The other row is selected in the draft; the row action leaves it there.
    select_ip_rows(client, device, ["198.18.30.10/24"])
    response = sync_ip_row(client, device, "198.18.31.10/24")

    assert response.status_code == 302
    assert not IPAddress.objects.filter(address="198.18.30.10/24").exists()
    assert IPAddress.objects.get(address="198.18.31.10/24").assigned_object == second_interface


@pytest.mark.django_db
def test_create_missing_interfaces_materializes_one_interface_for_bulk_ip_rows(client, settings, live_librenms):
    """Bulk IP sync must create one shared termination for rows on the same missing port."""
    from dcim.models import Interface

    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-create-missing-interface"), "default", own=42)
    blue = VRF.objects.create(name="Create Missing Blue")
    rows = [
        {
            "address": "198.18.12.10",
            "prefix_length": 24,
            "port_id": 7001,
            "interface": "Ethernet1",
            "port_fields": {
                "ifType": "ethernetCsmacd",
                "ifSpeed": 1_000_000_000,
                "ifAlias": "Server uplink",
                "ifMtu": 1500,
                "ifAdminStatus": "up",
            },
        },
        {
            "address": "2001:db8:12::10",
            "prefix_length": 64,
            "port_id": 7001,
            "interface": "Ethernet1",
        },
    ]
    client.force_login(make_superuser("ip-create-missing-interface-user"))
    refresh_url = reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[device.pk])
    _serve_librenms_ip_rows(live_librenms.server, rows, device_name=device.name)
    refresh_response = client.post(
        refresh_url,
        {"server_key": "default", "interface_name_field": "ifName"},
        HTTP_HX_REQUEST="true",
    )
    assert refresh_response.status_code == 200
    assert 'name="create-missing-interfaces-toggle"' in refresh_response.content.decode()
    assert not Interface.objects.filter(device=device, name="Ethernet1").exists()

    response = submit_ip_selection(
        client,
        device,
        ["198.18.12.10/24", "2001:db8:12::10/64"],
        vrfs={"198.18.12.10/24": str(blue.pk)},
        **{"create-missing-interfaces-toggle": "on"},
    )

    assert response.status_code == 302
    interface = Interface.objects.get(device=device, name="Ethernet1")
    assert Interface.objects.filter(device=device, name="Ethernet1").count() == 1
    assert read_mapping(interface).own_id("default") == 7001
    assert interface.description == "Server uplink"
    assert interface.mtu == 1500
    assert interface.enabled is True
    assert {
        (str(ip.address), ip.assigned_object_id) for ip in IPAddress.objects.filter(assigned_object_id=interface.pk)
    } >= {
        ("198.18.12.10/24", interface.pk),
        ("2001:db8:12::10/64", interface.pk),
    }
    assert IPAddress.objects.get(address="198.18.12.10/24", vrf=blue).assigned_object == interface


@pytest.mark.django_db
def test_an_empty_snapshot_is_not_reported_as_an_expired_cache(client, settings):
    """
    A refresh that finds no IPs writes a valid snapshot whose address list is empty.

    Treating that as a cache miss tells the user to refresh the data they just refreshed, and
    replaces the tab with the cache-miss prompt.
    """
    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-empty-snapshot"), "default", own=43)
    _seed_ip_rows(device, [])
    client.force_login(make_superuser("ip-empty-snapshot-user"))

    response = submit_ip_selection(client, device, [])

    emitted = _message_texts(response)
    assert response.status_code == 302
    assert "Cache has expired. Please refresh the IP data." not in emitted
    assert emitted == ["No IP addresses selected for synchronization."]


@pytest.mark.django_db
def test_create_missing_interfaces_rejects_legacy_snapshot_before_processing_rows(client, settings):
    """A payload of the old enriched shape reads as no snapshot, so create-missing processes none of its rows."""
    from dcim.models import Interface

    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-create-missing-legacy"), "default", own=42)
    row_id = "198.18.12.20/24"
    # An older release stored this shape under the same key; it is the input under test, not a seed.
    snapshot_key = source_cache.snapshot_key(device, Resource.IP_ADDRESSES, "default")
    cache.set(
        snapshot_key,
        {
            "ip_addresses": [
                {
                    "ip_address": "198.18.12.20",
                    "prefix_length": 24,
                    "ip_with_mask": row_id,
                    "port_id": 7020,
                    "interface_name": "Ethernet20",
                }
            ]
        },
        timeout=300,
    )
    client.force_login(make_superuser("ip-create-missing-legacy-user"))

    response = client.post(
        reverse(
            "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
            kwargs={"object_type": "device", "pk": device.pk},
        ),
        {"server_key": "default", "create-missing-interfaces-toggle": "on"},
    )

    assert response.status_code == 302
    assert _message_texts(response) == ["Cache has expired. Please refresh the IP data."]
    assert not Interface.objects.filter(device=device).exists()
    assert not IPAddress.objects.filter(address=row_id).exists()


@pytest.mark.django_db
def test_create_missing_interfaces_reuses_interface_catalog_for_bulk_rows(client, settings, live_librenms):
    """Bulk create-missing should materialize different ports with one catalog scan."""
    from dcim.models import Interface

    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-create-missing-catalog"), "default", own=42)
    rows = [
        {
            "address": "198.18.12.21",
            "prefix_length": 24,
            "port_id": 7021,
            "interface": "Ethernet21",
            "port_fields": {"ifType": "ethernetCsmacd"},
        },
        {
            "address": "198.18.12.22",
            "prefix_length": 24,
            "port_id": 7022,
            "interface": "Ethernet22",
            "port_fields": {"ifType": "ethernetCsmacd"},
        },
    ]
    client.force_login(make_superuser("ip-create-missing-catalog-user"))
    refresh_url = reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[device.pk])
    _serve_librenms_ip_rows(live_librenms.server, rows, device_name=device.name)
    assert (
        client.post(
            refresh_url,
            {"server_key": "default", "interface_name_field": "ifName"},
            HTTP_HX_REQUEST="true",
        ).status_code
        == 200
    )

    catalog_reads = 0

    class CatalogReadCounter:
        """Count the full device-interface catalog reads used by create-missing."""

        def __call__(self, execute, sql, params, many, context):
            nonlocal catalog_reads
            normalized = " ".join(sql.split())
            # A lookup of one row's port and name is not a catalog read.
            if (
                'FROM "dcim_interface"' in normalized
                and '"dcim_interface"."device_id" IN' in normalized
                and '"dcim_interface"."name" IN' not in normalized
            ):
                catalog_reads += 1
            return execute(sql, params, many, context)

    sync_url = reverse(
        "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
        kwargs={"object_type": "device", "pk": device.pk},
    )
    draft = select_ip_rows(client, device, ["198.18.12.21/24", "198.18.12.22/24"])
    with connection.execute_wrapper(CatalogReadCounter()):
        response = client.post(sync_url, {"server_key": "default", "create-missing-interfaces-toggle": "on", **draft})

    assert response.status_code == 302
    # Upper bound, not an exact count: the counter matches generated SQL text, and a NetBox
    # release that adds a select_related or prefetch would change it without changing behaviour.
    # The point of the assertion is that the catalog is reused, not rebuilt per row.
    assert catalog_reads <= 2  # the assessment's visible interfaces, one reusable creation catalog
    assert {interface.name for interface in Interface.objects.filter(device=device)} == {"Ethernet21", "Ethernet22"}
    assert IPAddress.objects.get(address="198.18.12.21/24").assigned_object.name == "Ethernet21"
    assert IPAddress.objects.get(address="198.18.12.22/24").assigned_object.name == "Ethernet22"


@pytest.mark.django_db
def test_failed_create_missing_row_does_not_leak_interface_catalog(settings):
    """A failed row must not leave a rolled-back interface in the request catalog."""
    from netbox_librenms_plugin.views.sync.ip_addresses import SyncIPAddressesView

    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-create-missing-savepoint"), "default", own=42)
    first_row = "198.18.12.23/24"
    second_row = "198.18.12.24/24"
    _seed_ip_rows(
        device,
        [
            _ip_row("198.18.12.23", 7023, "Ethernet23", ifType="ethernetCsmacd"),
            _ip_row("198.18.12.24", 7023, "Ethernet23", ifType="ethernetCsmacd"),
        ],
    )
    request = make_request("post", {"create-missing-interfaces-toggle": "on"})
    view = make_view(SyncIPAddressesView, request)
    view._post_server_key = "default"

    results = view.process_ip_sync(
        request,
        {first_row: None, second_row: None},
        view.assess_cached_snapshot(device),
        device,
        "device",
        ambiguity_rows=[first_row, second_row],
        force_intents={
            first_row: {
                "target_interface": {"model": "dcim.interface", "pk": "999999"},
                "target_vrf_id": None,
                "ip_pk": "999999",
                "ip_state": {},
                "kind": "reassign",
            }
        },
    )

    from dcim.models import Interface

    assert results["failed"] == [first_row]
    assert results["created"] == [second_row]
    assert Interface.objects.filter(device=device, name="Ethernet23").count() == 1
    second_interface = Interface.objects.get(device=device, name="Ethernet23")
    assert not IPAddress.objects.filter(address=first_row).exists()
    assert IPAddress.objects.get(address=second_row).assigned_object == second_interface


@pytest.mark.django_db
def test_create_missing_interface_resolves_the_virtual_chassis_member(client, settings, live_librenms):
    """IP sync must create a physical port on its unambiguous current chassis member."""
    from dcim.models import Interface

    _configure_test_server(settings)
    _chassis, members = make_virtual_chassis_members("ip-create-vc")
    page_device, target_device = members
    seed_mapping(page_device, "default", own=42)
    rows = [
        {
            "address": "198.18.13.10",
            "prefix_length": 24,
            "port_id": 7002,
            "interface": "Ethernet2/1",
            "port_fields": {"ifType": "ethernetCsmacd"},
        }
    ]
    client.force_login(make_superuser("ip-create-vc-user"))
    refresh_url = reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[page_device.pk])
    _serve_librenms_ip_rows(live_librenms.server, rows, device_name=page_device.name)
    assert (
        client.post(
            refresh_url,
            {"server_key": "default", "interface_name_field": "ifName"},
            HTTP_HX_REQUEST="true",
        ).status_code
        == 200
    )

    response = submit_ip_selection(
        client, page_device, ["198.18.13.10/24"], **{"create-missing-interfaces-toggle": "on"}
    )

    assert response.status_code == 302
    interface = Interface.objects.get(device=target_device, name="Ethernet2/1")
    assert not Interface.objects.filter(device=page_device, name="Ethernet2/1").exists()
    assert IPAddress.objects.get(address="198.18.13.10/24", vrf=None).assigned_object == interface


@pytest.mark.django_db
def test_create_missing_interface_supports_virtual_machine_ip_sync(client, settings, live_librenms):
    """The opt-in interface materializer must use VMInterface for a VM IP row."""
    from virtualization.models import VMInterface

    _configure_test_server(settings)
    virtual_machine = make_vm("ip-create-vm")
    seed_mapping(virtual_machine, "default", own=42)
    rows = [
        {
            "address": "2001:db8:14::10",
            "prefix_length": 64,
            "port_id": 7014,
            "interface": "eth0",
            "port_fields": {"ifType": "ethernetCsmacd", "ifMtu": 9000},
        }
    ]
    client.force_login(make_superuser("ip-create-vm-user"))
    refresh_url = reverse("plugins:netbox_librenms_plugin:vm_ipaddress_sync", args=[virtual_machine.pk])
    _serve_librenms_ip_rows(live_librenms.server, rows, device_name=virtual_machine.name)
    assert (
        client.post(
            refresh_url,
            {"server_key": "default", "interface_name_field": "ifName"},
            HTTP_HX_REQUEST="true",
        ).status_code
        == 200
    )

    response = submit_ip_selection(
        client, virtual_machine, ["2001:db8:14::10/64"], **{"create-missing-interfaces-toggle": "on"}
    )

    assert response.status_code == 302
    interface = VMInterface.objects.get(virtual_machine=virtual_machine, name="eth0")
    assert interface.mtu == 9000
    assert IPAddress.objects.get(address="2001:db8:14::10/64", vrf=None).assigned_object == interface


@pytest.mark.django_db
def test_create_missing_interface_measures_the_name_against_the_vm_writer_model(client, settings, live_librenms):
    """The cached name check must use the VM interface writer limit."""
    from virtualization.models import VMInterface

    _configure_test_server(settings)
    virtual_machine = make_vm("ip-create-vm")
    seed_mapping(virtual_machine, "default", own=42)
    rows = [
        {
            "address": "2001:db8:14::10",
            "prefix_length": 64,
            "port_id": 7014,
            "interface": "eth0",
            "port_fields": {"ifType": "ethernetCsmacd", "ifMtu": 9000},
        }
    ]
    client.force_login(make_superuser("ip-create-vm-user"))
    refresh_url = reverse("plugins:netbox_librenms_plugin:vm_ipaddress_sync", args=[virtual_machine.pk])
    _serve_librenms_ip_rows(live_librenms.server, rows, device_name=virtual_machine.name)
    assert (
        client.post(
            refresh_url,
            {"server_key": "default", "interface_name_field": "ifName"},
            HTTP_HX_REQUEST="true",
        ).status_code
        == 200
    )

    sync_url = reverse(
        "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
        kwargs={"object_type": "virtualmachine", "pk": virtual_machine.pk},
    )
    vm_name_field = VMInterface._meta.get_field("name")
    draft = select_ip_rows(client, virtual_machine, ["2001:db8:14::10/64"])
    with patch.object(vm_name_field, "max_length", 3):
        response = client.post(sync_url, {"server_key": "default", "create-missing-interfaces-toggle": "on", **draft})

    assert response.status_code == 302
    message_texts = _message_texts(response)
    assert any(
        "The cached LibreNMS interface name is missing or ambiguous. Refresh the IP data." in message
        for message in message_texts
    ), message_texts
    assert not any("longer than the 3 characters" in message for message in message_texts)
    assert not VMInterface.objects.filter(virtual_machine=virtual_machine, name="eth0").exists()


@pytest.mark.django_db
def test_create_missing_interfaces_rejects_ambiguous_cached_port_names(client, settings, live_librenms):
    """Bulk IP sync must not merge distinct LibreNMS ports that share the selected name."""
    from dcim.models import Interface

    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-create-ambiguous"), "default", own=42)
    rows = [
        {
            "address": "198.18.15.10",
            "prefix_length": 24,
            "port_id": 7015,
            "interface": "duplicate-name",
            "port_fields": {"ifType": "ethernetCsmacd"},
        },
        {
            "address": "198.18.15.11",
            "prefix_length": 24,
            "port_id": 7016,
            "interface": "duplicate-name",
            "port_fields": {"ifType": "ethernetCsmacd"},
        },
    ]
    client.force_login(make_superuser("ip-create-ambiguous-user"))
    refresh_url = reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[device.pk])
    _serve_librenms_ip_rows(live_librenms.server, rows, device_name=device.name)
    assert (
        client.post(
            refresh_url,
            {"server_key": "default", "interface_name_field": "ifName"},
            HTTP_HX_REQUEST="true",
        ).status_code
        == 200
    )

    response = submit_ip_selection(
        client, device, ["198.18.15.10/24", "198.18.15.11/24"], **{"create-missing-interfaces-toggle": "on"}
    )

    assert response.status_code == 302
    assert any("ambiguous" in message for message in _message_texts(response))
    assert not Interface.objects.filter(device=device).exists()
    assert not IPAddress.objects.filter(address="198.18.15.10/24").exists()
    assert not IPAddress.objects.filter(address="198.18.15.11/24").exists()


@pytest.mark.django_db
def test_interface_sync_keeps_its_source_snapshot_and_clears_the_ip_snapshot(
    client, settings, live_librenms, django_capture_on_commit_callbacks
):
    """A committed Interface sync must clear stale IP data but keep its source data."""
    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-cache-cleared-by-interface-sync"), "default", own=42)
    rows = [
        {
            "address": "198.18.16.10",
            "prefix_length": 24,
            "port_id": 7016,
            "interface": "Ethernet1",
            "port_fields": {
                "ifType": "ethernetCsmacd",
                "ifAlias": "",
                "ifAdminStatus": "up",
            },
        }
    ]
    _serve_librenms_ip_rows(live_librenms.server, rows, device_name=device.name)
    live_librenms.server.register(
        "/api/v0/devices/42/ports",
        {
            "status": "ok",
            "ports": [
                {
                    **_PORT_KEYS_UNSET,
                    "port_id": 7016,
                    "ifName": "Ethernet1",
                    "ifDescr": "Ethernet1",
                    "ifType": "ethernetCsmacd",
                    "ifAlias": "",
                    "ifAdminStatus": "up",
                }
            ],
        },
    )

    live_librenms.server.register("/api/v0/devices/42/port_stack", {"status": "ok", "mappings": []})

    client.force_login(make_superuser("ip-cache-cleared-user"))
    ip_refresh_url = reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[device.pk])
    interface_refresh_url = reverse("plugins:netbox_librenms_plugin:device_interface_sync", args=[device.pk])
    assert (
        client.post(
            ip_refresh_url,
            {"server_key": "default", "interface_name_field": "ifName"},
            HTTP_HX_REQUEST="true",
        ).status_code
        == 200
    )
    assert source_cache.read(device, Resource.IP_ADDRESSES, "default") is not None
    assert (
        client.post(
            interface_refresh_url,
            {"server_key": "default", "interface_name_field": "ifName"},
            HTTP_HX_REQUEST="true",
        ).status_code
        == 200
    )
    assert source_cache.read(device, Resource.IP_ADDRESSES, "default") is not None

    interface_sync_url = reverse(
        "plugins:netbox_librenms_plugin:sync_selected_interfaces",
        kwargs={"object_type": "device", "object_id": device.pk},
    )
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            interface_sync_url,
            {
                "server_key": "default",
                "interface_name_field": "ifName",
                "select": "7016",
                "exclude_columns": "vlans",
            },
        )

    assert response.status_code == 302
    assert source_cache.read(device, Resource.INTERFACES, "default") is not None
    assert source_cache.read(device, Resource.IP_ADDRESSES, "default") is None


@pytest.mark.django_db
@pytest.mark.parametrize("member_grant", ["change", None], ids=["change-only-member", "hidden-member"])
def test_create_missing_interfaces_refuses_a_position_that_another_member_holds(client, settings, member_grant):
    """The name names member 2 and the description member 1: a member the user cannot view still counts."""
    from dcim.models import Device, Interface

    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members

    _configure_test_server(settings)
    _vc, (page, other) = make_virtual_chassis_members(f"ip-create-position-{member_grant}")
    seed_mapping(page, "default", own=42)
    user = make_user_with_perms(f"ip-create-position-{member_grant}-user", [])
    user = grant(user, "view", Device, constraints={"pk": page.pk})
    if member_grant:
        user = grant(user, member_grant, Device, constraints={"pk": other.pk})
    for action, model in (("view", Interface), ("add", Interface), ("change", Interface)):
        user = grant(user, action, model)
    for action in ("view", "add", "change"):
        user = grant(user, action, IPAddress)
    client.force_login(user)
    _seed_ip_rows(page, [_ip_row("198.18.31.10", 7031, "Ethernet2/1", ifDescr="Ethernet1/1", ifType="ethernetCsmacd")])

    # The page offers the row, so its draft submit reaches the writer, which refuses the two positions.
    response = submit_ip_selection(client, page, ["198.18.31.10/24"], **{"create-missing-interfaces-toggle": "on"})

    assert response.status_code == 302
    assert any("does not identify one viewable chassis member" in text for text in _message_texts(response))
    assert not Interface.objects.filter(device__in=[page, other], name="Ethernet2/1").exists()
    assert not IPAddress.objects.filter(address="198.18.31.10/24").exists()


@pytest.mark.django_db
def test_a_port_that_names_only_a_hidden_member_signs_no_owner(client, settings):
    """The name and the description both name member 2, which the user cannot view: the row signs no member."""
    from dcim.models import Device, Interface

    from netbox_librenms_plugin.sync_rows import signed_operation
    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members
    from netbox_librenms_plugin.tests.view_test_helpers import ip_tab

    _configure_test_server(settings)
    _vc, (page, _hidden) = make_virtual_chassis_members("ip-hidden-owner")
    seed_mapping(page, "default", own=42)
    user = make_user_with_perms("ip-hidden-owner-user", [])
    user = grant(user, "view", Device, constraints={"pk": page.pk})
    for action, model in (("view", Interface), ("add", Interface), ("change", Interface)):
        user = grant(user, action, model)
    for action in ("view", "add", "change"):
        user = grant(user, action, IPAddress)
    client.force_login(user)
    _seed_ip_rows(page, [_ip_row("198.18.32.10", 7032, "Ethernet2/1", ifDescr="Ethernet2/1", ifType="ethernetCsmacd")])

    row = ip_tab(client, page).rows["198.18.32.10/24"]

    operation = signed_operation(row["data-evidence"])
    assert operation is not None
    assert operation.assumptions.owner is None


@pytest.mark.django_db
def test_create_missing_interfaces_creates_on_a_member_that_the_user_may_only_change(client, settings):
    """A change grant shows member 2, so a port that names only member 2 gets its interface and IP there."""
    from dcim.models import Device, Interface

    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members

    _configure_test_server(settings)
    _vc, (page, other) = make_virtual_chassis_members("ip-create-change-member")
    seed_mapping(page, "default", own=42)
    user = make_user_with_perms("ip-create-change-member-user", [])
    user = grant(user, "view", Device, constraints={"pk": page.pk})
    user = grant(user, "change", Device, constraints={"pk": other.pk})
    # The created interface and address are visible only through the change grants.
    for model in (Interface, IPAddress):
        user = grant(user, "view", model, constraints={"pk__in": [0]})
        user = grant(user, "add", model)
        user = grant(user, "change", model)
    client.force_login(user)
    _seed_ip_rows(page, [_ip_row("198.18.32.10", 7032, "Ethernet2/1", ifDescr="Ethernet2/1", ifType="ethernetCsmacd")])

    response = submit_ip_selection(
        client, page, ["198.18.32.10/24"], vrfs=None, **{"create-missing-interfaces-toggle": "on"}
    )

    assert response.status_code == 302
    created = Interface.objects.get(name="Ethernet2/1")
    assert created.device == other, _message_texts(response)
    assert IPAddress.objects.get(address="198.18.32.10/24").assigned_object == created


@pytest.mark.django_db
def test_the_sync_uses_an_interface_and_a_vrf_that_the_user_may_only_change(client, settings):
    """The tab offers both through the change grants, so the POST needs no view grant for them."""
    from dcim.models import Device, Interface
    from ipam.models import VRF

    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-change-only-targets"), "default", own=42)
    interface = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(interface, "default", own=7033)
    interface.save()
    vrf = VRF.objects.create(name="ip-change-only-vrf")
    user = make_user_with_perms(
        "ip-change-only-targets-user",
        [("view", Device), ("change", Interface), ("change", VRF)]
        + [(action, IPAddress) for action in ("view", "add", "change")],
    )
    client.force_login(user)
    _seed_ip_rows(device, [_ip_row("198.18.33.10", 7033, "Ethernet1")])

    response = client.post(
        reverse(
            "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
            kwargs={"object_type": "device", "pk": device.pk},
        ),
        {"server_key": "default", "select": "198.18.33.10/24", "vrf_198.18.33.10/24": str(vrf.pk)},
    )

    assert response.status_code == 302
    created = IPAddress.objects.filter(address="198.18.33.10/24").first()
    assert created is not None, _message_texts(response)
    assert (created.assigned_object, created.vrf) == (interface, vrf)


@pytest.mark.django_db
def test_create_missing_interfaces_does_not_adopt_a_hidden_existing_interface(client, settings):
    """A hidden stable-ID match must block the opt-in writer without exposing or mutating it."""
    from dcim.models import Device, Interface

    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-hidden-interface"), "default", own=42)
    hidden_interface = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(hidden_interface, "default", own=7018)
    user = make_user_with_perms("ip-hidden-interface-user", [])
    user = grant(user, "view", Device, constraints={"pk": device.pk})
    # A view or a change grant shows an interface, so both leave the existing interface out.
    user = grant(user, "view", Interface, constraints={"name": "another-interface"})
    user = grant(user, "add", Interface)
    user = grant(user, "change", Interface, constraints={"name": "another-interface"})
    user = grant(user, "add", IPAddress)
    user = grant(user, "change", IPAddress)
    client.force_login(user)
    _seed_ip_rows(device, [_ip_row("198.18.18.10", 7018, "Ethernet1", ifType="ethernetCsmacd")])

    assert "data-evidence" not in ip_tab(client, device).rows["198.18.18.10/24"]
    # The tab offers no selection of the row, so the writer's own refusal is driven directly.
    written = write_ip_rows(device, user, {"198.18.18.10/24": None}, **{"create-missing-interfaces-toggle": "on"})

    assert any("outside your view scope" in message for message in written.messages)
    hidden_interface.refresh_from_db()
    assert hidden_interface.name == "Ethernet1"
    assert not IPAddress.objects.filter(address="198.18.18.10/24").exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("migrated", "refusal"),
    [
        # The migration releases the page's LibreNMS ID, so its earlier snapshot no longer binds.
        ("page", "Cache has expired. Please refresh the IP data."),
        # A marker on a member that is not the master is misplaced mapping data, so the writer refuses the chassis.
        ("member", MISPLACED_MESSAGE),
    ],
)
def test_direct_ip_sync_post_does_not_mutate_a_migrated_donor(client, settings, migrated, refusal):
    """The writer must enforce the migrated read-only state behind the hidden form."""

    _configure_test_server(settings)
    _chassis, (page, member) = make_virtual_chassis_members(f"ip-migrated-{migrated}")
    seed_mapping(page, "default", own=42)
    donor = page if migrated == "page" else member
    winner = make_device(f"ip-migration-winner-{migrated}")
    interface = make_interface(donor, "Ethernet1", iface_type="1000base-t")
    seed_mapping(interface, "default", own=7019)
    _seed_ip_rows(page, [_ip_row("198.18.19.10", 7019, "Ethernet1")])
    seed_mapping(donor, "default", migrated_to=winner.pk)
    client.force_login(make_superuser(f"ip-migrated-{migrated}-user"))
    sync_url = reverse(
        "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
        kwargs={"object_type": "device", "pk": page.pk},
    )

    if migrated == "page":
        # The page has no snapshot, so it has no draft either: the sync answers the cache miss first.
        response = client.post(sync_url, {"server_key": "default"})
    else:
        # The tab offers no selection on such a chassis, so a direct submit names a draft that the page never had.
        tab = client.get(
            reverse(
                "plugins:netbox_librenms_plugin:sync_cache_fragment",
                kwargs={"object_type": "device", "pk": page.pk, "tab": "ipaddresses"},
            ),
            {"server_key": "default"},
        )
        assert tab.status_code == 409
        response = client.post(sync_url, {"server_key": "default", "draft_id": "forged", "expected_revision": "0"})

    assert response.status_code == 302
    assert any(refusal in message for message in _message_texts(response))
    assert not IPAddress.objects.filter(address="198.18.19.10/24").exists()


@pytest.mark.django_db
def test_a_merged_donor_with_an_own_id_syncs_no_cached_ip(client, settings):
    """A hand edit can keep an own ID beside a merge marker; the cached snapshot then binds the donor no more."""
    from netbox_librenms_plugin.server_mappings import MIGRATED_TO_FIELD
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_malformed_entry

    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-merged-donor-own-id"), "default", own=507)
    winner = make_device("ip-merged-donor-own-id-winner")
    interface = seed_mapping(make_interface(device, "Ethernet1", iface_type="1000base-t"), "default", own=7021)
    _seed_ip_rows(device, [_ip_row("198.18.21.10", 7021, "Ethernet1")])
    marker = {"device_id": winner.pk, "server_key": "default", "at": "2026-11-01T00:00:00Z"}
    seed_malformed_entry(device, "default", {"id": 507, MIGRATED_TO_FIELD: marker})
    client.force_login(make_superuser("ip-merged-donor-own-id-user"))

    page = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk]),
        {"tab": "ipaddresses", "server_key": "default"},
    )
    response = client.post(
        reverse(
            "plugins:netbox_librenms_plugin:sync_device_ip_addresses", kwargs={"object_type": "device", "pk": device.pk}
        ),
        {"server_key": "default", "select": "198.18.21.10/24", "vrf_198.18.21.10/24": ""},
    )

    assert response.status_code == 302
    assert not IPAddress.objects.filter(address="198.18.21.10/24").exists()
    assert interface.ip_addresses.count() == 0
    assert page.status_code == 200
    assert page.context["ip_sync"]["table"] is None
    assert source_cache.read(device, Resource.IP_ADDRESSES, "default") is None


@pytest.mark.django_db
def test_invalid_force_all_confirmation_reports_the_confirmation_error(client, settings):
    """An invalid force token must not be reported as an empty row selection."""
    _configure_test_server(settings)
    device = seed_mapping(make_device("invalid-force-confirmation"), "default", own=42)
    _seed_ip_rows(device, [_ip_row("198.18.19.20", 7020, "Ethernet1")])
    client.force_login(make_superuser("invalid-force-confirmation-user"))

    response = client.post(
        reverse(
            "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
            kwargs={"object_type": "device", "pk": device.pk},
        ),
        {
            "server_key": "default",
            "force_all": "1",
            "conflict_intent": "invalid-token",
        },
    )

    assert response.status_code == 302
    message_texts = _message_texts(response)
    assert message_texts == ["IP address confirmation is invalid or has expired. Refresh the IP data and try again."]


@pytest.mark.django_db
def test_invalid_confirmation_is_not_reported_as_an_ip_address(client, settings):
    """A bad confirmation token must remain separate from per-address results."""

    _configure_test_server(settings)
    device = seed_mapping(make_device("mixed-invalid-confirmation"), "default", own=42)
    interface = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(interface, own=7021)
    row_id = "198.18.19.21/24"
    _seed_ip_rows(device, [_ip_row("198.18.19.21", 7021, "Ethernet1")])
    client.force_login(make_superuser("mixed-invalid-confirmation-user"))

    response = submit_ip_selection(client, device, [row_id], conflict_intent="invalid-token")

    assert response.status_code == 302
    assert _message_texts(response) == [
        f"Created IP addresses: {row_id}",
        "IP address confirmation is invalid or has expired. Refresh the IP data and try again.",
    ]


@pytest.mark.django_db
def test_interface_scope_change_during_lock_is_reported_as_a_failure(client, settings):
    """A matched interface that leaves view scope must not be reported as missing."""
    from dcim.models import Device, Interface
    from django.db import connection

    _configure_test_server(settings)
    device = seed_mapping(make_device("interface-lock-view-scope"), "default", own=42)
    interface = make_interface(device, "Ethernet1", iface_type="1000base-t")
    interface.description = "managed"
    seed_mapping(interface, own=7030, save=False)
    interface.save()
    user = make_user_with_perms("interface-lock-view-scope-user", [])
    user = grant(user, "view", Device, constraints={"pk": device.pk})
    user = grant(user, "view", Interface, constraints={"description": "managed"})
    user = grant(user, "add", IPAddress)
    user = grant(user, "change", IPAddress)
    client.force_login(user)
    _seed_ip_rows(device, [_ip_row("198.18.19.30", 7030, "Ethernet1", ifType="ethernetCsmacd")])

    class RestrictInterfaceBeforeLock:
        """Move the matched interface outside the grant before its locking read."""

        def __init__(self):
            self.fired = False

        def __call__(self, execute, sql, params, many, context):
            if not self.fired and 'FROM "dcim_interface"' in sql and "FOR UPDATE" in sql.upper():
                self.fired = True
                Interface.objects.filter(pk=interface.pk).update(description="restricted")
            return execute(sql, params, many, context)

    scope_change = RestrictInterfaceBeforeLock()
    draft = select_ip_rows(client, device, ["198.18.19.30/24"])
    with connection.execute_wrapper(scope_change):
        response = client.post(
            reverse(
                "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
                kwargs={"object_type": "device", "pk": device.pk},
            ),
            {"server_key": "default", **draft},
        )

    assert response.status_code == 302
    assert scope_change.fired
    assert any("no longer available in your view scope" in message for message in _message_texts(response))
    assert not IPAddress.objects.filter(address="198.18.19.30/24").exists()


@pytest.mark.django_db
def test_a_name_match_bound_to_another_port_before_the_lock_is_refused(client, settings):
    """Ethernet1 matches port 7031 by name, then a concurrent write binds it to port 7999."""
    from dcim.models import Interface
    from django.db import connection

    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-name-rebound-before-lock"), "default", own=42)
    interface = make_interface(device, "Ethernet1", iface_type="1000base-t")
    client.force_login(make_superuser("ip-name-rebound-before-lock-user"))
    _seed_ip_rows(device, [_ip_row("198.18.19.31", 7031, "Ethernet1")])

    class BindInterfaceBeforeLock:
        """Bind the matched interface to another port before its locking read."""

        def __init__(self):
            self.fired = False

        def __call__(self, execute, sql, params, many, context):
            if not self.fired and 'FROM "dcim_interface"' in sql and "FOR UPDATE" in sql.upper():
                self.fired = True
                rebound = Interface.objects.get(pk=interface.pk)
                seed_mapping(rebound, "default", own=7999)
            return execute(sql, params, many, context)

    rebind = BindInterfaceBeforeLock()
    draft = select_ip_rows(client, device, ["198.18.19.31/24"])
    with connection.execute_wrapper(rebind):
        response = client.post(
            reverse(
                "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
                kwargs={"object_type": "device", "pk": device.pk},
            ),
            {"server_key": "default", **draft},
        )

    assert response.status_code == 302
    assert rebind.fired
    assert any("bound to a different LibreNMS port" in message for message in _message_texts(response))
    assert not IPAddress.objects.filter(address="198.18.19.31/24").exists()


@pytest.mark.django_db
def test_existing_ip_outside_change_scope_is_reported_without_mutation(client, settings):
    """A natural-key match outside the caller's change scope must stay unchanged."""
    from dcim.models import Device, Interface

    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-change-scope"), "default", own=42)
    target = make_interface(device, "Ethernet1", iface_type="1000base-t")
    original = make_interface(device, "Ethernet2", iface_type="1000base-t")
    seed_mapping(target, own=7020, save=False)
    target.save()
    protected_ip = IPAddress.objects.create(
        address="198.18.20.10/24",
        assigned_object=original,
        status="active",
    )
    changeable_ip = IPAddress.objects.create(address="198.18.20.11/24", status="active")
    user = make_user_with_perms(
        "ip-change-scope-user",
        [("view", Device), ("view", Interface), ("view", IPAddress), ("add", IPAddress)],
    )
    user = grant(user, "change", IPAddress, constraints={"pk": changeable_ip.pk})
    client.force_login(user)
    _seed_ip_rows(device, [_ip_row("198.18.20.10", 7020, "Ethernet1")])
    response = submit_ip_selection(client, device, ["198.18.20.10/24"], headers=HTMX)

    assert response.status_code == 200
    assert b"outside your change scope" in response.content
    # The row carries no grant to change this address, so it must not be offered as forceable
    # and must not hand the client an intent token it could replay.
    conflict = next(c for c in response.context["conflicts"] if c["row_id"] == "198.18.20.10/24")
    assert conflict["forceable"] is False
    assert conflict["intent"] == ""
    protected_ip.refresh_from_db()
    assert protected_ip.assigned_object_id == original.pk


@pytest.mark.django_db
def test_ip_sync_does_not_write_after_interface_owner_disappears(client, settings):
    """A row whose Device disappears before its lock must not create an IP address."""
    from django.db import connection

    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-owner-disappears"), "default", own=42)
    interface = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(interface, own=7021, save=False)
    interface.save()
    _seed_ip_rows(device, [_ip_row("198.18.21.10", 7021, "Ethernet1")])
    client.force_login(make_superuser("ip-owner-disappears-user"))
    sync_url = reverse(
        "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
        kwargs={"object_type": "device", "pk": device.pk},
    )

    class DeleteOwnerBeforeLock:
        """Delete the Device as the writer is about to lock it."""

        def __init__(self, device_pk):
            self.device_pk = device_pk
            self.fired = False

        def __call__(self, execute, sql, params, many, context):
            if not self.fired and 'FROM "dcim_device"' in sql and "FOR UPDATE" in sql.upper():
                self.fired = True
                type(device).objects.filter(pk=self.device_pk).delete()
            return execute(sql, params, many, context)

    delete_owner = DeleteOwnerBeforeLock(device.pk)
    draft = select_ip_rows(client, device, ["198.18.21.10/24"])
    with connection.execute_wrapper(delete_owner):
        response = client.post(sync_url, {"server_key": "default", **draft})

    assert response.status_code == 302
    assert delete_owner.fired
    assert not IPAddress.objects.filter(address="198.18.21.10/24").exists()


@pytest.mark.django_db
def test_force_reassigns_only_the_matching_vrf_row(client, settings, live_librenms):
    """Confirmation for one VRF must not mutate the same address in another VRF."""
    _configure_test_server(settings)
    blue = VRF.objects.create(name="Blue")
    red = VRF.objects.create(name="Red")
    device = seed_mapping(make_device("ip-vrf-reassign"), "default", own=42)
    target = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(target, "default", own=7001)
    blue_current = make_interface(device, "Ethernet2", iface_type="1000base-t")
    red_current = make_interface(device, "Ethernet3", iface_type="1000base-t")
    blue_ip = IPAddress.objects.create(address="198.18.3.10/24", vrf=blue, assigned_object=blue_current)
    red_ip = IPAddress.objects.create(address="198.18.3.10/24", vrf=red, assigned_object=red_current)
    client.force_login(make_superuser("ip-vrf-reassign-user"))
    assert _refresh_ip_snapshot(client, device, "198.18.3.10", 24, live_librenms).status_code == 200

    sync_url = reverse(
        "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
        kwargs={"object_type": "device", "pk": device.pk},
    )
    conflict_response = submit_ip_selection(
        client, device, ["198.18.3.10/24"], vrfs={"198.18.3.10/24": str(blue.pk)}, headers=HTMX
    )

    assert conflict_response.status_code == 200
    conflict = conflict_response.context["conflicts"][0]
    assert conflict["target_vrf"] == "Blue"
    assert conflict["forceable"] is True

    force_response = client.post(
        sync_url,
        {
            "server_key": "default",
            "force_conflict": "198.18.3.10/24",
            "conflict_intent": conflict["intent"],
        },
        HTTP_HX_REQUEST="true",
    )

    assert answers_in_place(force_response)
    # The confirmation came from the dialog, and its answer closes it.
    assert "closeModal" in json.loads(force_response["HX-Trigger"])
    blue_ip.refresh_from_db()
    red_ip.refresh_from_db()
    assert blue_ip.assigned_object == target
    assert blue_ip.vrf == blue
    assert red_ip.assigned_object == red_current
    assert red_ip.vrf == red
    assert_update_logged(blue_ip, "assigned_object_id", blue_current.pk, target.pk)


@pytest.mark.django_db
def test_a_confirmation_posted_with_a_plain_submit_confirms_nothing(client, settings, live_librenms):
    """A conflict intent counts only with its confirmation; a plain submit of the row in another VRF ignores it."""
    _configure_test_server(settings)
    blue = VRF.objects.create(name="Blue")
    red = VRF.objects.create(name="Red")
    device = seed_mapping(make_device("ip-plain-submit-intent"), "default", own=42)
    target = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(target, "default", own=7001)
    blue_current = make_interface(device, "Ethernet2", iface_type="1000base-t")
    red_current = make_interface(device, "Ethernet3", iface_type="1000base-t")
    blue_ip = IPAddress.objects.create(address="198.18.3.10/24", vrf=blue, assigned_object=blue_current)
    IPAddress.objects.create(address="198.18.3.10/24", vrf=red, assigned_object=red_current)
    client.force_login(make_superuser("ip-plain-submit-intent-user"))
    assert _refresh_ip_snapshot(client, device, "198.18.3.10", 24, live_librenms).status_code == 200
    conflict_response = submit_ip_selection(
        client, device, ["198.18.3.10/24"], vrfs={"198.18.3.10/24": str(blue.pk)}, headers=HTMX
    )
    conflict = conflict_response.context["conflicts"][0]

    # The row in Red, with the Blue confirmation but no force_conflict or force_all.
    submit_ip_selection(
        client, device, ["198.18.3.10/24"], vrfs={"198.18.3.10/24": str(red.pk)}, conflict_intent=conflict["intent"]
    )

    blue_ip.refresh_from_db()
    assert blue_ip.assigned_object == blue_current


@pytest.mark.django_db
def test_two_confirmations_of_one_row_confirm_neither(client, settings, live_librenms):
    """Two conflict intents for one row, one per VRF, confirm no single change, so neither applies."""
    _configure_test_server(settings)
    blue = VRF.objects.create(name="Twice Blue")
    red = VRF.objects.create(name="Twice Red")
    device = seed_mapping(make_device("ip-two-intents"), "default", own=42)
    target = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(target, "default", own=7001)
    blue_current = make_interface(device, "Ethernet2", iface_type="1000base-t")
    red_current = make_interface(device, "Ethernet3", iface_type="1000base-t")
    blue_ip = IPAddress.objects.create(address="198.18.6.10/24", vrf=blue, assigned_object=blue_current)
    red_ip = IPAddress.objects.create(address="198.18.6.10/24", vrf=red, assigned_object=red_current)
    client.force_login(make_superuser("ip-two-intents-user"))
    assert _refresh_ip_snapshot(client, device, "198.18.6.10", 24, live_librenms).status_code == 200
    intents = [
        submit_ip_selection(
            client, device, ["198.18.6.10/24"], vrfs={"198.18.6.10/24": str(vrf.pk)}, headers=HTMX
        ).context["conflicts"][0]["intent"]
        for vrf in (blue, red)
    ]

    response = client.post(
        reverse(
            "plugins:netbox_librenms_plugin:sync_device_ip_addresses", kwargs={"object_type": "device", "pk": device.pk}
        ),
        {"server_key": "default", "force_conflict": "198.18.6.10/24", "conflict_intent": intents},
    )

    assert response.status_code == 302
    blue_ip.refresh_from_db()
    red_ip.refresh_from_db()
    assert (blue_ip.assigned_object, red_ip.assigned_object) == (blue_current, red_current)


@pytest.mark.django_db
def test_a_confirmation_writes_nothing_after_the_snapshot_repeats_a_port_id(client, settings):
    """A refresh that repeats the row's port ID (7001 and "07001") damages the snapshot, so a confirmation writes nothing."""
    from netbox_librenms_plugin.tests.source_snapshot_helpers import ip_address_row, seed_ip_snapshot

    _configure_test_server(settings)
    blue = VRF.objects.create(name="Repeat Blue")
    device = seed_mapping(make_device("ip-confirm-repeat"), "default", own=42)
    target = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(target, "default", own=7001)
    current = make_interface(device, "Ethernet2", iface_type="1000base-t")
    blue_ip = IPAddress.objects.create(address="198.18.7.10/24", vrf=blue, assigned_object=current)
    port = {"port_id": 7001, "ifName": "Ethernet1", "ifDescr": "Ethernet1", "ifType": "ethernetCsmacd"}
    seed_ip_snapshot(device, [ip_address_row("198.18.7.10", 7001)], [port])
    client.force_login(make_superuser("ip-confirm-repeat-user"))
    conflict = submit_ip_selection(
        client, device, ["198.18.7.10/24"], vrfs={"198.18.7.10/24": str(blue.pk)}, headers=HTMX
    ).context["conflicts"][0]
    seed_ip_snapshot(device, [ip_address_row("198.18.7.10", 7001)], [port, {**port, "port_id": "07001"}])

    client.post(
        reverse(
            "plugins:netbox_librenms_plugin:sync_device_ip_addresses", kwargs={"object_type": "device", "pk": device.pk}
        ),
        {"server_key": "default", "force_conflict": "198.18.7.10/24", "conflict_intent": conflict["intent"]},
    )

    blue_ip.refresh_from_db()
    assert blue_ip.assigned_object == current


@pytest.mark.django_db
@pytest.mark.parametrize("confirm", ["checkboxes", "force_all"])
def test_a_confirmed_management_row_whose_intents_drop_still_counts_for_the_ambiguity(client, settings, confirm):
    """Two confirmed rows of the management IP set no primary IP, also when one row's two intents both drop."""
    from netbox_librenms_plugin.tests.source_snapshot_helpers import ip_address_row, seed_ip_snapshot

    _configure_test_server(settings)
    blue = VRF.objects.create(name="Ambiguity Blue")
    red = VRF.objects.create(name="Ambiguity Red")
    device = seed_mapping(make_device(f"ip-confirm-mgmt-{confirm}"), "default", own=42)
    for name, port_id in (("Ethernet1", 7001), ("Ethernet2", 7002)):
        seed_mapping(make_interface(device, name, iface_type="1000base-t"), "default", own=port_id)
    holder = make_interface(device, "Ethernet3", iface_type="1000base-t")
    for vrf in (blue, red):
        IPAddress.objects.create(address="198.18.8.10/24", vrf=vrf, assigned_object=holder)
    seed_ip_snapshot(
        device,
        [ip_address_row("198.18.8.10", 7001), ip_address_row("198.18.8.10", 7002)],
        [{"port_id": 7001, "ifName": "Ethernet1"}, {"port_id": 7002, "ifName": "Ethernet2"}],
        device={"ip": "198.18.8.10"},
    )
    client.force_login(make_superuser(f"ip-confirm-mgmt-{confirm}-user"))
    first, second = "198.18.8.10/24@7001", "198.18.8.10/24@7002"

    def intent(row, vrf):
        response = submit_ip_selection(client, device, [row], vrfs={row: str(vrf.pk)}, headers=HTMX)
        return next(conflict["intent"] for conflict in response.context["conflicts"] if conflict["row_id"] == row)

    # The first row gets two intents, one per VRF, so both drop; the second row's intent survives.
    intents = [intent(first, blue), intent(first, red), intent(second, blue)]

    client.post(
        reverse(
            "plugins:netbox_librenms_plugin:sync_device_ip_addresses", kwargs={"object_type": "device", "pk": device.pk}
        ),
        {
            "server_key": "default",
            **({"force_all": "1"} if confirm == "force_all" else {"force_conflict": [first, second]}),
            "conflict_intent": intents,
            "set-primary-ip-toggle": "on",
        },
    )

    device.refresh_from_db()
    # The second row's surviving intent wrote its address, so only the ambiguity rule withholds the primary IP.
    assert IPAddress.objects.get(address="198.18.8.10/24", vrf=blue).assigned_object.name == "Ethernet2"
    assert device.primary_ip4 is None


@pytest.mark.django_db
@pytest.mark.parametrize("expired", ["blue", "red"])
def test_an_expired_and_a_fresh_confirmation_of_one_row_confirm_neither(client, settings, monkeypatch, expired):
    """Two authentic intents for one row confirm no single change, also when one of them expired."""
    import time

    from django.core import signing

    from netbox_librenms_plugin.tests.source_snapshot_helpers import ip_address_row, seed_ip_snapshot

    offset = {"seconds": 0}

    class _Clock:
        """The clock that django.core.signing reads, moved by the test."""

        @staticmethod
        def time():
            return time.time() + offset["seconds"]

    monkeypatch.setattr(signing, "time", _Clock)
    _configure_test_server(settings)
    vrfs = {"blue": VRF.objects.create(name="Aged Blue"), "red": VRF.objects.create(name="Aged Red")}
    device = seed_mapping(make_device(f"ip-aged-intents-{expired}"), "default", own=42)
    target = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(target, "default", own=7001)
    holder = make_interface(device, "Ethernet2", iface_type="1000base-t")
    addresses = {
        name: IPAddress.objects.create(address="198.18.9.10/24", vrf=vrf, assigned_object=holder)
        for name, vrf in vrfs.items()
    }
    seed_ip_snapshot(device, [ip_address_row("198.18.9.10", 7001)], [{"port_id": 7001, "ifName": "Ethernet1"}])
    client.force_login(make_superuser(f"ip-aged-intents-{expired}-user"))
    intents = []
    for name, vrf in vrfs.items():
        # The expired intent is minted more than an hour before the submit.
        offset["seconds"] = -3700 if name == expired else 0
        response = submit_ip_selection(
            client, device, ["198.18.9.10/24"], vrfs={"198.18.9.10/24": str(vrf.pk)}, headers=HTMX
        )
        intents.append(response.context["conflicts"][0]["intent"])
    offset["seconds"] = 0

    client.post(
        reverse(
            "plugins:netbox_librenms_plugin:sync_device_ip_addresses", kwargs={"object_type": "device", "pk": device.pk}
        ),
        {"server_key": "default", "force_conflict": "198.18.9.10/24", "conflict_intent": intents},
    )

    for address in addresses.values():
        address.refresh_from_db()
        assert address.assigned_object == holder


@pytest.mark.django_db
def test_an_expired_confirmation_alone_writes_nothing(client, settings, monkeypatch):
    """One authentic confirmation, older than its age limit and with no other intent for the row, writes nothing."""
    import time

    from django.core import signing

    from netbox_librenms_plugin.tests.source_snapshot_helpers import ip_address_row, seed_ip_snapshot

    offset = {"seconds": -3700}

    class _Clock:
        """The clock that django.core.signing reads, moved by the test."""

        @staticmethod
        def time():
            return time.time() + offset["seconds"]

    monkeypatch.setattr(signing, "time", _Clock)
    _configure_test_server(settings)
    blue = VRF.objects.create(name="Expired Blue")
    device = seed_mapping(make_device("ip-expired-alone"), "default", own=42)
    seed_mapping(make_interface(device, "Ethernet1", iface_type="1000base-t"), "default", own=7001)
    holder = make_interface(device, "Ethernet2", iface_type="1000base-t")
    blue_ip = IPAddress.objects.create(address="198.18.5.10/24", vrf=blue, assigned_object=holder)
    seed_ip_snapshot(device, [ip_address_row("198.18.5.10", 7001)], [{"port_id": 7001, "ifName": "Ethernet1"}])
    client.force_login(make_superuser("ip-expired-alone-user"))
    # The intent is minted more than an hour before the submit.
    intent = submit_ip_selection(
        client, device, ["198.18.5.10/24"], vrfs={"198.18.5.10/24": str(blue.pk)}, headers=HTMX
    ).context["conflicts"][0]["intent"]
    offset["seconds"] = 0

    client.post(
        reverse(
            "plugins:netbox_librenms_plugin:sync_device_ip_addresses", kwargs={"object_type": "device", "pk": device.pk}
        ),
        {"server_key": "default", "force_conflict": "198.18.5.10/24", "conflict_intent": intent},
    )

    blue_ip.refresh_from_db()
    assert blue_ip.assigned_object == holder


@pytest.mark.django_db
def test_a_repeated_confirmation_checkbox_counts_its_row_once(client, settings):
    """One confirmed management row, posted twice, is one row: the primary IP is set."""
    from netbox_librenms_plugin.tests.source_snapshot_helpers import ip_address_row, seed_ip_snapshot

    _configure_test_server(settings)
    blue = VRF.objects.create(name="Repeated Blue")
    device = seed_mapping(make_device("ip-confirm-repeated"), "default", own=42)
    target = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(target, "default", own=7001)
    holder = make_interface(device, "Ethernet2", iface_type="1000base-t")
    IPAddress.objects.create(address="198.18.6.20/24", vrf=blue, assigned_object=holder)
    seed_ip_snapshot(
        device,
        [ip_address_row("198.18.6.20", 7001)],
        [{"port_id": 7001, "ifName": "Ethernet1"}],
        device={"ip": "198.18.6.20"},
    )
    client.force_login(make_superuser("ip-confirm-repeated-user"))
    row = "198.18.6.20/24"
    intent = submit_ip_selection(client, device, [row], vrfs={row: str(blue.pk)}, headers=HTMX).context["conflicts"][0][
        "intent"
    ]

    client.post(
        reverse(
            "plugins:netbox_librenms_plugin:sync_device_ip_addresses", kwargs={"object_type": "device", "pk": device.pk}
        ),
        {
            "server_key": "default",
            "force_conflict": [row, row],
            "conflict_intent": intent,
            "set-primary-ip-toggle": "on",
        },
    )

    device.refresh_from_db()
    assert device.primary_ip4 is not None
    assert device.primary_ip4.assigned_object == target


@pytest.mark.django_db
def test_a_force_checkbox_without_a_valid_intent_syncs_nothing(client, settings, live_librenms):
    """An expired confirmation must drop its row, not sync it against the Global VRF."""
    # The checkbox and its signed intent post together, so a token that has aged past max_age
    # leaves the checkbox posting alone. The confirmation form carries no vrf_<row_id> field,
    # so the row would be classified against Global and a third address row created.
    _configure_test_server(settings)
    blue = VRF.objects.create(name="Stale Intent Blue")
    red = VRF.objects.create(name="Stale Intent Red")
    device = seed_mapping(make_device("ip-stale-intent"), "default", own=42)
    target = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(target, "default", own=7001)
    blue_current = make_interface(device, "Ethernet2", iface_type="1000base-t")
    red_current = make_interface(device, "Ethernet3", iface_type="1000base-t")
    blue_ip = IPAddress.objects.create(address="198.18.4.10/24", vrf=blue, assigned_object=blue_current)
    red_ip = IPAddress.objects.create(address="198.18.4.10/24", vrf=red, assigned_object=red_current)
    client.force_login(make_superuser("ip-stale-intent-user"))
    assert _refresh_ip_snapshot(client, device, "198.18.4.10", 24, live_librenms).status_code == 200

    sync_url = reverse(
        "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
        kwargs={"object_type": "device", "pk": device.pk},
    )
    conflict_response = submit_ip_selection(
        client, device, ["198.18.4.10/24"], vrfs={"198.18.4.10/24": str(blue.pk)}, headers=HTMX
    )

    assert conflict_response.status_code == 200
    assert conflict_response.context["conflicts"][0]["forceable"] is True

    force_response = client.post(
        sync_url,
        {
            "server_key": "default",
            "force_conflict": "198.18.4.10/24",
            "conflict_intent": "expired-token",
        },
        HTTP_HX_REQUEST="true",
    )

    assert force_response.status_code == 200
    assert _message_texts(force_response) == [
        "IP address confirmation is invalid or has expired. Refresh the IP data and try again."
    ]
    assert not IPAddress.objects.filter(address="198.18.4.10/24", vrf__isnull=True).exists()
    blue_ip.refresh_from_db()
    red_ip.refresh_from_db()
    assert blue_ip.assigned_object == blue_current
    assert red_ip.assigned_object == red_current
    assert target.ip_addresses.count() == 0


@pytest.mark.django_db
def test_sync_creates_an_independent_global_row_when_other_vrfs_are_ambiguous(client, settings, live_librenms):
    """Rows in other VRFs must not block creation in the explicitly selected Global VRF."""
    _configure_test_server(settings)
    blue = VRF.objects.create(name="Independent Blue")
    red = VRF.objects.create(name="Independent Red")
    device = seed_mapping(make_device("ip-vrf-independent-create"), "default", own=42)
    target = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(target, "default", own=7001)
    blue_interface = make_interface(device, "Ethernet2", iface_type="1000base-t")
    red_interface = make_interface(device, "Ethernet3", iface_type="1000base-t")
    blue_ip = IPAddress.objects.create(address="198.18.11.10/24", vrf=blue, assigned_object=blue_interface)
    red_ip = IPAddress.objects.create(address="198.18.11.10/24", vrf=red, assigned_object=red_interface)
    client.force_login(make_superuser("ip-vrf-independent-create-user"))
    assert _refresh_ip_snapshot(client, device, "198.18.11.10", 24, live_librenms).status_code == 200

    response = submit_ip_selection(client, device, ["198.18.11.10/24"], vrfs={"198.18.11.10/24": ""}, headers=HTMX)

    assert response.status_code == 200
    assert response["HX-Reswap"] == "none"
    global_ip = IPAddress.objects.get(address="198.18.11.10/24", vrf=None)
    assert global_ip.assigned_object == target
    blue_ip.refresh_from_db()
    red_ip.refresh_from_db()
    assert blue_ip.assigned_object == blue_interface
    assert red_ip.assigned_object == red_interface


def _bound_device_on_a_refreshed_ip_row(client, settings, live_librenms, name, address, prefix_length):
    """Return a device whose interface is bound to LibreNMS port 7001, with that IP row in the snapshot."""
    _configure_test_server(settings)
    device = seed_mapping(make_device(name), "default", own=42)
    target = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(target, "default", own=7001)
    client.force_login(make_superuser(f"{name}-user"))
    assert _refresh_ip_snapshot(client, device, address, prefix_length, live_librenms).status_code == 200
    return device, target


@pytest.mark.django_db
@pytest.mark.parametrize(("address", "prefix_length"), [("198.18.13.10", 24), ("2001:db8:13::10", 64)])
def test_ip_sync_gives_a_created_ip_a_netaddr_address(client, settings, live_librenms, address, prefix_length):
    """A post_save receiver that parses the address, as netbox-dns IPAM sync does, must see a netaddr value."""
    row_id = f"{address}/{prefix_length}"
    device, target = _bound_device_on_a_refreshed_ip_row(
        client, settings, live_librenms, f"ip-netaddr-create-{prefix_length}", address, prefix_length
    )

    with _receiver_parses_the_saved_ip_address():
        response = submit_ip_selection(client, device, [row_id], headers=HTMX)

    assert response.status_code == 200
    assert not [text for text in _message_texts(response) if "Failed" in text]
    assert IPAddress.objects.get(address=row_id, vrf=None).assigned_object == target


@pytest.mark.django_db
def test_confirmed_prefix_change_gives_the_ip_a_netaddr_address(client, settings, live_librenms):
    """The confirmed prefix change saves a netaddr address, so a post_save receiver can parse it."""
    row_id = "198.18.14.10/24"
    device, target = _bound_device_on_a_refreshed_ip_row(
        client, settings, live_librenms, "ip-netaddr-prefix", "198.18.14.10", 24
    )
    existing = IPAddress.objects.create(address="198.18.14.10/32", status="active")
    sync_url = reverse(
        "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
        kwargs={"object_type": "device", "pk": device.pk},
    )
    response = submit_ip_selection(client, device, [row_id], headers=HTMX)
    conflict = response.context["conflicts"][0]
    assert "different prefix length" in conflict["reason"]

    with _receiver_parses_the_saved_ip_address():
        force_response = client.post(
            sync_url,
            {"server_key": "default", "force_conflict": row_id, "conflict_intent": conflict["intent"]},
            HTTP_HX_REQUEST="true",
        )

    assert force_response.status_code == 200
    assert not [text for text in _message_texts(force_response) if "Failed" in text]
    existing.refresh_from_db()
    assert str(existing.address) == row_id
    assert existing.assigned_object == target


@pytest.mark.django_db
@pytest.mark.parametrize("address,prefix", [("2001:db8:2::10", 64), ("::198.18.0.1", 128)])
def test_vrf_change_requires_confirmation_and_moves_the_identified_row(
    client, settings, address, prefix, live_librenms
):
    """Changing the VRF dropdown must confirm and then move the exact cached IP row."""
    from ipaddress import ip_interface

    row_id = str(ip_interface(f"{address}/{prefix}"))
    _configure_test_server(settings)
    source_vrf = VRF.objects.create(name="Source VRF")
    destination_vrf = VRF.objects.create(name="Destination VRF")
    device = seed_mapping(make_device("ip-vrf-move"), "default", own=42)
    target = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(target, "default", own=7001)
    source_interface = make_interface(device, "Ethernet2", iface_type="1000base-t")
    existing = IPAddress.objects.create(address=row_id, vrf=source_vrf, assigned_object=source_interface)
    client.force_login(make_superuser("ip-vrf-move-user"))
    assert _refresh_ip_snapshot(client, device, address, prefix, live_librenms).status_code == 200
    sync_url = reverse(
        "plugins:netbox_librenms_plugin:sync_device_ip_addresses", kwargs={"object_type": "device", "pk": device.pk}
    )
    conflict_response = submit_ip_selection(
        client, device, [row_id], vrfs={row_id: str(destination_vrf.pk)}, headers=HTMX
    )
    assert conflict_response.status_code == 200
    conflict = conflict_response.context["conflicts"][0]
    assert conflict["target_vrf"] == "Destination VRF"
    existing.refresh_from_db()
    assert existing.vrf == source_vrf
    assert existing.assigned_object == source_interface
    force_response = client.post(
        sync_url,
        {"server_key": "default", "force_all": "1", "conflict_intent": conflict["intent"]},
        HTTP_HX_REQUEST="true",
    )
    assert force_response.status_code == 200
    existing.refresh_from_db()
    assert existing.vrf == destination_vrf
    assert existing.assigned_object == target
    assert_update_logged(existing, "vrf", source_vrf.pk, destination_vrf.pk)


@pytest.mark.django_db
def test_confirmed_vrf_move_fails_when_the_destination_changes(client, settings, live_librenms):
    """A force intent must recheck same-host rows inside its signed destination VRF."""
    _configure_test_server(settings)
    source_vrf = VRF.objects.create(name="Stable Source VRF")
    destination_vrf = VRF.objects.create(name="Changing Destination VRF")
    device = seed_mapping(make_device("ip-vrf-stale-destination"), "default", own=42)
    target = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(target, "default", own=7001)
    source_interface = make_interface(device, "Ethernet2", iface_type="1000base-t")
    existing = IPAddress.objects.create(
        address="198.18.6.10/24",
        vrf=source_vrf,
        assigned_object=source_interface,
    )
    client.force_login(make_superuser("ip-vrf-stale-destination-user"))
    assert _refresh_ip_snapshot(client, device, "198.18.6.10", 24, live_librenms).status_code == 200

    sync_url = reverse(
        "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
        kwargs={"object_type": "device", "pk": device.pk},
    )
    conflict_response = submit_ip_selection(
        client, device, ["198.18.6.10/24"], vrfs={"198.18.6.10/24": str(destination_vrf.pk)}, headers=HTMX
    )
    conflict = conflict_response.context["conflicts"][0]

    destination_blocker = IPAddress.objects.create(
        address="198.18.6.10/32",
        vrf=destination_vrf,
        status="active",
    )
    force_response = client.post(
        sync_url,
        {
            "server_key": "default",
            "force_all": "1",
            "conflict_intent": conflict["intent"],
        },
        HTTP_HX_REQUEST="true",
    )

    assert force_response.status_code == 200
    existing.refresh_from_db()
    destination_blocker.refresh_from_db()
    assert existing.vrf == source_vrf
    assert existing.assigned_object == source_interface
    assert str(destination_blocker.address) == "198.18.6.10/32"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("address", "incoming_prefix", "existing_address", "primary_field"),
    [
        ("198.18.4.10", 24, "198.18.4.10/32", "primary_ip4"),
        ("2001:db8:4::10", 64, "2001:db8:4::10/128", "primary_ip6"),
    ],
)
def test_same_host_with_a_different_prefix_requires_confirmation_before_update(
    client, settings, live_librenms, address, incoming_prefix, existing_address, primary_field
):
    """Force must update one confirmed VRF-scoped row without replacing its primary-IP identity."""
    _configure_test_server(settings)
    vrf = VRF.objects.create(name=f"Prefix VRF {incoming_prefix}")
    other_vrf = VRF.objects.create(name=f"Other Prefix VRF {incoming_prefix}")
    device = seed_mapping(make_device(f"ip-prefix-vrf-{incoming_prefix}"), "default", own=42)
    target = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(target, "default", own=7001)
    existing = IPAddress.objects.create(address=existing_address, vrf=vrf, status="active")
    other_vrf_ip = IPAddress.objects.create(address=existing_address, vrf=other_vrf, status="active")
    type(device).objects.filter(pk=device.pk).update(**{f"{primary_field}_id": existing.pk})
    client.force_login(make_superuser(f"ip-prefix-vrf-user-{incoming_prefix}"))
    assert _refresh_ip_snapshot(client, device, address, incoming_prefix, live_librenms).status_code == 200
    row_id = f"{address}/{incoming_prefix}"

    sync_url = reverse(
        "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
        kwargs={"object_type": "device", "pk": device.pk},
    )
    response = submit_ip_selection(client, device, [row_id], vrfs={row_id: str(vrf.pk)}, headers=HTMX)

    assert response.status_code == 200
    conflict = response.context["conflicts"][0]
    assert conflict["forceable"] is True
    assert "different prefix length" in conflict["reason"]
    existing.refresh_from_db()
    assert str(existing.address) == existing_address
    assert not IPAddress.objects.filter(address=row_id, vrf=vrf).exists()

    force_response = client.post(
        sync_url,
        {
            "server_key": "default",
            "force_conflict": row_id,
            "conflict_intent": conflict["intent"],
        },
        HTTP_HX_REQUEST="true",
    )

    assert answers_in_place(force_response)
    existing.refresh_from_db()
    other_vrf_ip.refresh_from_db()
    device.refresh_from_db()
    assert str(existing.address) == row_id
    assert existing.vrf == vrf
    assert existing.assigned_object == target
    assert getattr(device, f"{primary_field}_id") == existing.pk
    assert str(other_vrf_ip.address) == existing_address
    assert other_vrf_ip.vrf == other_vrf
    assert other_vrf_ip.assigned_object is None
    assert_update_logged(existing, "address", existing_address, row_id)


@pytest.mark.django_db
def test_ip_table_render_reads_only_the_reported_addresses(client, settings, live_librenms):
    """The render must not load every IPAddress row in the deployment."""
    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-scan-scope"), "default", own=42)
    interface = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(interface, "default", own=7001)
    for host in range(10, 20):
        make_ip(f"203.0.113.{host}/24")
    client.force_login(make_superuser("ip-scan-scope-user"))

    with CaptureQueriesContext(connection) as queries:
        response = _refresh_ip_snapshot(client, device, "198.18.30.10", 24, live_librenms)

    assert response.status_code == 200
    address_reads = [query["sql"] for query in queries.captured_queries if 'FROM "ipam_ipaddress"' in query["sql"]]
    assert address_reads
    unfiltered_reads = [sql for sql in address_reads if "WHERE" not in sql.upper()]
    assert unfiltered_reads == [], unfiltered_reads


@pytest.mark.django_db
def test_sync_without_a_selection_reports_the_empty_selection_error(client, settings):
    """A cached snapshot with no selected row must report the selection error, not a cache miss."""
    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-empty-selection"), "default", own=42)
    interface = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(interface, "default", own=7001)
    _seed_ip_rows(device, [_ip_row("198.18.32.10", 7001, "Ethernet1")])
    client.force_login(make_superuser("ip-empty-selection-user"))

    response = submit_ip_selection(client, device, [])

    assert response.status_code == 302
    assert "No IP addresses selected for synchronization." in _message_texts(response)
    assert not IPAddress.objects.filter(address="198.18.32.10/24").exists()


@pytest.mark.django_db
def test_create_missing_interfaces_requires_change_scope_for_the_new_interface(client, settings):
    """A constrained change grant must fail the row closed instead of populating the new row."""
    from dcim.models import Device, Interface

    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-create-scope"), "default", own=42)
    user = make_user_with_perms("ip-create-scope-user", [])
    user = grant(user, "view", Device, constraints={"pk": device.pk})
    user = grant(user, "view", Interface)
    user = grant(user, "add", Interface)
    # The add grant is unconstrained, the change grant excludes the row this sync creates.
    user = grant(user, "change", Interface, constraints={"name": "another-interface"})
    user = grant(user, "add", IPAddress)
    user = grant(user, "change", IPAddress)
    client.force_login(user)
    _seed_ip_rows(
        device,
        [
            _ip_row(
                "198.18.30.10", 7030, "Ethernet1", ifType="ethernetCsmacd", ifAlias="Populated by the unscoped writer"
            )
        ],
    )
    response = submit_ip_selection(client, device, ["198.18.30.10/24"], **{"create-missing-interfaces-toggle": "on"})

    assert response.status_code == 302
    # The row runs inside transaction.atomic(), so failing closed rolls the creation back.
    assert not Interface.objects.filter(device=device, name="Ethernet1").exists()
    # No assigned_object filter: an unassigned orphan would also mean the rollback was partial.
    assert not IPAddress.objects.filter(address="198.18.30.10/24").exists()


@pytest.mark.django_db
def test_create_missing_interfaces_is_refused_without_add_and_change_grants(client, settings):
    """A view-only caller must not reach interface creation, at the gate or the writer."""
    from dcim.models import Device, Interface

    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-view-only"), "default", own=42)
    # Deliberately view-only on both models, plus the IP grants the row would otherwise need.
    user = make_user_with_perms("ip-view-only-user", [])
    user = grant(user, "view", Device, constraints={"pk": device.pk})
    user = grant(user, "view", Interface)
    user = grant(user, "view", IPAddress)
    user = grant(user, "add", IPAddress)
    user = grant(user, "change", IPAddress)
    client.force_login(user)
    _seed_ip_rows(device, [_ip_row("198.18.32.10", 7032, "Ethernet1", ifType="ethernetCsmacd")])

    response = submit_ip_selection(client, device, ["198.18.32.10/24"], **{"create-missing-interfaces-toggle": "on"})

    assert response.status_code in (302, 403)
    assert not Interface.objects.filter(device=device, name="Ethernet1").exists()
    assert not IPAddress.objects.filter(address="198.18.32.10/24").exists()

    # Positive control: the identical request succeeds once the caller holds add and change, so
    # the refusal above is the permission gate and not an unrelated failure earlier in the flow.
    user = grant(user, "add", Interface)
    user = grant(user, "change", Interface)
    client.force_login(user)

    allowed = submit_ip_selection(client, device, ["198.18.32.10/24"], **{"create-missing-interfaces-toggle": "on"})

    assert allowed.status_code == 302
    created = Interface.objects.get(device=device, name="Ethernet1")
    # The interface alone does not prove the row completed: assert the address the sync exists for.
    assert IPAddress.objects.get(address="198.18.32.10/24").assigned_object == created


@pytest.mark.django_db
def test_create_missing_interfaces_toggle_survives_a_table_refresh(client, settings, live_librenms):
    """The refreshed fragment must re-check the toggle the user posted, not silently drop it."""
    from netbox_librenms_plugin.tests._html_helpers import open_tags

    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-toggle-state"), "default", own=42)
    client.force_login(make_superuser("ip-toggle-state-user"))
    refresh_url = reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[device.pk])
    rows = [{"address": "198.18.31.10", "prefix_length": 24, "port_id": 7031, "interface": "Ethernet1"}]

    def _refresh(payload):
        _serve_librenms_ip_rows(live_librenms.server, rows, device_name=device.name)
        response = client.post(refresh_url, payload, HTTP_HX_REQUEST="true")
        assert response.status_code == 200
        html = response.content.decode()
        assert 'id="create-missing-interfaces-toggle-cb"' in html
        return next(
            attributes
            for attributes in open_tags(html, "input")
            if attributes.get("id") == "create-missing-interfaces-toggle-cb"
        )

    base = {"server_key": "default", "interface_name_field": "ifName"}
    # Positive control: without the toggle the box must stay clear, so the assertion below
    # cannot pass just because "checked" appears somewhere in the element.
    assert "checked" not in _refresh(base)
    assert "checked" in _refresh({**base, "create-missing-interfaces-toggle": "on"})


@pytest.mark.django_db
@pytest.mark.parametrize("cached_port_id", [7, "007", "+7", " 7 "])
def test_ambiguous_port_identity_cannot_bind_an_unrelated_named_interface(
    client, settings, cached_port_id, live_librenms
):
    """A stale name must not override an ambiguous stable LibreNMS port identity."""

    _configure_test_server(settings)
    device = seed_mapping(make_device("ambiguous-ip-port"), "default", own=42)
    for name, port_id in [("duplicate-a", 7), ("duplicate-b", 7), ("eth0", 9)]:
        interface = make_interface(device, name)
        seed_mapping(interface, own=port_id, save=False)
        interface.save()
    _seed_ip_rows(device, [_ip_row("198.18.21.10", cached_port_id, "eth0")])
    client.force_login(make_superuser("ambiguous-ip-port-user"))
    response = submit_ip_selection(client, device, ["198.18.21.10/24"])
    assert response.status_code == 302
    assert not IPAddress.objects.filter(address="198.18.21.10/24").exists()
    assert any(
        ("Skipped (no matching NetBox interface): 198.18.21.10/24" in message for message in _message_texts(response))
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("name_field", "shown_name", "other_name"), [("ifDescr", "Ethernet1", "Eth1"), ("ifName", "Eth1", "Ethernet1")]
)
def test_the_sync_creates_the_interface_name_that_the_table_shows(
    client, settings, live_librenms, name_field, shown_name, other_name
):
    """The tab form posts to a URL with the page's name field, so the sync uses the field of the table."""
    import html
    import re

    from dcim.models import Interface

    _configure_test_server(settings)
    device = seed_mapping(make_device(f"ip-naming-field-{name_field}"), "default", own=42)
    client.force_login(make_superuser(f"ip-naming-field-{name_field}-user"))
    rows = [_ip_row("198.18.23.1", 7023, "Eth1", ifDescr="Ethernet1", ifType="ethernetCsmacd")]
    _serve_librenms_ip_rows(live_librenms.server, rows, device_name=device.name)
    refreshed = client.post(
        reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[device.pk]),
        {"server_key": "default", "interface_name_field": "ifName"},
        HTTP_HX_REQUEST="true",
    )
    assert refreshed.status_code == 200
    page = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk]),
        {"tab": "ipaddresses", "server_key": "default", "interface_name_field": name_field},
    )
    assert page.status_code == 200
    (row,) = list(page.context["ip_sync"]["table"].data)
    assert row["interface_name"] == shown_name
    sync_path = reverse(
        "plugins:netbox_librenms_plugin:sync_device_ip_addresses", kwargs={"object_type": "device", "pk": device.pk}
    )
    # Post where the rendered form posts, as a browser does.
    (action,) = set(re.findall(rf'action="({re.escape(sync_path)}[^"]*)"', page.content.decode()))
    draft = select_ip_rows(client, device, ["198.18.23.1/24"], interface_name_field=name_field)
    response = client.post(
        html.unescape(action),
        {"server_key": "default", "create-missing-interfaces-toggle": "on", **draft},
    )
    assert response.status_code == 302
    interface = Interface.objects.get(device=device, name=shown_name)
    assert IPAddress.objects.get(address="198.18.23.1/24").assigned_object == interface
    assert not Interface.objects.filter(device=device, name=other_name).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("existing_first", [False, True])
@pytest.mark.parametrize("bound_port_ids", [False, True])
@pytest.mark.parametrize("member_source", [False, True])
@pytest.mark.parametrize("set_primary", [False, True])
def test_duplicate_source_addresses_have_independent_vrf_controls_and_writes(
    client, settings, existing_first, bound_port_ids, member_source, set_primary, live_librenms
):
    """Equal addresses on separate source ports must retain independent VRF assignments."""
    _configure_test_server(settings)
    device = seed_mapping(make_device("duplicate-source-addresses"), "default", own=42)
    source_device = device
    if member_source:
        from dcim.models import VirtualChassis

        source_device = make_device("duplicate-source-member")
        chassis = VirtualChassis.objects.create(name="duplicate-source-chassis", master=device)
        device.virtual_chassis = chassis
        device.vc_position = 1
        device.save()
        source_device.virtual_chassis = chassis
        source_device.vc_position = 2
        source_device.save()
    interfaces = [make_interface(source_device, "Ethernet1"), make_interface(device, "Ethernet2")]
    vrfs = [VRF.objects.create(name=name) for name in ("Source Blue", "Source Red")]
    for port_id, interface in zip((7001, 7002), interfaces, strict=True):
        if bound_port_ids:
            seed_mapping(interface, "default", own=port_id)
    existing = None
    if existing_first:
        existing = IPAddress.objects.create(address="198.18.22.1/24", vrf=vrfs[0], assigned_object=interfaces[0])
    source_rows = [
        {"address": "198.18.22.1", "prefix_length": 24, "port_id": port_id, "interface": interface.name}
        for port_id, interface in zip((7001, 7002), interfaces, strict=True)
    ]
    client.force_login(make_superuser("duplicate-source-addresses-user"))
    refresh_url = reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[device.pk])
    # Both rows hold the management address, which the snapshot's device record carries.
    _serve_librenms_ip_rows(live_librenms.server, source_rows, device_name=device.name, management_ip="198.18.22.1")
    refreshed = client.post(
        refresh_url, {"server_key": "default", "interface_name_field": "ifName"}, HTTP_HX_REQUEST="true"
    )
    assert refreshed.status_code == 200
    rows = list(refreshed.context["ip_sync"]["table"].data)
    keys = [row.get("row_id", row["ip_with_mask"]) for row in rows]
    assert len(set(keys)) == 2
    html = refreshed.content.decode()
    for key in keys:
        assert f'id="vrf_select_{key}"' in html
        assert f'value="{key}"' in html
    assert rows[1].get("netbox_ip_id") is None
    if existing is not None:
        assert rows[0].get("netbox_ip_id") == existing.pk
        assert rows[0]["vrf_id"] == vrfs[0].pk
    chosen = read_ip_row(client, device, keys[1], vrf=str(vrfs[1].pk))
    assert f'value="{keys[1]}"' in chosen.status
    assert chosen.shown_vrf == str(vrfs[1].pk)
    response = submit_ip_selection(
        client,
        device,
        keys,
        vrfs={key: str(vrf.pk) for key, vrf in zip(keys, vrfs, strict=True)},
        headers=HTMX,
        set_primary_ip="on" if set_primary else "off",
    )
    assert response.status_code == 200
    assert response["HX-Reswap"] == "none"
    for interface, vrf in zip(interfaces, vrfs, strict=True):
        assert IPAddress.objects.get(address="198.18.22.1/24", vrf=vrf).assigned_object == interface
    if existing is not None:
        existing.refresh_from_db()
        assert existing.vrf == vrfs[0]
        assert existing.assigned_object == interfaces[0]
    device.refresh_from_db()
    assert device.primary_ip4_id is None
    if set_primary:
        assert any(("multiple selected source rows" in str(message) for message in get_messages(response.wsgi_request)))


@pytest.mark.django_db
def test_netbox_only_interfaces_respect_view_scope(client, settings, live_librenms):
    """The unmatched-interface list must not disclose restricted interfaces."""
    from dcim.models import Device, Interface

    _configure_test_server(settings)
    device = seed_mapping(make_device("netbox-only-scope"), "default", own=42)
    visible = make_interface(device, "visible-interface")
    hidden = make_interface(device, "hidden-interface")
    hidden.description = "restricted-description"
    hidden.save()
    user = make_user_with_perms("netbox-only-scope-user", [("view", Device)])
    user = grant(user, "view", Interface, constraints={"pk": visible.pk})
    client.force_login(user)
    seed_interfaces_snapshot(device, [{"port_id": 7010, "ifName": "remote-only", "ifDescr": "remote-only"}])
    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk]),
        {"tab": "interfaces", "server_key": "default", "interface_name_field": "ifName"},
    )
    assert response.status_code == 200
    rows = response.context["interface_sync"]["netbox_only_interfaces"]
    assert [row["id"] for row in rows] == [visible.pk]
    assert b"restricted-description" not in response.content


@pytest.mark.django_db
def test_unchanged_compatible_ipv6_address_has_no_prefix_conflict(client, settings, live_librenms):
    """Equivalent IPv6 representations identify the same existing address."""
    _configure_test_server(settings)
    device = seed_mapping(make_device("compatible-ipv6-device"), "default", own=42)
    interface = make_interface(device, "Ethernet1", iface_type="1000base-t")
    seed_mapping(interface, "default", own=7001)
    existing = IPAddress.objects.create(address="::198.18.0.1/128", assigned_object=interface)
    client.force_login(make_superuser("compatible-ipv6-user"))
    assert _refresh_ip_snapshot(client, device, "::198.18.0.1", 128, live_librenms).status_code == 200
    response = submit_ip_selection(client, device, ["::c612:1/128"], headers=HTMX)
    assert response.status_code == 200
    assert response["HX-Reswap"] == "none"
    assert IPAddress.objects.filter(address="::198.18.0.1/128").count() == 1
    existing.refresh_from_db()
    assert existing.assigned_object == interface


@pytest.mark.django_db
@pytest.mark.parametrize("row_id", ["", "bad", "198.18.22.1/24@bad"])
def test_a_vrf_choice_rejects_a_malformed_source_row_identity(client, settings, row_id):
    """An invalid row key in the VRF choice command must return a client error, without a server crash."""
    _configure_test_server(settings)
    device = seed_mapping(make_device("invalid-source-selector"), "default", own=42)
    client.force_login(make_superuser("invalid-source-selector-user"))
    _seed_ip_rows(device, [_ip_row("198.18.22.1", 7001, "Ethernet1")])
    table = ip_tab(client, device).table

    response = client.post(
        table["data-choice-url"],
        {
            "draft_id": table["data-draft-id"],
            "expected_revision": table["data-draft-revision"],
            "row": row_id,
            "value": "",
        },
    )

    assert response.status_code == 400
    assert ip_tab(client, device).table["data-draft-revision"] == table["data-draft-revision"]


@pytest.mark.django_db
def test_ip_sync_post_refuses_a_snapshot_of_a_host_id_that_is_now_the_oob_id(client, settings):
    """Older code stored the controller ID in both slots; a snapshot of that ID as the host writes nothing."""
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_malformed_entry

    _configure_test_server(settings)
    device = seed_mapping(make_device("ip-host-id-is-the-oob-id"), "default", own=505)
    interface = seed_mapping(make_interface(device, "Ethernet1", iface_type="1000base-t"), "default", own=7020)
    _seed_ip_rows(device, [_ip_row("198.18.20.10", 7020, "Ethernet1")])
    client.force_login(make_superuser("ip-host-id-is-the-oob-id-user"))
    draft = select_ip_rows(client, device, ["198.18.20.10/24"])
    seed_malformed_entry(device, "default", {"id": 505, "oob": {"id": 505, "type": "idrac"}})

    response = client.post(
        reverse(
            "plugins:netbox_librenms_plugin:sync_device_ip_addresses", kwargs={"object_type": "device", "pk": device.pk}
        ),
        {"server_key": "default", **draft},
    )

    assert response.status_code == 302
    assert not IPAddress.objects.filter(address="198.18.20.10/24").exists()
    assert interface.ip_addresses.count() == 0
    assert "Cache has expired. Please refresh the IP data." in _message_texts(response)
    assert source_cache.read(device, Resource.IP_ADDRESSES, "default") is None
