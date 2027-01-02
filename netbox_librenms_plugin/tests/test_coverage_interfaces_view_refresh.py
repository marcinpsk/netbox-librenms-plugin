"""
Refresh-path coverage for ``views/base/interfaces_view.py``.

The module's primary home is ``test_coverage_sync_interfaces.py`` (sync actions) and
``test_payload_hardening.py`` (cached render guards). This file covers the POST refresh
branches instead: the stale server key, the fail-closed lookup/fetch exits, and the OOB
controller merge. Every test drives the real view with a real request against the in-repo
loopback LibreNMS, so the real ``LibreNMSAPI`` performs the HTTP calls.
"""

from functools import partial

import pytest
from django.utils.html import escape

from netbox_librenms_plugin.tests.conftest import (
    bind_librenms_server,
    make_device,
    make_vm,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping, seed_stored_mapping
from netbox_librenms_plugin.tests.view_test_helpers import (
    make_request,
    make_superuser,
    message_texts,
    post as _post,
)


pytestmark = pytest.mark.django_db

SERVER_KEY = "alpha"


# The shared helpers in conftest take the server key; this module always uses its own.
_bind_server = partial(bind_librenms_server, server_key=SERVER_KEY)


def _map_device(device, own, *, oob=None):
    return seed_mapping(device, SERVER_KEY, own=own, oob=oob, oob_type="idrac")


def _refresh(view_class, device, server, settings, post_data=None):
    """Run the real interface refresh POST and return ``(response, view, request)``."""
    view = view_class()
    view._librenms_api = _bind_server(settings, server)
    request = make_request("post", {"server_key": SERVER_KEY, **(post_data or {})}, user=make_superuser())
    response = _post(view, request, pk=device.pk)
    return response, view, request


def _stored_rows(device):
    """Return the stored interfaces snapshot of *device*, assessed as the tab reads it, or None."""
    from netbox_librenms_plugin.tests.source_snapshot_helpers import interface_rows

    return interface_rows(device, server_key=SERVER_KEY)


def _tab_state(device):
    """Read the interfaces tab's sync-cache state record."""
    from django.core.cache import cache

    from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab

    coordinator = SyncCacheConsistency(device)
    return cache.get(coordinator.state_key(SyncTab.INTERFACES, SERVER_KEY))


@pytest.mark.django_db
class TestInterfaceViewSelectRelatedField:
    def test_vm_interface_index_joins_the_virtual_machine_owner(self):
        """The VM view must select_related virtual_machine; the device field would be a FieldError."""
        from netbox_librenms_plugin.views.object_sync.vms import VMInterfaceTableView

        from virtualization.models import VMInterface

        vm = make_vm("iface-vm-owner")
        VMInterface.objects.create(virtual_machine=vm, name="eth0")

        view = VMInterfaceTableView()

        assert view.get_select_related_field(vm) == "virtual_machine"
        maps = view._build_interface_lookup_maps([vm])[vm.pk]
        assert set(maps["by_name"]) == {"eth0"}


@pytest.mark.django_db
class TestInterfaceRefreshStaleServerKey:
    def test_unconfigured_posted_key_renders_the_error_partial(self, librenms_server, settings):
        """A POSTed key that no longer resolves errors and re-renders the partial, not a redirect."""
        from netbox_librenms_plugin.views.object_sync.devices import DeviceInterfaceTableView

        device = _map_device(make_device("iface-stale-key"), 5)
        view = DeviceInterfaceTableView()
        view._librenms_api = _bind_server(settings, librenms_server)
        request = make_request("post", {"server_key": "ghost"}, user=make_superuser())

        response = _post(view, request, pk=device.pk)

        assert response.status_code == 200
        assert "Location" not in response
        assert message_texts(request, "error") == ["Selected LibreNMS server is no longer configured."]
        # The partial is rendered under the still-bound client's key, not the rejected one.
        assert view.active_server_key == SERVER_KEY
        assert librenms_server.requests == []


@pytest.mark.django_db
class TestInterfaceRefreshFailClosedExits:
    def test_unmapped_device_renders_the_tab_and_records_a_failed_refresh(self, librenms_server, settings):
        """No LibreNMS mapping: error, refresh_failed state, and the tab on the POSTed server."""
        from netbox_librenms_plugin.views.object_sync.devices import DeviceInterfaceTableView

        device = make_device("iface-unmapped")

        response, _view, request = _refresh(DeviceInterfaceTableView, device, librenms_server, settings)

        assert response.status_code == 200
        assert "Location" not in response
        assert message_texts(request, "error") == ["Device not found in LibreNMS."]
        assert _tab_state(device)["state"] == "refresh_failed"

    def test_ports_fetch_failure_surfaces_the_librenms_error(self, librenms_server, settings):
        """A 404 on the ports endpoint renders the tab with the error that names the failed request."""
        from netbox_librenms_plugin.views.object_sync.devices import DeviceInterfaceTableView

        device = _map_device(make_device("iface-ports-404"), 11)
        librenms_server.register(
            "/api/v0/devices/11/ports", {"status": "error", "message": "Device does not exist"}, status=404
        )

        response, _view, request = _refresh(DeviceInterfaceTableView, device, librenms_server, settings)

        assert response.status_code == 200
        assert "Location" not in response
        (error,) = message_texts(request, "error")
        # The error names each failed source: the ports, and the port stack that the stub does not serve.
        assert "devices/11/ports was not obtained (Device does not exist)" in error
        assert "devices/11/port_stack" in error
        assert _tab_state(device)["state"] == "refresh_failed"

    def test_malformed_ports_payload_fails_closed(self, librenms_server, settings):
        """A 200 whose "ports" is not a list of dicts must render the tab, not 500 on enrichment."""
        from netbox_librenms_plugin.views.object_sync.devices import DeviceInterfaceTableView

        device = _map_device(make_device("iface-ports-malformed"), 12)
        librenms_server.register("/api/v0/devices/12/ports", {"status": "ok", "ports": "not-a-list"})

        response, _view, request = _refresh(DeviceInterfaceTableView, device, librenms_server, settings)

        assert response.status_code == 200
        assert "Location" not in response
        (error,) = message_texts(request, "error")
        assert "devices/12/ports was not obtained (LibreNMS returned a malformed response.)" in error
        assert _stored_rows(device) is None


@pytest.mark.django_db
class TestInterfaceRefreshFailureThroughTheUrl:
    @pytest.mark.parametrize(
        ("url_name", "make_owner"),
        [("device_interface_sync", make_device), ("vm_interface_sync", make_vm)],
    )
    def test_failed_refresh_answers_the_htmx_post_with_the_tab(
        self, client, librenms_server, settings, url_name, make_owner
    ):
        """The refresh URL accepts only POST, so a failed refresh must answer with the tab, not a redirect to it."""
        from django.urls import reverse

        owner = make_owner(f"iface-refresh-fail-{url_name}")
        _bind_server(settings, librenms_server)
        client.force_login(make_superuser())

        response = client.post(
            reverse(f"plugins:netbox_librenms_plugin:{url_name}", kwargs={"pk": owner.pk}),
            {"server_key": SERVER_KEY},
            HTTP_HX_REQUEST="true",
            follow=True,
        )

        assert response.redirect_chain == []
        assert response.status_code == 200
        assert "netbox_librenms_plugin/_interface_sync_content.html" in [t.name for t in response.templates]
        assert response.context["interface_sync"]["table"] is None
        assert response.context["interface_sync"]["server_key"] == SERVER_KEY
        assert "Device not found in LibreNMS." in response.content.decode()
        assert _tab_state(owner)["state"] == "refresh_failed"


@pytest.mark.django_db
class TestInterfaceRefreshOobMerge:
    def test_corrupt_oob_id_marks_the_snapshot_incomplete_and_renders_one_banner(self, librenms_server, settings):
        """A linked OOB controller with an uncoercible id must not be silently skipped."""
        from netbox_librenms_plugin.views.object_sync.devices import DeviceInterfaceTableView

        device = seed_stored_mapping(
            make_device("iface-oob-corrupt"),
            {SERVER_KEY: {"id": 21, "oob": {"id": "not-an-id", "type": "idrac"}}},
            save=True,
        )
        librenms_server.ports_response(device_id=21, ports=[{"port_id": 1, "ifName": "eth0"}])

        response, _view, request = _refresh(DeviceInterfaceTableView, device, librenms_server, settings)

        rows = _stored_rows(device)
        assert message_texts(request, "warning") == []
        assert len(rows["oob_blockers"]) == 1
        assert response.content.count(b'class="alert alert-warning d-flex align-items-center noprint"') == 1
        from netbox_librenms_plugin import source_cache
        from netbox_librenms_plugin.acquisition.registry import Resource
        from netbox_librenms_plugin.server_mappings import MappingRole

        snapshot = source_cache.read(device, Resource.INTERFACES, SERVER_KEY)
        assert snapshot.record(Resource.INTERFACES, "ports", MappingRole.OOB).request.path == "devices/oob/ports"
        assert len(message_texts(request, "success")) == 1
        assert rows["oob_incomplete"] is True
        # The corrupt id must never be turned into a request path. The refresh also reads the
        # port stack and the device OS, neither of which can be gated on the ports payload.
        paths = [r["path"] for r in librenms_server.requests]
        assert paths == ["/api/v0/devices/21/ports", "/api/v0/devices/21/port_stack", "/api/v0/devices/21"]
        assert not any("not-an-id" in path for path in paths)

    def test_a_broken_port_stack_rule_keeps_the_acquired_snapshot(self, librenms_server, settings):
        """The refresh stores the source snapshot; the tab assessment reads the rules and names the broken one."""
        from netbox_librenms_plugin.models import PortStackLagPattern, RuleConfigurationError
        from netbox_librenms_plugin.views.object_sync.devices import DeviceInterfaceTableView

        device = _map_device(make_device("iface-broken-port-stack-rule"), 23)
        librenms_server.ports_response(device_id=23, ports=[{"port_id": 1, "ifName": "eth0"}])
        librenms_server.device_info_response(device_id=23, hostname=device.name, os="rule-error-os")
        PortStackLagPattern.objects.bulk_create(
            [PortStackLagPattern(librenms_os="rule-error-os", lag_name_pattern="(")]
        )

        with pytest.raises(RuleConfigurationError):
            _refresh(DeviceInterfaceTableView, device, librenms_server, settings)

        assert _tab_state(device)["state"] == "ready"

    def test_oob_ports_merge_and_only_real_shared_macs_are_flagged(self, librenms_server, settings):
        """OOB rows merge in tagged _source=oob, and only a real MAC on both sides is a conflict."""
        from netbox_librenms_plugin.views.object_sync.devices import DeviceInterfaceTableView

        device = _map_device(make_device("iface-oob-merge"), 31, oob=32)
        librenms_server.ports_response(
            device_id=31,
            ports=[
                # Shared with the OOB side once the formatting is normalized.
                {"port_id": 1, "ifName": "eth0", "ifPhysAddress": "AA-BB-CC-DD-EE-01"},
                # A placeholder MAC present on both sides must not be a conflict.
                {"port_id": 2, "ifName": "eth1", "ifPhysAddress": "00:00:00:00:00:00"},
                # A null MAC must be treated as absent, not crash the refresh.
                {"port_id": 3, "ifName": "eth2", "ifPhysAddress": None},
                # Too short to be a MAC.
                {"port_id": 4, "ifName": "eth3", "ifPhysAddress": "aa:bb"},
            ],
        )
        librenms_server.ports_response(
            device_id=32,
            ports=[
                {"port_id": 91, "ifName": "idrac0", "ifPhysAddress": "aa:bb:cc:dd:ee:01"},
                {"port_id": 92, "ifName": "idrac1", "ifPhysAddress": "00-00-00-00-00-00"},
                {"port_id": 93, "ifName": "idrac2", "ifPhysAddress": "aa:bb"},
            ],
        )

        _response, _view, request = _refresh(DeviceInterfaceTableView, device, librenms_server, settings)

        assert len(message_texts(request, "success")) == 1 and message_texts(request, "warning") == []
        rows = _stored_rows(device)
        assert rows["oob_incomplete"] is False
        by_port_id = {port["port_id"]: port for port in rows["ports"]}
        assert [by_port_id[pid]["_source"] for pid in (1, 2, 3, 4)] == ["main"] * 4
        assert [by_port_id[pid]["_source"] for pid in (91, 92, 93)] == ["oob"] * 3
        conflicts = {pid for pid, port in by_port_id.items() if port.get("_dedup_conflict")}
        assert conflicts == {1, 91}

    def test_oob_ports_fetch_failure_keeps_host_rows_and_renders_one_banner(self, librenms_server, settings):
        """A failed OOB ports fetch keeps host rows, warns, and the snapshot reads as oob_incomplete."""
        from netbox_librenms_plugin.views.object_sync.devices import DeviceInterfaceTableView

        device = _map_device(make_device("iface-oob-fetch-fail"), 41, oob=42)
        librenms_server.ports_response(device_id=41, ports=[{"port_id": 1, "ifName": "eth0"}])
        # /api/v0/devices/42/ports stays unregistered, so the loopback answers 404.

        response, _view, request = _refresh(DeviceInterfaceTableView, device, librenms_server, settings)

        rows = _stored_rows(device)
        assert message_texts(request, "warning") == []
        assert len(rows["oob_blockers"]) == 1
        assert response.content.count(b'class="alert alert-warning d-flex align-items-center noprint"') == 1
        assert len(message_texts(request, "success")) == 1
        assert rows["oob_incomplete"] is True
        assert [port["port_id"] for port in rows["ports"]] == [1]
        assert "/api/v0/devices/42/ports" in [r["path"] for r in librenms_server.requests]

    def test_an_invalid_oob_link_gets_another_remedy_than_a_failed_fetch(self, client, librenms_server, settings):
        """A refresh can repair a failed OOB fetch, but not an OOB controller id that is not valid."""
        from django.urls import reverse

        _bind_server(settings, librenms_server)
        client.force_login(make_superuser())
        remedies = {}
        for name, librenms_id, oob_id in (("invalid", 61, "not-an-id"), ("fetch-failed", 62, 63)):
            entry = {"id": librenms_id, "oob": {"id": oob_id, "type": "idrac"}}
            device = seed_stored_mapping(make_device(f"iface-oob-{name}"), {SERVER_KEY: entry}, save=True)
            librenms_server.ports_response(device_id=librenms_id, ports=[{"port_id": librenms_id, "ifName": "eth0"}])
            response = client.post(
                reverse("plugins:netbox_librenms_plugin:device_interface_sync", kwargs={"pk": device.pk}),
                {"server_key": SERVER_KEY},
                HTTP_HX_REQUEST="true",
            )
            context = response.context["interface_sync"]
            (blocker,) = context["oob_blockers"]
            _before, _blocker, after = response.content.decode().partition(escape(blocker))
            remedies[name] = (context["oob_link_invalid"], after.partition("</div>")[0])

        assert [invalid for invalid, _text in remedies.values()] == [True, False]
        assert remedies["invalid"][1] != remedies["fetch-failed"][1]


@pytest.mark.django_db
class TestInterfaceContextNameField:
    def test_context_resolves_the_name_field_when_the_caller_passes_none(self, librenms_server, settings):
        """get_context_data resolves the interface name field from the request when given None."""
        from netbox_librenms_plugin.views.object_sync.devices import DeviceInterfaceTableView

        device = _map_device(make_device("iface-name-field"), 51)
        view = DeviceInterfaceTableView()
        view._librenms_api = _bind_server(settings, librenms_server)
        request = make_request("get", path="/?interface_name_field=ifDescr", user=make_superuser())
        request.GET = request.GET.copy()
        request.GET["interface_name_field"] = "ifDescr"
        view.setup(request)

        context = view.get_context_data(request, device, None, server_key=SERVER_KEY)

        assert context["interface_name_field"] == "ifDescr"
