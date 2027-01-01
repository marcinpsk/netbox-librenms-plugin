"""The Interfaces tab shows what a sync of the row writes: each test reads the tab, posts the form and compares the two."""

import re
from html import unescape

import pytest
from dcim.models import Device, Interface, Site
from django.contrib.auth import get_user_model
from django.urls import reverse
from ipam.models import VLAN, VLANGroup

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


@pytest.mark.parametrize("case", ["view only", "view only and hidden holder", "name excluded"])
def test_a_bound_row_tells_about_the_holder_of_its_reported_name_only_when_that_counts(client, user, case):
    """The held name never refuses a bound row, so the row shows its own refusal, or no note when the name is excluded."""
    device = _device("page-bound-held-name")
    bound_interface(device, "eth-a", 1)
    bound_interface(device, "eth-b", 2)
    seed_ports(device, [sync_port(1, "eth-b", alias="uplink"), sync_port(2, "eth-c")])
    if case == "name excluded":
        _exclude(user, "name")
    else:
        view = {"name": "eth-a"} if "hidden" in case else {"device": device.pk}
        client.force_login(_limited_user("page-bound-held-name-user", view=view, change={"name": "none"}))

    row = _row(client, device, 1)

    assert "Name held by" not in row and "Name conflict" not in row and "Keeps name" not in row
    assert ("Cannot sync" in row, _offers_sync(row)) == ((False, True) if case == "name excluded" else (True, False))


def test_a_port_with_two_holders_does_not_tell_that_a_hidden_interface_has_its_name(client):
    """The two holders refuse the row, not the interface that has the reported name."""
    device = _device("page-twins-held-name")
    for name in ("held-a", "held-b"):
        bound_interface(device, name, 1)
    bound_interface(device, "eth1", 99)
    seed_ports(device, [sync_port(1, "eth1")])
    client.force_login(
        _limited_user("page-twins-user", view={"name__startswith": "held"}, change={"device": device.pk})
    )
    refused = _row(client, device, 1)
    client.force_login(_limited_user("page-twins-hidden", view={"name__startswith": "held"}, change={"name": "none"}))
    hidden = _row(client, device, 1)

    for row in (refused, hidden):
        assert "Cannot sync" in row and "Name conflict" not in row and "rebind_one" not in row
        assert "belongs to a different LibreNMS port" not in row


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


def test_a_refusal_goes_away_when_the_holder_of_the_port_leaves_the_view_of_the_user(client):
    """The holder is on another device, so nothing on the page object changes when the constraint stops matching it."""
    device, other = _device("page-holder-scope"), make_device("page-holder-scope-other")
    other.site = Site.objects.create(name="page-holder-scope", slug="page-holder-scope")
    other.save()
    bound_interface(other, "held", 1)
    seed_ports(device, [sync_port(1, "eth1")])
    scope = {"device__site__slug__in": [device.site.slug, other.site.slug]}
    client.force_login(_limited_user("page-holder-scope-user", view=scope, change=scope))
    refused = _row(client, device, 1)

    other.site.slug = "page-holder-scope-moved"
    other.site.save()
    offered = _row(client, device, 1)

    assert ("Cannot sync" in refused, _offers_sync(refused)) == (True, False)
    assert ("Cannot sync" in offered, _offers_sync(offered)) == (False, True)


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


def _verified_row(client, page, member, port_id):
    """Return the cells of a row, as text, after the user chooses *member* on the page of *page*."""
    response = client.post(
        reverse("plugins:netbox_librenms_plugin:verify_interface"),
        {"device_id": member.pk, "origin_device_id": page.pk, "port_id": port_id, "server_key": SERVER_KEY},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    return unescape(" ".join(str(cell) for cell in response.json()["formatted_row"].values()))


@pytest.mark.parametrize("owner", ["chosen", "inferred"])
def test_a_row_without_a_member_does_not_block_the_row_of_a_known_member_with_its_name(client, owner):
    """Port 11 can belong to any member, so it does not claim the interface of port 10 on the page device."""
    _chassis, (page, _member) = make_virtual_chassis_members("page-ownerless-twin")
    seed_mapping(page, SERVER_KEY, own=501)
    interface = make_interface(page, "Ethernet1/1")
    # Only an Ethernet port gets its member from its name.
    if_type = "softwareLoopback" if owner == "chosen" else "ethernetCsmacd"
    seed_ports(
        page,
        [
            sync_port(10, "Ethernet1/1", alias="uplink", if_type=if_type),
            sync_port(11, "Ethernet1/1", if_type="softwareLoopback"),
        ],
    )

    shown = _verified_row(client, page, page, 10) if owner == "chosen" else _row(client, page, 10)
    extra = {"device_selection_10": str(page.pk)} if owner == "chosen" else None
    response = post_interface_sync(client, page, [10], htmx=False, extra=extra)

    interface.refresh_from_db()
    assert _offers_sync(shown) and "Cannot sync" not in shown
    assert _warnings(response) == []
    assert (read_mapping(interface).own_id(SERVER_KEY), interface.description) == (10, "uplink")


def test_two_rows_with_the_same_chosen_member_and_name_are_both_refused(client):
    _chassis, (page, member) = make_virtual_chassis_members("page-owned-twins")
    seed_mapping(page, SERVER_KEY, own=501)
    interface = make_interface(member, "Loopback0")
    seed_ports(page, [sync_port(port, "Loopback0", alias="uplink", if_type="softwareLoopback") for port in (10, 11)])

    extra = {f"device_selection_{port}": str(member.pk) for port in (10, 11)}
    response = post_interface_sync(client, page, [10, 11], htmx=False, extra=extra)

    interface.refresh_from_db()
    assert written_port_ids(response) == set() and interface.description == ""
    [skipped] = _warnings(response)
    assert skipped.count("for more than one port") == 2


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


@pytest.mark.parametrize("port_id", [None, "", "0", "abc", True, [1]])
def test_a_verify_without_a_usable_port_id_is_refused(client, port_id):
    """A name does not say which row is meant, so the verify does not look for the row by its name."""
    device = _device("page-verify-port-id")
    seed_ports(device, [sync_port(1, "eth1")])

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:verify_interface"),
        {"device_id": device.pk, "interface_name": "eth1", "port_id": port_id, "server_key": SERVER_KEY},
        content_type="application/json",
    )

    assert response.status_code == 404
    assert "port ID" in response.json()["message"]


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


@pytest.mark.parametrize("bound", [False, True], ids=["new row", "bound row"])
@pytest.mark.parametrize("hidden", [False, True], ids=["viewable", "hidden"])
def test_a_derived_name_that_a_hidden_interface_has_is_no_name_conflict(client, bound, hidden):
    """The row reads as if the hidden interface was not there, and the sync refuses it without the reason."""
    device = _device("page-derived-hidden", oob=502, oob_type="idrac")
    holder = bound_interface(device, "eth0-oob", 77)
    if bound:
        bound_interface(device, "bmc-old", 9)
    seed_ports(device, [sync_port(1, "eth0")], oob_ports=[sync_port(9, "eth0", alias="management")])
    if hidden:
        scope = {"name": "bmc-old"}
        client.force_login(_limited_user("page-derived-hidden-user", view=scope, change=scope))

    row = _row(client, device, 9)
    response = post_interface_sync(client, device, [9], htmx=False)

    holder.refresh_from_db()
    reason = "derived interface name is already used"
    [skipped] = _warnings(response)
    assert ("Name conflict" in row, reason in row, reason in skipped) == (not hidden,) * 3
    assert _offers_sync(row) is hidden
    assert written_port_ids(response) == set() and holder.description == ""


def test_a_bound_controller_row_shows_the_new_name_only_while_its_sync_writes_it(client, user):
    device = _device("page-derived-bound", oob=502, oob_type="idrac")
    interface = bound_interface(device, "bmc-old", 9)
    seed_ports(device, [sync_port(1, "eth0")], oob_ports=[sync_port(9, "eth0", alias="management")])

    renames = _row(client, device, 9)
    _exclude(user, "name")
    keeps = _row(client, device, 9)
    post_interface_sync(client, device, [9], htmx=False, exclude_columns=("vlans", "name"))
    interface.refresh_from_db()

    assert "Will sync as eth0-oob" in renames and _offers_sync(renames)
    assert "Will sync as" not in keeps and _offers_sync(keeps)
    assert (interface.name, interface.description) == ("bmc-old", "management")

    post_interface_sync(client, device, [9], htmx=False)
    interface.refresh_from_db()
    assert interface.name == "eth0-oob"


def _shows_port_9(client, owner, **filters):
    """Return whether the interfaces tab of *owner* shows port 9 with *filters*."""
    query = {"server_key": SERVER_KEY, "interface_name_field": "ifName"}
    query |= {f"interfaces_{name}": text for name, text in filters.items()}
    response = client.get(sync_page(owner), query)
    assert response.status_code == 200
    return 'data-port-id="9"' in response.content.decode()


@pytest.mark.parametrize("noted", [True, False], ids=["name written", "name excluded"])
@pytest.mark.parametrize("case", ["derived name", "refused name"])
def test_a_filter_reads_the_note_that_the_row_shows(client, user, case, noted):
    """The note depends on the excluded columns, so the filter must read the same ones."""
    device = _device("page-filter-excluded", oob=502, oob_type="idrac")
    bound_interface(device, "old", 9)
    if case == "derived name":
        seed_ports(device, [sync_port(1, "eth0")], oob_ports=[sync_port(9, "eth0", alias="management")])
    else:
        seed_ports(device, [sync_port(9, "e" * 100, alias="uplink")], oob_ports=[])
    note = "Will sync as" if case == "derived name" else "Cannot sync"
    if not noted:
        _exclude(user, "name")

    assert (note in _row(client, device, 9)) is noted
    assert _shows_port_9(client, device, filter_parent=note) is noted
    assert _shows_port_9(client, device, q=note) is noted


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


def _lag_pill(row):
    """Return the title and the label of the LAG pill of a row."""
    [(title, label)] = re.findall(r'<span class="badge[^>]*title="(LAG:[^"]*)"[^>]*>.*?</i>([^<]*)', row)
    return title, label


def test_a_link_to_a_port_without_an_interface_names_the_row_that_must_be_synced_too(client):
    device = _device("page-lag-absent")
    member = bound_interface(device, "eth1", 1)
    seed_ports(device, [sync_port(1, "eth1"), sync_port(100, "Po1", if_type=LAG_TYPE)], [port_pair(1, 100)])

    absent_title, label = _lag_pill(_row(client, device, 1))
    post_interface_sync(client, device, [1], htmx=False)
    member.refresh_from_db()
    alone = member.lag_id
    post_interface_sync(client, device, [100], htmx=False)
    present_title, _label = _lag_pill(_row(client, device, 1))
    post_interface_sync(client, device, [1], htmx=False)
    member.refresh_from_db()

    assert "Po1" in label
    # The status text does not name the aggregate, so only the note does.
    assert "Po1" in absent_title and "Po1" not in present_title
    assert (alone, member.lag) == (None, device.interfaces.get(name="Po1"))


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("no member", "select the Virtual Chassis member that owns it"),
        ("ignored", "ignored by interface"),
        ("held elsewhere", "LibreNMS port ID is already assigned to another NetBox interface"),
    ],
)
@pytest.mark.parametrize("hidden_namesake", [False, True])
def test_a_link_to_a_port_that_no_sync_can_write_gives_the_reason_on_the_page_and_in_the_sync(
    client, case, reason, hidden_namesake
):
    """The related row is refused and has no interface that the user may view, so the link waits for nothing."""
    _chassis, (page, member) = make_virtual_chassis_members("page-link-refused")
    seed_mapping(page, SERVER_KEY, own=501)
    child = bound_interface(member, "Ethernet2/1.10", 3, iface_type="virtual")
    if case == "ignored":
        InterfaceTypeMapping.objects.create(name_pattern="^Ethernet2/1$", action="ignore")
    elif case == "held elsewhere":
        bound_interface(make_device("page-link-refused-other"), "elsewhere", 2)
    if hidden_namesake:
        make_interface(member, "Ethernet2/1")
    # Only an Ethernet port gets its member from its name.
    if_type = "other" if case == "no member" else "ethernetCsmacd"
    ports = [
        sync_port(2, "Ethernet2/1", if_type=if_type),
        sync_port(3, "Ethernet2/1.10", if_type="l2vlan", alias="uplink"),
    ]
    seed_ports(page, ports)
    user = make_user_with_perms("page-link-refused-user", [("view", Device), ("add", Interface)])
    user = grant(user, "view", Interface, constraints=[{"name": "Ethernet2/1.10"}, {"name": "elsewhere"}])
    client.force_login(grant(user, "change", Interface, constraints={"name": "Ethernet2/1.10"}))

    row = _row(client, page, 3)
    response = post_interface_sync(client, page, [3], htmx=False)

    child.refresh_from_db()
    assert (child.description, child.parent_id) == ("uplink", None)
    [skipped] = _warnings(response)
    [note] = re.findall(r"parent link to Ethernet2/1 not synced; Ethernet2/1: [^\"]*", row)
    assert reason in note and note in skipped


def _member_of_an_unproven_lag(case):
    """
    Return the page device, a bound member interface and an unbound LAG with the name that LibreNMS reports for port 100.

    Nothing proves that the LAG is port 100: the chassis has it twice, or a second row reports its name.
    """
    ports = [sync_port(1, "Ethernet1/1", alias="uplink"), sync_port(100, "Port-channel1", if_type=LAG_TYPE)]
    oob_ports = None
    if case == "two members have the name":
        _chassis, (page, other) = make_virtual_chassis_members("page-unproven")
        seed_mapping(page, SERVER_KEY, own=501)
        make_interface(other, "Port-channel1", iface_type="lag")
    elif case == "two host rows have the name":
        page = _device("page-unproven")
        ports.append(sync_port(101, "Port-channel1", if_type=LAG_TYPE))
    else:
        page = _device("page-unproven", oob=502, oob_type="idrac")
        oob_ports = [sync_port(9001, "Port-channel1")]
    member = bound_interface(page, "Ethernet1/1", 1)
    aggregate = make_interface(page, "Port-channel1", iface_type="lag")
    seed_ports(page, ports, [port_pair(1, 100)], oob_ports=oob_ports)
    return page, member, aggregate


UNPROVEN_LAG = pytest.mark.parametrize(
    "case", ["two members have the name", "two host rows have the name", "a controller row has the name"]
)


@UNPROVEN_LAG
@pytest.mark.parametrize("stored", ["match", "another name", "no link"])
def test_a_sync_reports_a_link_to_an_unproven_interface_only_when_the_page_shows_no_match(client, case, stored):
    page, member, aggregate = _member_of_an_unproven_lag(case)
    if stored == "another name":
        aggregate = make_interface(page, "Port-channel2", iface_type="lag")
    Interface.objects.filter(pk=member.pk).update(lag=None if stored == "no link" else aggregate)

    title, _label = _lag_pill(_row(client, page, 1))
    response = post_interface_sync(client, page, [1], htmx=False)

    member.refresh_from_db()
    assert (member.description, member.lag_id) == ("uplink", None if stored == "no link" else aggregate.pk)
    if stored == "match":
        assert (title, _warnings(response)) == ("LAG: Match", [])
    else:
        assert title.startswith("LAG: Not in NetBox. " if stored == "no link" else "LAG: Mismatch. ")
        [skipped] = _warnings(response)
        assert "LAG link to Port-channel1 not synced" in skipped


@UNPROVEN_LAG
def test_a_present_link_to_a_hidden_interface_reads_as_no_link(client, case):
    page, member, aggregate = _member_of_an_unproven_lag(case)
    user = make_user_with_perms("page-unproven-user", [("view", Device), ("add", Interface)])
    for action in ("view", "change"):
        user = grant(user, action, Interface, constraints={"pk": member.pk})
    client.force_login(user)

    def shown(lag):
        Interface.objects.filter(pk=member.pk).update(lag=lag, description="")
        title = _lag_pill(_row(client, page, 1))
        return title, _warnings(post_interface_sync(client, page, [1], htmx=False))

    linked = shown(aggregate)
    assert linked == shown(None)
    assert len(linked[1]) == 1


def test_a_controller_row_with_the_name_of_an_unbound_host_interface_is_refused(client):
    device = _device("page-oob-host-name", oob=502, oob_type="idrac")
    interface = make_interface(device, "bmc0")
    seed_ports(device, [], oob_ports=[sync_port(9, "bmc0", alias="management")])

    row = _row(client, device, 9)
    response = post_interface_sync(client, device, [9], htmx=False)

    interface.refresh_from_db()
    reason = "host interface already uses this name"
    assert "Cannot sync" in row and reason in row and not _offers_sync(row)
    assert _warnings(response) == [f"1 interface(s) skipped: bmc0 ({reason})."]
    assert interface.description == ""


@pytest.mark.parametrize("name", ["bmc0", "eth0"], ids=["own name", "derived name"])
def test_a_synced_controller_row_shows_as_matched(client, name):
    """The row is matched by its port ID, also with a name that the sync derived."""
    device = _device("page-oob-matched", oob=502, oob_type="idrac")
    seed_ports(device, [sync_port(1, "eth0")], oob_ports=[sync_port(9, name)])

    post_interface_sync(client, device, [1, 9], htmx=False, exclude_columns=())
    row = _row(client, device, 9)

    created = Interface.objects.get(device=device, name="bmc0" if name == "bmc0" else "eth0-oob")
    assert read_mapping(created).own_id(SERVER_KEY) == 9
    assert not _offers_sync(row)
    assert re.search(r'data-col="name"><span class="([^"]*)"', row).group(1) == "text-success"


# ---------------------------------------------------------------------------
# Cells
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "stored", "in_netbox", "css"),
    [
        ("U", "same", "one", "text-success"),
        ("U", "other", "one", "text-warning"),
        ("U", None, "one", "text-danger"),
        ("U", "same", "none", "text-danger"),
        ("U", "same", "two groups", "text-warning"),
        ("T", "same", "one", "text-success"),
        ("T", None, "one", "text-danger"),
        ("T", "same", "two groups", "text-warning"),
    ],
)
def test_the_colour_of_a_vlan_compares_the_vlan_of_the_row_with_the_interface(client, kind, stored, in_netbox, css):
    """Green is the VLAN of the interface, orange another or an ambiguous one, red one that is not there."""
    device = _device("page-vlan-colour")
    interface = bound_interface(device, "eth1", 1)
    groups = [VLANGroup.objects.create(name=f"colour-{n}", slug=f"colour-{n}") for n in (1, 2)]
    count = {"one": 1, "none": 0, "two groups": 2}[in_netbox]
    vlans = [VLAN.objects.create(vid=10, name=f"colour-{group.pk}", group=group) for group in groups[:count]]
    other = VLAN.objects.create(vid=20, name="colour-other")
    if stored is not None:
        vlan = vlans[0] if stored == "same" and vlans else other
        interface.mode, interface.untagged_vlan = ("access", vlan) if kind == "U" else ("tagged", None)
        interface.save()
        if kind == "T":
            interface.tagged_vlans.set([vlan])
    seed_ports(
        device,
        [sync_port(1, "eth1", **(port_vlans("access", 10) if kind == "U" else port_vlans("tagged", None, [10])))],
    )

    assert re.search(rf'<span class="([^"]*)">10\({kind}\)', _row(client, device, 1)).group(1) == css


def test_an_alias_that_repeats_the_name_is_shown_and_written_as_no_description(client):
    device = _device("page-alias-name")
    interface = bound_interface(device, "eth1", 1)
    Interface.objects.filter(pk=interface.pk).update(description="old")
    seed_ports(device, [sync_port(1, "eth1", alias="eth1")])

    [cell] = re.findall(r'<td data-col="description">(.*?)</td>', _row(client, device, 1), re.DOTALL)
    post_interface_sync(client, device, [1], htmx=False)
    interface.refresh_from_db()

    assert "eth1" not in cell
    assert interface.description == ""
