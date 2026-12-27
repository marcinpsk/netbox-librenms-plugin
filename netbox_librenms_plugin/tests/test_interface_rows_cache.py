"""
The interfaces tab reuses its computed rows until an input of them changes, and loads its NetBox-only list on demand.

Every test renders the real tab fragment through a real request from a stored source snapshot, as a
refresh leaves it. NetBox interfaces, MAC addresses, VLANs and rules are real rows. A spy counts the
row computations; the real computation always runs.
"""

import re
from dataclasses import replace
from uuid import uuid4

import pytest
from dcim.models import Device, Interface, MACAddress
from django.contrib.auth import get_user_model
from ipam.models import VLAN
from users.models import ObjectPermission

from netbox_librenms_plugin import source_cache
from netbox_librenms_plugin.acquisition.registry import Resource
from netbox_librenms_plugin.models import InterfaceTypeMapping, PortStackLagPattern
from netbox_librenms_plugin.tests.conftest import configure_default_librenms_server
from netbox_librenms_plugin.tests.test_interface_sync_filters import (
    SERVER_KEY,
    _chassis,
    _fragment,
    _mixed_device,
    _port,
    _rows,
    _superuser_client,
    _tab,
)
from netbox_librenms_plugin.tests.interface_sync_post_helpers import dialog_url, without_evidence
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.source_snapshot_helpers import seed_interfaces_snapshot
from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
from netbox_librenms_plugin.views.base.interfaces_view import BaseInterfaceTableView

pytestmark = pytest.mark.django_db


@pytest.fixture
def computations(monkeypatch):
    """Count the row computations, and run each one."""
    calls = []
    compute = BaseInterfaceTableView._compute_interface_rows

    def counted(self, *args, **kwargs):
        calls.append(args[1].pk)
        return compute(self, *args, **kwargs)

    monkeypatch.setattr(BaseInterfaceTableView, "_compute_interface_rows", counted)
    return calls


def _refreshed(device):
    """Store the same source facts again under a new snapshot id, as a refresh does."""
    snapshot = source_cache.read(device, Resource.INTERFACES, SERVER_KEY)
    assert source_cache.store(device, Resource.INTERFACES, replace(snapshot, snapshot_id=uuid4().hex))
    return device


@pytest.fixture
def tab(client, settings):
    """Return the device and a function that renders its tab for a query."""
    client = _superuser_client(client, settings, "rows-cache")
    device = _mixed_device("rows-cache")
    return device, lambda **params: _rows(_tab(client, device, **{"interfaces_show_ignored": "1", **params}))


def test_a_filter_change_reuses_the_computed_rows(tab, computations):
    device, rows = tab

    assert set(rows(interfaces_q="eth")) == {1001, 1002, 1003, 1006, 1007}
    assert set(rows(interfaces_q="eth1")) == {1002}
    assert set(rows(interfaces_sync_state="mismatched")) == {1002}

    assert computations == [device.pk]


def test_a_netbox_interface_change_computes_the_rows_again(tab, computations):
    device, rows = tab
    assert set(rows(interfaces_sync_state="mismatched")) == {1002}

    interface = Interface.objects.get(device=device, name="eth1")
    interface.mtu = 1500
    interface.save()

    assert set(rows(interfaces_sync_state="mismatched")) == set()
    assert len(computations) == 2


def test_a_deleted_netbox_only_interface_computes_the_rows_again(tab, computations, client):
    device, rows = tab
    rows()

    Interface.objects.get(device=device, name="orphan0").delete()
    rows()

    assert len(computations) == 2


def test_a_mac_address_change_computes_the_rows_again(tab, computations):
    device, rows = tab
    rows()

    MACAddress.objects.create(mac_address="aa:bb:cc:00:00:01", assigned_object=Interface.objects.get(name="eth0"))
    rows()

    assert len(computations) == 2


def test_a_vlan_change_computes_the_rows_again(tab, computations):
    _, rows = tab
    rows()

    VLAN.objects.create(vid=100, name="vlan-100")
    rows()

    assert len(computations) == 2


def test_a_tagged_vlan_change_computes_the_rows_again(tab, computations):
    device, rows = tab
    vlan, other = (VLAN.objects.create(vid=vid, name=f"vlan-{vid}") for vid in (200, 300))
    interface = Interface.objects.get(device=device, name="eth0")
    interface.mode = "tagged"
    interface.save()
    rows()

    # The VLAN sync sets the tagged VLANs without a save of the interface, so its last change stays.
    interface.tagged_vlans.add(vlan)
    rows()
    interface.tagged_vlans.remove(vlan)
    interface.tagged_vlans.add(other)
    rows()

    assert len(computations) == 3


def test_a_revoked_interface_grant_computes_the_rows_again(client, settings, computations):
    configure_default_librenms_server(settings)
    device = _refreshed(_mixed_device("rows-cache-revoke"))
    user = make_user_with_perms("rows-cache-revoke", [("view", Device)])
    user = grant(user, "view", Interface, name="rows-cache-revoke-interfaces")
    client.force_login(user)
    granted = _rows(_tab(client, device))[1001]

    ObjectPermission.objects.get(name="rows-cache-revoke-interfaces").delete()
    revoked = _rows(_tab(client, device))[1001]

    # Rows computed under the old grant show the NetBox interface that the viewer can no longer see.
    assert len(computations) == 2
    assert revoked != granted


def test_a_change_that_a_grant_constraint_reads_computes_the_rows_again(client, settings, computations):
    configure_default_librenms_server(settings)
    device = _refreshed(_mixed_device("rows-cache-constraint"))
    site = device.site
    user = make_user_with_perms("rows-cache-constraint", [("view", Device)])
    client.force_login(grant(user, "view", Interface, constraints={"device__site__slug": site.slug}))
    granted = _rows(_tab(client, device))[1001]

    # The grant text stays the same, but it no longer matches the interfaces once the site has another slug.
    site.slug = f"{site.slug}-moved"
    site.save()
    revoked = _rows(_tab(client, device))[1001]

    assert len(computations) == 2
    assert revoked != granted


def test_a_new_rule_computes_the_rows_again(tab, computations):
    _, rows = tab
    assert 1001 in rows(interfaces_show_ignored="0")

    InterfaceTypeMapping.objects.create(
        action=InterfaceTypeMapping.ACTION_IGNORE, name_pattern="^eth0$", librenms_type=""
    )

    shown = rows(interfaces_show_ignored="0")
    assert 1001 not in shown and 1002 in shown
    assert len(computations) == 2


def test_a_name_rule_edit_computes_the_rows_again(tab, computations):
    """The relationships come from the stored name rules, so a rule edit is an input of the rows."""
    _, rows = tab
    rows()

    PortStackLagPattern.objects.create(librenms_os="rows-cache-os", lag_name_pattern=r"^po\d+$")
    rows()

    assert len(computations) == 2


def test_a_refresh_computes_the_rows_again(tab, computations):
    device, rows = tab
    rows()

    _refreshed(device)
    rows()

    assert len(computations) == 2


def test_another_netbox_release_requires_a_new_source_before_rendering_rows(tab, computations, settings, client):
    device, rows = tab
    original_rows = rows()
    snapshot = source_cache.read(device, Resource.INTERFACES, SERVER_KEY)

    settings.RELEASE = replace(settings.RELEASE, version="99.0.0")

    assert _fragment(client, device).status_code == 404
    assert len(computations) == 1
    seed_interfaces_snapshot(
        device,
        snapshot.value(Resource.INTERFACES, "ports"),
        snapshot.value(Resource.INTERFACES, "port_stack"),
        device=snapshot.value(Resource.INTERFACES, "device"),
        server_key=SERVER_KEY,
    )
    assert set(rows()) == set(original_rows)
    assert len(computations) == 2


def test_another_viewer_does_not_reuse_the_rows(tab, computations, client):
    _, rows = tab
    rows()

    # make_superuser returns the first superuser, so the second viewer is created here.
    client.force_login(get_user_model().objects.create(username="rows-cache-second", is_superuser=True))
    rows()

    assert len(computations) == 2


def test_each_chassis_member_page_computes_its_own_rows(client, settings, computations):
    client = _superuser_client(client, settings, "rows-cache-vc")
    first, second = _chassis("rows-cache-vc")
    host_ports = source_cache.read(first, Resource.INTERFACES, SERVER_KEY).value(Resource.INTERFACES, "ports")
    seed_mapping(first, SERVER_KEY, oob=2900)
    seed_interfaces_snapshot(first, host_ports, oob_ports=[_port(2009, "iDRAC-NIC")], server_key=SERVER_KEY)

    first_rows = _rows(_tab(client, first))
    second_rows = _rows(_tab(client, second))

    # An OOB row belongs to the member whose page shows it.
    assert f'<option value="{first.pk}" selected>' in first_rows[2009]
    assert f'<option value="{second.pk}" selected>' in second_rows[2009]
    assert computations == [first.pk, second.pk]


def _netbox_only(client, device):
    return client.get(dialog_url(device, "netbox_only_interfaces"))


def test_the_tab_leaves_the_netbox_only_rows_to_the_dialog(client, settings):
    client = _superuser_client(client, settings, "netbox-only")
    device = _mixed_device("netbox-only")

    html = _tab(client, device)
    response = _netbox_only(client, device)

    # The tab names the count; the rows come from the request of the dialog.
    assert "netbox-interface-checkbox" not in html
    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    names = re.findall(r'aria-label="Select interface ([^"]+)"', response.content.decode())
    assert "orphan0" in names
    assert f"{len(names)} NetBox only interfaces" in " ".join(html.split())


def test_the_netbox_only_rows_need_a_view_of_the_device(client, settings):
    _superuser_client(client, settings, "netbox-only-denied")
    device = _mixed_device("netbox-only-denied")
    # The plugin grants pass the plugin gate, so only the device check can refuse the rows.
    client.force_login(make_user_with_perms("netbox-only-no-grant", []))

    response = _netbox_only(client, device)

    assert response.status_code in (403, 404)
    assert "orphan0" not in response.content.decode()


@pytest.mark.parametrize("dialog", ["netbox_only_interfaces", "interface_relationships"])
def test_the_snapshot_of_a_hidden_chassis_master_gives_no_dialog(client, settings, dialog):
    admin = _superuser_client(client, settings, f"dialog-master-{dialog}")
    _first, second = _chassis(f"dialog-master-{dialog}")
    assert admin.get(dialog_url(second, dialog)).status_code == 200

    client.force_login(make_user_with_perms(f"{dialog}-member", [("view", Device)], constraints={"pk": second.pk}))

    assert client.get(dialog_url(second, dialog)).status_code == 404


def test_another_netbox_release_does_not_read_the_rows(tab, computations, settings):
    device, rows = tab
    original = rows()
    snapshot = source_cache.read(device, Resource.INTERFACES, SERVER_KEY)
    assert computations == [device.pk]
    settings.RELEASE = replace(settings.RELEASE, version="0.0.0-other")
    assert source_cache.store(device, Resource.INTERFACES, snapshot)

    assert [without_evidence(html) for html in rows().values()] == [
        without_evidence(html) for html in original.values()
    ]
    assert computations == [device.pk, device.pk]
    assert source_cache.read(device, Resource.INTERFACES, SERVER_KEY).snapshot_id == snapshot.snapshot_id
