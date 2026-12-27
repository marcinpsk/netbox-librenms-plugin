"""Integration tests for device synchronization tables and JSON endpoints."""

import pytest

from netbox_librenms_plugin.tables.cables import LibreNMSCableTable, VCCableTable
from netbox_librenms_plugin.tables.interfaces import LibreNMSInterfaceTable, VCInterfaceTable
from netbox_librenms_plugin.tables.modules import LibreNMSModuleTable, VCModuleTable
from netbox_librenms_plugin.tests.conftest import (
    make_device,
    make_interface,
    make_superuser,
    make_virtual_chassis_members,
)
from netbox_librenms_plugin.tests.view_test_helpers import make_request, make_user_with_perms
from netbox_librenms_plugin.views.object_sync.devices import (
    DeviceCableTableView,
    DeviceInterfaceTableView,
    DeviceModuleTableView,
)


SERVER_KEY = "default"


def _bind_api(view, request, live_librenms):
    view.request = request
    view._librenms_api = live_librenms.api
    return view


def _port(port_id=4001, name="Ethernet1"):
    return {
        "port_id": port_id,
        "ifName": name,
        "ifDescr": name,
        "ifAlias": "Server uplink",
        "ifType": "ethernetCsmacd",
        "ifSpeed": 1_000_000_000,
        "ifPhysAddress": "",
        "ifMtu": 1500,
        "ifAdminStatus": "up",
        "ifOperStatus": "up",
    }


@pytest.mark.django_db
class TestDeviceTables:
    def test_interface_view_reads_real_device_interfaces(self, live_librenms):
        device = make_device("device-interface-table")
        first = make_interface(device, "Ethernet1")
        second = make_interface(device, "Ethernet2")
        request = make_request("get", user=make_superuser("device-interface-table-user"), path="/sync/")
        view = _bind_api(DeviceInterfaceTableView(), request, live_librenms)

        assert list(view.get_interfaces(device)) == [first, second]

    def test_non_chassis_device_uses_standard_interface_table(self, live_librenms):
        device = make_device("device-interface-standard")
        request = make_request("get", user=make_superuser("device-interface-standard-user"), path="/sync/")
        view = _bind_api(DeviceInterfaceTableView(), request, live_librenms)

        table = view.get_table([_port()], device, "ifName")

        assert isinstance(table, LibreNMSInterfaceTable)

    def test_chassis_member_uses_virtual_chassis_interface_table(self, live_librenms):
        _chassis, (device, _sibling) = make_virtual_chassis_members("device-interface-vc")
        request = make_request("get", user=make_superuser("device-interface-vc-user"), path="/sync/")
        view = _bind_api(DeviceInterfaceTableView(), request, live_librenms)

        table = view.get_table([_port()], device, "ifName")

        assert isinstance(table, VCInterfaceTable)

    def test_cable_table_type_follows_virtual_chassis_membership(self, live_librenms):
        plain = make_device("device-cable-standard")
        _chassis, (member, _sibling) = make_virtual_chassis_members("device-cable-vc")
        user = make_superuser("device-cable-table-user")
        request = make_request("get", user=user, path="/sync/")
        view = _bind_api(DeviceCableTableView(), request, live_librenms)

        assert isinstance(view.get_table([], plain), LibreNMSCableTable)
        assert isinstance(view.get_table([], member), VCCableTable)

    def test_module_table_type_and_write_flags_follow_real_user_permissions(self, live_librenms):
        plain = make_device("device-module-standard")
        _chassis, (member, _sibling) = make_virtual_chassis_members("device-module-vc")
        request = make_request("get", user=make_superuser("device-module-table-user"), path="/sync/")
        view = _bind_api(DeviceModuleTableView(), request, live_librenms)

        plain_table = view.get_table([], plain)
        chassis_table = view.get_table([], member)

        assert isinstance(plain_table, LibreNMSModuleTable)
        assert isinstance(chassis_table, VCModuleTable)
        assert plain_table.can_install_module is True
        assert plain_table.can_change_interface is True

    def test_module_table_uses_the_active_render_server(self, live_librenms):
        device = make_device("device-module-active-server")
        request = make_request("get", user=make_superuser("device-module-active-server-user"), path="/sync/")
        view = _bind_api(DeviceModuleTableView(), request, live_librenms)
        view._active_server_key = "secondary"

        table = view.get_table([], device)

        assert table.server_key == "secondary"

    def test_read_only_user_gets_no_module_mutation_flags(self, live_librenms):
        device = make_device("device-module-read-only")
        user = make_user_with_perms("device-module-read-only-user", [], plugin_write=False)
        request = make_request("get", user=user, path="/sync/")
        view = _bind_api(DeviceModuleTableView(), request, live_librenms)

        table = view.get_table([], device)

        assert table.has_write_permission is False
        assert table.can_install_module is False
        assert table.can_update_module_serial is False
        assert table.can_replace_module is False
        assert table.can_move_module is False


@pytest.mark.django_db
def test_superuser_helper_reactivates_an_existing_user():
    from django.contrib.auth import get_user_model

    get_user_model().objects.filter(is_superuser=True, is_active=True).delete()
    user = get_user_model().objects.create(
        username="reactivated-superuser",
        is_active=False,
        is_superuser=False,
    )

    restored = make_superuser("reactivated-superuser")

    assert restored.pk == user.pk
    assert restored.is_active is True
    assert restored.is_superuser is True
