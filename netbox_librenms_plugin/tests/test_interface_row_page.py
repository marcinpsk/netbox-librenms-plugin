"""The Interfaces tab shows what a sync of the row writes: each test reads the tab, posts the form and compares the two."""

import re
from html import unescape

import pytest
from dcim.models import Device, Interface
from django.contrib.auth import get_user_model
from ipam.models import VLAN

from netbox_librenms_plugin.models import InterfaceTypeMapping
from netbox_librenms_plugin.tests.conftest import (
    configure_default_librenms_server,
    make_device,
    make_interface,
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
    synced_interface,
    written_port_ids,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.source_snapshot_helpers import port_pair, port_vlans
from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms, messages_on
from netbox_librenms_plugin.utils import INTERFACE_SYNC_OPTIONS_PREFERENCE

pytestmark = pytest.mark.django_db
LAG_TYPE = "ieee8023adLag"


@pytest.fixture(autouse=True)
def user(settings, client):
    configure_default_librenms_server(settings)
    user = make_superuser("row-page-user")
    client.force_login(user)
    return user


def _device(name, **mapping):
    return seed_mapping(make_device(name), SERVER_KEY, own=501, **mapping)


def _exclude(user, *columns):
    """Store the columns that the sync form of *user* excludes."""
    options = {"auto_select_lag_members": False, "exclude_columns": list(columns)}
    # A new user object shares the default preferences of NetBox, so change those of a loaded one.
    get_user_model().objects.get(pk=user.pk).config.set(INTERFACE_SYNC_OPTIONS_PREFERENCE, options, commit=True)


def _row(client, owner, port_id):
    """Return the text of the markup of one row of the interfaces tab."""
    page = client.get(f"{sync_page(owner)}&server_key={SERVER_KEY}&interface_name_field=ifName").content.decode()
    [row] = re.findall(rf'<tr[^>]*data-port-id="{port_id}"[^>]*>.*?</tr>', page, re.DOTALL)
    return unescape(row)


def _offers_sync(row):
    return 'name="sync_one"' in row


def _warnings(response):
    return [text for level, text in messages_on(response.wsgi_request) if level == "warning"]


def _limited_user(name, *, view, change):
    """Return a user who may view and change only the interfaces of the two constraints."""
    user = make_user_with_perms(name, [("view", Device), ("add", Interface)])
    return grant(grant(user, "view", Interface, constraints=view), "change", Interface, constraints=change)


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


def test_an_interface_that_the_user_may_not_change_says_so_on_the_page_and_in_the_sync(client):
    device = _device("page-view-only")
    bound_interface(device, "eth1", 1)
    synced_interface(device, "eth2", 2)
    seed_ports(device, [sync_port(1, "eth1", alias="uplink"), sync_port(2, "eth2")])
    client.force_login(_limited_user("page-view-only-user", view={"device": device.pk}, change={"name": "other"}))

    differs, in_sync = _row(client, device, 1), _row(client, device, 2)
    response = post_interface_sync(client, device, [1], htmx=False)

    reason = "you have no permission to change its NetBox interface"
    assert "Cannot sync" in differs and reason in differs
    assert not _offers_sync(differs) and not _offers_sync(in_sync)
    assert "Cannot sync" not in in_sync
    assert _warnings(response) == [f"1 interface(s) skipped: eth1 ({reason})."]


@pytest.mark.parametrize("second_row", ["oob", "host"])
def test_a_port_id_that_two_rows_share_has_no_control_that_writes(client, second_row):
    """Either row could be the port, so the checkbox, the member select and the VLAN edit act on none."""
    _chassis, (page, _member) = make_virtual_chassis_members("page-shared-id")
    controller = {"oob": 502, "oob_type": "idrac"} if second_row == "oob" else {}
    seed_mapping(page, SERVER_KEY, own=501, **controller)
    VLAN.objects.create(vid=10, name="page-shared-id")
    host, other = (sync_port(1, name, **port_vlans("access", 10)) for name in ("Ethernet1/1", "mgmt0"))
    if second_row == "oob":
        seed_ports(page, [host], oob_ports=[other])
    else:
        seed_ports(page, [host, other])

    content = client.get(f"{sync_page(page)}&server_key={SERVER_KEY}&interface_name_field=ifName").content.decode()

    rows = re.findall(r'<tr[^>]*data-port-id="1"[^>]*>.*?</tr>', content, re.DOTALL)
    assert len(rows) == 2
    for row in rows:
        [checkbox] = re.findall(r'<input[^>]*name="select"[^>]*>', row)
        [member] = re.findall(r'<select[^>]*name="device_selection_1"[^>]*>', row)
        assert "disabled" in checkbox and "disabled" in member
        assert "10(U)" in row and "vlan-edit-btn" not in row and "vlan-group-hidden" not in row
        assert not _offers_sync(row)


def test_a_name_that_netbox_cannot_store_blocks_the_row_only_while_the_name_is_written(client, user):
    device = _device("page-long-name")
    interface = bound_interface(device, "eth1", 1)
    seed_ports(device, [sync_port(1, "e" * 100, alias="uplink")])

    refused = _row(client, device, 1)
    post_interface_sync(client, device, [1], htmx=False, exclude_columns=("vlans",))
    interface.refresh_from_db()
    assert "Cannot sync" in refused and not _offers_sync(refused)
    assert interface.description == ""

    _exclude(user, "name")
    offered = _row(client, device, 1)
    post_interface_sync(client, device, [1], htmx=False, exclude_columns=("vlans", "name"))
    interface.refresh_from_db()
    assert "Cannot sync" not in offered and _offers_sync(offered)
    assert (interface.name, interface.description) == ("eth1", "uplink")


@pytest.mark.parametrize("bound_name_holder", [False, True])
def test_a_row_that_keeps_its_name_says_so_unless_the_name_is_excluded(client, user, bound_name_holder):
    device = _device("page-kept-name")
    interface = bound_interface(device, "eth-a", 1)
    if bound_name_holder:
        bound_interface(device, "eth-b", 2)
    else:
        make_interface(device, "eth-b")
    seed_ports(device, [sync_port(1, "eth-b", alias="uplink"), sync_port(2, "eth-c")])

    row = _row(client, device, 1)
    post_interface_sync(client, device, [1], htmx=False)
    interface.refresh_from_db()

    assert "Keeps name eth-a" in row and _offers_sync(row)
    assert "not synced" not in row
    assert (interface.name, interface.description) == ("eth-a", "uplink")
    Interface.objects.filter(pk=interface.pk).update(description="")
    _exclude(user, "name")
    assert "Keeps name" not in _row(client, device, 1)


def test_the_note_of_a_kept_name_does_not_tell_that_a_hidden_interface_has_the_name(client):
    device = _device("page-kept-hidden")
    bound_interface(device, "eth-a", 1)
    make_interface(device, "eth-b")
    seed_ports(device, [sync_port(1, "eth-b", alias="uplink")])
    scope = {"name": "eth-a"}
    client.force_login(_limited_user("page-kept-hidden-user", view=scope, change=scope))

    assert "Keeps name" not in _row(client, device, 1)


@pytest.mark.parametrize("holders", ["twins", "elsewhere"])
@pytest.mark.parametrize("hidden", [False, True], ids=["viewable", "one hidden"])
def test_a_port_that_other_interfaces_hold_is_refused_and_hidden_only_with_a_hidden_holder(client, holders, hidden):
    """The page says why, unless the reason is an interface that the user may not view."""
    device, other = _device("page-holders"), make_device("page-holders-other")
    bound_interface(device if holders == "twins" else other, "held-a", 1)
    if holders == "twins":
        bound_interface(device, "held-b", 1)
    seed_ports(device, [sync_port(1, "eth1")])
    if hidden:
        name = "held-a" if holders == "twins" else "none"
        client.force_login(_limited_user("page-holders-user", view={"name": name}, change={"name": name}))

    row = _row(client, device, 1)
    response = post_interface_sync(client, device, [1], htmx=False)

    assert written_port_ids(response) == set()
    assert len(_warnings(response)) == 1
    assert ("Cannot sync" in row, _offers_sync(row)) == ((False, True) if hidden else (True, False))


@pytest.mark.parametrize("hidden", [False, True], ids=["viewable", "hidden"])
def test_two_rows_with_the_name_of_one_unbound_interface_name_the_duplicate(client, hidden):
    """A name does not say which port the interface is, and an interface that the user may not view is not told."""
    device = _device("page-twin-names")
    make_interface(device, "eth1")
    seed_ports(device, [sync_port(1, "eth1"), sync_port(2, "eth1")])
    if hidden:
        scope = {"name": "other"}
        client.force_login(_limited_user("page-twin-names-user", view=scope, change=scope))

    row = _row(client, device, 1)
    [skipped] = _warnings(post_interface_sync(client, device, [1], htmx=False))

    reason = "LibreNMS reports the name of an unbound NetBox interface for more than one port"
    assert (reason in row, reason in skipped) == (not hidden, not hidden)
    assert _offers_sync(row) is hidden


def test_a_row_of_a_chassis_member_that_the_user_may_not_view_offers_no_control(client):
    """The row selects no member, names none and has no VLAN edit."""
    _chassis, (page, member) = make_virtual_chassis_members("page-withheld")
    seed_mapping(page, SERVER_KEY, own=501)
    seed_ports(page, [sync_port(1, "Ethernet2/1", **port_vlans("access", 10))])
    user = make_user_with_perms("page-withheld-user", [("view", Interface), ("change", Interface)])
    client.force_login(grant(user, "view", Device, constraints={"pk": page.pk}))

    row = _row(client, page, 1)

    [member_select] = re.findall(r'<select[^>]*name="device_selection_1".*?</select>', row, re.DOTALL)
    assert re.findall(r'<option value="([^"]*)" selected>', member_select) == [""]
    assert member.name not in row
    assert "vlan-edit-btn" not in row and "vlan-group-hidden" not in row
    assert not _offers_sync(row)


# ---------------------------------------------------------------------------
# Names of controller rows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["eth0", "<img src=x>"])
@pytest.mark.parametrize("contested", [False, True], ids=["free", "contested"])
def test_a_controller_row_with_a_host_name_shows_the_name_that_its_sync_creates(client, name, contested):
    """A derived name that a host row reports too is refused, on the page and in the sync."""
    device = _device("page-derived", oob=502, oob_type="idrac")
    hosts = [sync_port(1, name)] + ([sync_port(2, f"{name}-oob")] if contested else [])
    seed_ports(device, hosts, oob_ports=[sync_port(9, name)])

    raw = client.get(f"{sync_page(device)}&server_key={SERVER_KEY}&interface_name_field=ifName").content.decode()
    row = _row(client, device, 9)
    response = post_interface_sync(client, device, [9], htmx=False)

    assert "<img src=x>" not in raw
    assert (f"Will sync as {name}-oob" in row, "Name conflict" in row, _offers_sync(row)) == (
        (False, True, False) if contested else (True, False, True)
    )
    created = set(Interface.objects.filter(device=device).values_list("name", flat=True))
    assert created == (set() if contested else {f"{name}-oob"})
    assert written_port_ids(response) == (set() if contested else {9})


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------


def test_a_link_that_only_a_sync_of_the_aggregate_refuses_says_so(client):
    """The stored LAG gets the member, and a sync that also gives the aggregate the type of its rule refuses the link."""
    device = _device("page-lag-rule")
    InterfaceTypeMapping.objects.create(name_pattern="^Po1$", netbox_type="1000base-t")
    member = bound_interface(device, "eth1", 1)
    aggregate = bound_interface(device, "Po1", 100, iface_type="lag")
    seed_ports(device, [sync_port(1, "eth1"), sync_port(100, "Po1", if_type=LAG_TYPE)], [port_pair(1, 100)])

    row = _row(client, device, 1)
    post_interface_sync(client, device, [1], htmx=False)
    member.refresh_from_db()

    assert "A sync that also writes Po1 does not set this link" in row and "sets type 1000base-t" in row
    assert "not synced" not in row
    assert member.lag_id == aggregate.pk
