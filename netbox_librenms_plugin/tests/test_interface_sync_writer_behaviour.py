"""What one interface sync writes, refuses and reports: each test posts the form and reads the database and the messages."""

import pytest
from dcim.models import Device, Interface, Platform, Site
from django.db import connection
from django.test.utils import CaptureQueriesContext
from ipam.models import VLAN, VLANGroup

from netbox_librenms_plugin import interface_apply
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
    SYNCED,
    answered,
    bound_interface,
    choose_vlans,
    interface_tab,
    post_interface_sync,
    seed_ports,
    sync_interface_row,
    sync_port,
    written_port_ids,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.source_snapshot_helpers import port_pair, port_vlans
from netbox_librenms_plugin.tests.view_test_helpers import draft_state, grant, make_user_with_perms, messages_on
from netbox_librenms_plugin.views.sync import interfaces as interface_views

pytestmark = pytest.mark.django_db
LAG_TYPE = "ieee8023adLag"


@pytest.fixture(autouse=True)
def _signed_in(settings, client):
    configure_default_librenms_server(settings)
    client.force_login(make_superuser("sync-writer-user"))


def _device(name):
    return seed_mapping(make_device(name), SERVER_KEY, own=501)


def _port_of(interface):
    return read_mapping(interface).own_id(SERVER_KEY)


def _site_group(device, name):
    """Return a VLAN group of the site of *device*."""
    return VLANGroup.objects.create(name=name, slug=name, scope=device.site)


def _warnings(response):
    return [text for level, text in messages_on(response.wsgi_request) if level == "warning"]


def test_a_refused_row_does_not_stop_the_other_rows(client):
    """A binding on another device, an ambiguous binding and a taken name each refuse only their own row."""
    device, other = _device("writer-partial"), make_device("writer-partial-other")
    foreign = bound_interface(other, "eth1", 1)
    twins = [bound_interface(device, name, 2) for name in ("twin-a", "twin-b")]
    holder = bound_interface(device, "eth3", 30)
    seed_ports(device, [sync_port(1, "eth1"), sync_port(2, "eth2"), sync_port(3, "eth3"), sync_port(4, "eth4")])

    response = post_interface_sync(client, device, [1, 2, 3, 4], htmx=False)

    created = Interface.objects.get(device=device, name="eth4")
    assert _port_of(created) == 4
    assert created.mtu == 1500
    for refused in (foreign, *twins, holder):
        before = refused.last_updated
        refused.refresh_from_db()
        assert refused.last_updated == before
    assert set(device.interfaces.values_list("name", flat=True)) == {"twin-a", "twin-b", "eth3", "eth4"}
    assert [text.partition(":")[0] for text in _warnings(response)] == ["eth1", "eth2", "eth3"]
    assert ("success", SYNCED) in messages_on(response.wsgi_request)


def test_each_excluded_column_keeps_only_its_own_value(client):
    """A sync writes every column except the one that the form excludes."""
    InterfaceTypeMapping.objects.create(librenms_type="ethernetCsmacd", netbox_type="10gbase-t")
    mac = "00:11:22:33:44:55"
    written = {
        "name": "eth1",
        "type": "10gbase-t",
        "speed": 1_000_000,
        "description": "uplink",
        "mtu": 1500,
        "enabled": True,
        "mac_address": mac,
    }
    before = {
        "name": "old1",
        "type": "other",
        "speed": None,
        "description": "",
        "mtu": None,
        "enabled": False,
        "mac_address": None,
    }
    device = _device("writer-excluded")
    for excluded in (*written, None):
        Interface.objects.filter(device=device).delete()
        interface = bound_interface(device, "old1", 1)
        Interface.objects.filter(pk=interface.pk).update(enabled=False)
        seed_ports(device, [sync_port(1, "eth1", alias="uplink", mac=mac)])

        post_interface_sync(client, device, [1], htmx=False, exclude_columns=("vlans", excluded or "vlans"))

        interface.refresh_from_db()
        stored = {field: getattr(interface, field) for field in written if field != "mac_address"}
        primary = interface.primary_mac_address
        stored["mac_address"] = str(primary.mac_address).lower() if primary else None
        assert stored == {**written, **({excluded: before[excluded]} if excluded else {})}, excluded


def test_a_created_row_keeps_its_reported_name_when_the_name_is_excluded(client):
    device = _device("writer-create-name-excluded")
    seed_ports(device, [sync_port(1, "eth1")])

    post_interface_sync(client, device, [1], htmx=False, exclude_columns=("vlans", "name"))

    assert _port_of(device.interfaces.get()) == 1
    assert device.interfaces.get().name == "eth1"


def test_a_name_that_a_later_row_frees_is_not_taken_in_the_same_sync(client):
    """Port 1 wants the name that port 2 gives up later in the same submit, so port 1 keeps its name."""
    device = _device("writer-name-freed-later")
    first, second = bound_interface(device, "eth-a", 1), bound_interface(device, "eth-b", 2)
    seed_ports(device, [sync_port(1, "eth-b", alias="one"), sync_port(2, "eth-c", alias="two")])

    response = post_interface_sync(client, device, [1, 2], htmx=False)

    first.refresh_from_db()
    second.refresh_from_db()
    assert (first.name, first.description, second.name, second.description) == ("eth-a", "one", "eth-c", "two")
    [kept] = _warnings(response)
    assert "'eth-a'" in kept and "'eth-b'" in kept


def test_a_member_whose_aggregate_does_not_exist_syncs_without_a_link(client):
    """The aggregate has no interface and is not selected: the member gets its attributes and no LAG."""
    device = _device("writer-no-aggregate")
    member = bound_interface(device, "eth1", 1)
    seed_ports(
        device, [sync_port(1, "eth1", alias="uplink"), sync_port(100, "Po1", if_type=LAG_TYPE)], [port_pair(1, 100)]
    )

    response = post_interface_sync(client, device, [1], htmx=False)

    member.refresh_from_db()
    assert (member.description, member.lag_id) == ("uplink", None)
    assert device.interfaces.count() == 1
    assert ("success", SYNCED) in messages_on(response.wsgi_request)
    [skipped] = _warnings(response)
    assert "eth1" in skipped and "Po1" in skipped


def test_rows_that_one_sync_creates_are_linked_and_typed(client):
    """A selected aggregate, member, parent and child do not exist yet: the sync creates, links and types them."""
    device = _device("writer-create-linked")
    seed_ports(
        device,
        [
            sync_port(1, "eth1"),
            sync_port(100, "Po1", if_type=LAG_TYPE),
            sync_port(2, "eth2"),
            sync_port(3, "eth2.10", if_type="l2vlan"),
        ],
        [port_pair(1, 100)],
    )

    post_interface_sync(client, device, [1, 100, 2, 3], htmx=False)

    rows = {interface.name: interface for interface in device.interfaces.all()}
    assert set(rows) == {"eth1", "Po1", "eth2", "eth2.10"}
    assert rows["eth1"].lag_id == rows["Po1"].pk
    assert rows["Po1"].type == "lag"
    assert rows["eth2.10"].parent_id == rows["eth2"].pk
    assert rows["eth2.10"].type == "virtual"


@pytest.mark.parametrize(("relation", "source_port"), [("lag", 1), ("parent", 3)])
def test_a_link_that_needs_a_type_is_refused_and_reported_when_type_is_excluded(client, relation, source_port):
    """The type column is excluded, so neither the type nor the link that needs it is written."""
    device = _device(f"writer-promotion-{relation}")
    rows = {
        port: bound_interface(device, name, port, iface_type="1000base-t")
        for port, name in ((1, "eth1"), (3, "eth2.10"))
    }
    targets = {1: bound_interface(device, "Po1", 100), 3: bound_interface(device, "eth2", 2)}
    seed_ports(
        device,
        [
            sync_port(1, "eth1", alias="uplink"),
            sync_port(100, "Po1", if_type=LAG_TYPE),
            sync_port(2, "eth2"),
            sync_port(3, "eth2.10", alias="uplink"),
        ],
        [port_pair(1, 100)],
    )

    response = post_interface_sync(client, device, [source_port], htmx=False, exclude_columns=("vlans", "type"))

    source, target = rows[source_port], targets[source_port]
    source.refresh_from_db()
    target.refresh_from_db()
    assert getattr(source, f"{relation}_id") is None
    assert (source.type, target.type, source.description) == ("1000base-t", "other", "uplink")
    [skipped] = _warnings(response)
    assert source.name in skipped and "type is excluded" in skipped


@pytest.mark.parametrize("by", ["submit", "row action"])
def test_a_link_that_netbox_refuses_is_reported_and_keeps_the_other_values(client, by):
    """NetBox accepts no LAG on a virtual interface, and the sync does not write the type."""
    device = _device("writer-link-refused")
    member = bound_interface(device, "eth1", 1, iface_type="virtual")
    bound_interface(device, "Port-channel1", 100, iface_type="lag")
    seed_ports(
        device,
        [sync_port(1, "eth1", alias="uplink"), sync_port(100, "Port-channel1", if_type=LAG_TYPE)],
        [port_pair(1, 100)],
    )

    if by == "submit":
        response = post_interface_sync(client, device, [1], htmx=False, exclude_columns=("type",))
    else:
        response = sync_interface_row(client, device, 1, exclude_columns=("type",))

    member.refresh_from_db()
    assert (member.description, member.lag_id) == ("uplink", None)
    [warning] = _warnings(response)
    assert "eth1" in warning and "Port-channel1" in warning


def test_a_chassis_row_without_a_member_is_refused(client):
    """No binding and no name evidence give the row an owner, so the sync asks for the member and writes nothing."""
    _chassis, (page, _other) = make_virtual_chassis_members("writer-no-member")
    seed_mapping(page, SERVER_KEY, own=501)
    seed_ports(page, [sync_port(1, "mgmt0", if_type="other")])

    response = post_interface_sync(client, page, [1], htmx=False)

    assert not Interface.objects.filter(name="mgmt0").exists()
    assert len(_warnings(response)) == 1


def test_a_sync_claims_its_ports_after_the_owner_locks_and_before_it_writes(client):
    """The owner rows are locked first, then the ports are claimed, and the first interface write follows."""
    device = _device("writer-lock-order")
    make_interface(device, "eth1")
    seed_ports(device, [sync_port(1, "eth1", alias="uplink")])

    with CaptureQueriesContext(connection) as captured:
        post_interface_sync(client, device, [1], htmx=False)

    def first(*marks):
        return next(
            index
            for index, query in enumerate(captured.captured_queries)
            if all(mark in query["sql"] for mark in marks)
        )

    owner_lock = first("dcim_device", "FOR UPDATE")
    claim = first("pg_try_advisory_xact_lock")
    write = first('UPDATE "dcim_interface"')
    assert owner_lock < claim < write


def test_each_state_of_a_vid_is_written_as_the_row_shows_it(client):
    """
    A Global choice, a group choice, an ambiguous, a missing and an unavailable VID each have their own result.

    A tagged VLAN of the interface stays while its VID has no VLAN in the chosen scope, and no other scope is tried.
    """
    device = _device("writer-vlan-states")
    interface = bound_interface(device, "eth1", 1)
    site_a, site_b = (_site_group(device, name) for name in ("states-a", "states-b"))
    elsewhere = _site_group(device, "states-elsewhere")
    in_global = VLAN.objects.create(vid=100, name="states-100")
    in_group = VLAN.objects.create(vid=200, name="states-200", group=site_a)
    VLAN.objects.create(vid=300, name="states-300-a", group=site_a)
    VLAN.objects.create(vid=300, name="states-300-b", group=site_b)
    # VID 400 is only in the group, and its Global choice finds nothing.
    VLAN.objects.create(vid=400, name="states-400", group=site_a)
    VLAN.objects.create(vid=500, name="states-500")
    kept = [VLAN.objects.create(vid=vid, name=f"states-kept-{vid}", group=elsewhere) for vid in (300, 400, 500)]
    dropped = VLAN.objects.create(vid=600, name="states-600")
    Interface.objects.filter(pk=interface.pk).update(mode="tagged", untagged_vlan=dropped)
    interface.tagged_vlans.set([*kept, dropped])
    seed_ports(device, [sync_port(1, "eth1", **port_vlans("tagged", 700, [100, 200, 300, 400, 500]))])
    tab = interface_tab(client, device)
    answered(choose_vlans(client, tab, device, 1, {500: "global"}))
    answered(choose_vlans(client, interface_tab(client, device), device, 1, {500: f"group:{elsewhere.pk}"}))
    # The chosen group of VID 500 leaves the scope of the device after the choice.
    elsewhere.scope = Site.objects.create(name="states-x", slug="states-x")
    elsewhere.save()

    post_interface_sync(
        client,
        device,
        [1],
        htmx=False,
        exclude_columns=("mac_address",),
        vlans={1: {100: "global", 200: f"group:{site_a.pk}", 400: "global", 700: "global"}},
    )

    interface.refresh_from_db()
    assert set(interface.tagged_vlans.all()) == {in_global, in_group, *kept}
    assert interface.untagged_vlan == dropped, "NetBox has no VLAN 700, so the untagged VLAN stays"


def test_a_vlan_of_a_group_that_the_user_may_not_view_is_not_replaced_by_the_global_one(client):
    device = _device("writer-hidden-group")
    interface = bound_interface(device, "eth1", 1)
    hidden = VLAN.objects.create(vid=100, name="hidden-group-vlan", group=_site_group(device, "hidden-group"))
    shown = VLAN.objects.create(vid=100, name="shown-global-vlan")
    Interface.objects.filter(pk=interface.pk).update(mode="access", untagged_vlan=hidden)
    seed_ports(device, [sync_port(1, "eth1", alias="uplink", **port_vlans("access", 100, []))])
    user = make_user_with_perms(
        "writer-hidden-group-user",
        [*((action, Interface) for action in ("view", "add", "change")), ("view", Device), ("view", VLANGroup)],
    )
    client.force_login(grant(user, "view", VLAN, constraints={"pk": shown.pk}))

    response = post_interface_sync(
        client, device, [1], htmx=False, exclude_columns=("mac_address",), vlans={1: {100: "global"}}
    )

    interface.refresh_from_db()
    assert (interface.description, interface.untagged_vlan) == ("uplink", hidden)
    [warning] = _warnings(response)
    assert warning.startswith("VLANs were not synced")


def test_a_trunk_with_every_vid_is_offered_and_written(client):
    device = _device("writer-full-trunk")
    interface = bound_interface(device, "eth1", 1)
    VLAN.objects.bulk_create(VLAN(vid=vid, name=f"full-trunk-{vid}", status="active") for vid in range(1, 4095))
    seed_ports(device, [sync_port(1, "eth1", **port_vlans("tagged", None, range(1, 4095)))])

    post_interface_sync(client, device, [1], htmx=False, exclude_columns=("mac_address",))

    assert set(interface.tagged_vlans.values_list("vid", flat=True)) == set(range(1, 4095))


@pytest.mark.parametrize("value", ["7", "7_0", "group:x", "group:", "group:0", "group:-1", f"group:{10**40}", "None"])
def test_a_posted_value_that_names_no_vlan_scope_is_refused(client, value):
    """The answer is text, which the open dialog shows, and no row gets another choice."""
    device = _device("writer-bad-scope")
    seed_ports(device, [sync_port(1, "eth1", alias="uplink", **port_vlans("access", 100, []))])
    tab = interface_tab(client, device)

    response = choose_vlans(client, tab, device, 1, {100: value})

    assert (response.status_code, response["Content-Type"]) == (400, "text/plain")
    assert "VLAN 100" in response.content.decode()
    assert draft_state(interface_tab(client, device)) == draft_state(tab)


@pytest.mark.parametrize("auto_selected", [False, True], ids=["selected", "taken"])
def test_a_create_does_not_take_a_name_that_another_row_of_the_submit_frees(client, auto_selected):
    """Port 2 renames the interface that has the name of the parent, which has no interface yet."""
    device = _device("writer-create-freed-name")
    child, holder = bound_interface(device, "eth9.10", 1), bound_interface(device, "eth9", 2)
    seed_ports(
        device,
        [
            sync_port(1, "eth9.10", alias="one"),
            sync_port(2, "eth2", alias="two"),
            sync_port(100, "eth9"),
        ],
        [port_pair(1, 100)],
    )

    response = post_interface_sync(
        client,
        device,
        [1, 2] if auto_selected else [1, 2, 100],
        htmx=False,
        auto_select=auto_selected,
    )

    child.refresh_from_db()
    holder.refresh_from_db()
    assert written_port_ids(response) == {1, 2}
    assert (child.description, child.parent_id, holder.name) == ("one", None, "eth2")
    assert not device.interfaces.filter(name="eth9").exists()
    *refused, unset_link = _warnings(response)
    # The row of the parent offers nothing, so only the user's own selection of it can be refused.
    assert [text.partition(":")[0] for text in refused] == ([] if auto_selected else ["eth9"])
    assert "parent link to eth9 not synced" in unset_link


def test_two_new_rows_with_one_name_create_one_interface(client):
    """Each row alone can create the interface; together the second one is refused, and it does not bind the first."""
    device = _device("writer-one-name")
    seed_ports(device, [sync_port(1, "eth1"), sync_port(2, "eth1", alias="second")])

    response = post_interface_sync(client, device, [1, 2], htmx=False)

    assert written_port_ids(response) == {1}
    assert _port_of(device.interfaces.get()) == 1
    assert _warnings(response) == ["1 interface(s) skipped: eth1 (another selected row takes its name)."]


def test_a_row_that_the_database_refuses_does_not_stop_the_other_rows(client, monkeypatch):
    """Another user creates the interface of port 1 between the plan and the write, so only that row is refused."""
    device = _device("writer-database-refusal")
    other = bound_interface(device, "eth2", 2)
    seed_ports(device, [sync_port(1, "eth1", alias="one"), sync_port(2, "eth2", alias="two"), sync_port(3, "eth3")])
    real_apply = interface_views.apply_rows

    def create_first(*args, **kwargs):
        # bulk_create sends no signal, so the row is not one that the sync wrote.
        Interface.objects.bulk_create([Interface(device=device, name="eth1", type="other")])
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(interface_views, "apply_rows", create_first)
    response = post_interface_sync(client, device, [1, 2, 3], htmx=False)

    other.refresh_from_db()
    created = device.interfaces.get(name="eth1")
    assert (_port_of(created), created.description) == (None, "")
    assert (other.description, _port_of(device.interfaces.get(name="eth3"))) == ("two", 3)
    assert _warnings(response) == [f"1 interface(s) skipped: eth1 ({interface_apply.CONCURRENT_CHANGE_REASON})."]
    assert ("success", SYNCED) in messages_on(response.wsgi_request)


@pytest.mark.parametrize("change", ["deleted", "renamed", "retyped", "bound to another port"])
@pytest.mark.parametrize("relation", ["lag", "parent"])
def test_a_link_target_that_changes_after_the_plan_stops_the_sync(client, monkeypatch, relation, change):
    """The planned link names an interface that is not the planned one any more, so the attempt saves nothing."""
    device = _device("writer-target-changed")
    if relation == "lag":
        source = bound_interface(device, "eth1", 1, iface_type="1000base-t")
        target = bound_interface(device, "Po1", 100, iface_type="lag")
        ports = [sync_port(1, "eth1", alias="uplink"), sync_port(100, "Po1", if_type=LAG_TYPE)]
    else:
        source = bound_interface(device, "eth2.10", 1, iface_type="virtual")
        target = bound_interface(device, "eth2", 100, iface_type="1000base-t")
        ports = [sync_port(1, "eth2.10", alias="uplink", if_type="l2vlan"), sync_port(100, "eth2")]
    seed_ports(device, ports, [port_pair(1, 100)] if relation == "lag" else [])
    post_interface_sync(client, device, [1], htmx=False)
    source.refresh_from_db()
    assert getattr(source, f"{relation}_id") == target.pk, "precondition: without a change the sync sets the link"
    Interface.objects.filter(pk=source.pk).update(description="", **{relation: None})
    real_link_pass = interface_apply._write_links

    def change_first(*args):
        row = Interface.objects.filter(pk=target.pk)
        if change == "deleted":
            row.delete()
        elif change == "renamed":
            row.update(name="renamed")
        elif change == "retyped":
            row.update(type="10gbase-t")
        else:
            seed_mapping(row.get(), SERVER_KEY, own=101)
        return real_link_pass(*args)

    monkeypatch.setattr(interface_apply, "_write_links", change_first)
    response = post_interface_sync(client, device, [1], htmx=False)

    source.refresh_from_db()
    assert (source.description, getattr(source, f"{relation}_id")) == ("", None)
    assert messages_on(response.wsgi_request)[-1][0] == "error"


def test_a_rename_to_the_name_of_an_interface_that_the_same_sync_creates_is_refused(client):
    """The renamed row is refused as a whole, so it is not written as something other than what it showed."""
    device = _device("writer-rename-new-name")
    interface = bound_interface(device, "eth-old", 2)
    seed_ports(device, [sync_port(1, "eth1"), sync_port(2, "eth1", alias="second")])

    response = post_interface_sync(client, device, [1, 2], htmx=False)

    interface.refresh_from_db()
    assert written_port_ids(response) == {1}
    assert (interface.name, interface.description) == ("eth-old", "")
    assert _warnings(response) == ["1 interface(s) skipped: eth1 (another selected row takes its name)."]


@pytest.mark.parametrize("type_excluded", [True, False])
def test_a_type_rule_refuses_a_parent_link_only_when_the_sync_writes_the_type(client, type_excluded):
    """The stored type accepts a parent, and the type of the rule does not."""
    device = _device("writer-parent-rule")
    InterfaceTypeMapping.objects.create(name_pattern=r"^eth2\.10$", netbox_type="1000base-t")
    parent = bound_interface(device, "eth2", 2)
    child = bound_interface(device, "eth2.10", 3, iface_type="virtual")
    seed_ports(device, [sync_port(2, "eth2"), sync_port(3, "eth2.10", if_type="l2vlan")])
    excluded = ("vlans", "type") if type_excluded else ("vlans",)

    response = post_interface_sync(client, device, [3], htmx=False, exclude_columns=excluded)

    child.refresh_from_db()
    if type_excluded:
        assert (child.parent_id, child.type) == (parent.pk, "virtual")
        assert _warnings(response) == []
    else:
        assert (child.parent_id, child.type) == (None, "1000base-t")
        assert "sets type 1000base-t" in _warnings(response)[0]


@pytest.mark.parametrize(
    ("stored", "selected", "type_excluded", "linked"),
    [
        ("lag", [1], False, True),
        ("lag", [1, 100], False, False),
        ("lag", [1, 100], True, True),
        ("1000base-t", [1], False, False),
    ],
    ids=["aggregate not selected", "aggregate gets the type", "type excluded", "aggregate is no LAG now"],
)
def test_a_type_rule_of_the_aggregate_counts_only_when_the_sync_writes_it(
    client, stored, selected, type_excluded, linked
):
    """The member link needs the type that the aggregate has at the end of the sync."""
    device = _device("writer-lag-rule")
    InterfaceTypeMapping.objects.create(name_pattern="^Po1$", netbox_type="1000base-t")
    member = bound_interface(device, "eth1", 1)
    aggregate = bound_interface(device, "Po1", 100, iface_type=stored)
    seed_ports(device, [sync_port(1, "eth1"), sync_port(100, "Po1", if_type=LAG_TYPE)], [port_pair(1, 100)])
    excluded = ("vlans", "type") if type_excluded else ("vlans",)

    response = post_interface_sync(client, device, selected, htmx=False, exclude_columns=excluded)

    member.refresh_from_db()
    aggregate.refresh_from_db()
    assert member.lag_id == (aggregate.pk if linked else None)
    assert aggregate.type == ("lag" if linked else "1000base-t")
    assert len(_warnings(response)) == (0 if linked else 1)


@pytest.mark.parametrize("linked", [False, True], ids=["new link", "present link"])
@pytest.mark.parametrize("submit", ["row action", "selection"])
def test_a_sync_without_the_row_of_the_aggregate_leaves_the_aggregate_as_it_is(client, submit, linked):
    """The link needs the type LAG, which only a sync of the row of the aggregate gives to it."""
    device = _device("writer-lag-alone")
    member = bound_interface(device, "eth1", 1)
    aggregate = bound_interface(device, "Po1", 100, iface_type="1000base-t")
    if linked:
        Interface.objects.filter(pk=member.pk).update(lag=aggregate)
    seed_ports(
        device,
        [sync_port(1, "eth1", alias="uplink"), sync_port(100, "Po1", if_type=LAG_TYPE)],
        [port_pair(1, 100)],
    )
    before = Interface.objects.filter(pk=aggregate.pk).values().get()

    if submit == "row action":
        response = sync_interface_row(client, device, 1, htmx=False)
    else:
        response = post_interface_sync(client, device, [1], htmx=False)

    member.refresh_from_db()
    assert Interface.objects.filter(pk=aggregate.pk).values().get() == before
    assert (member.description, member.lag_id) == ("uplink", aggregate.pk if linked else None)
    # A link that is set needs nothing, so only a missing one names the row that must sync too.
    assert [("eth1" in text, "Po1" in text) for text in _warnings(response)] == ([] if linked else [(True, True)])


def test_a_sync_of_both_rows_gives_the_aggregate_the_type_that_the_link_needs(client):
    """No type mapping gives the type, so it comes with the link."""
    InterfaceTypeMapping.objects.all().delete()
    device = _device("writer-lag-both")
    member = bound_interface(device, "eth1", 1)
    aggregate = bound_interface(device, "Po1", 100, iface_type="1000base-t")
    seed_ports(device, [sync_port(1, "eth1"), sync_port(100, "Po1", if_type=LAG_TYPE)], [port_pair(1, 100)])

    response = post_interface_sync(client, device, [1, 100], htmx=False)

    member.refresh_from_db()
    aggregate.refresh_from_db()
    assert (member.lag_id, aggregate.type, _warnings(response)) == (aggregate.pk, "lag", [])


def test_an_aggregate_that_the_sync_refuses_keeps_its_type_for_the_member_link(client):
    """The selected aggregate is not written, so its rule gives it no type and the stored LAG gets the member."""
    device = _device("writer-lag-refused")
    InterfaceTypeMapping.objects.create(name_pattern="^P{70}$", netbox_type="1000base-t")
    member = bound_interface(device, "eth1", 1)
    aggregate = bound_interface(device, "Po1", 100, iface_type="lag")
    seed_ports(device, [sync_port(1, "eth1"), sync_port(100, "P" * 70, if_type=LAG_TYPE)], [port_pair(1, 100)])

    post_interface_sync(client, device, [1, 100], htmx=False)

    member.refresh_from_db()
    aggregate.refresh_from_db()
    assert (member.lag_id, aggregate.type) == (aggregate.pk, "lag")


@pytest.mark.parametrize("related_row", ["not selected", "selected", "auto-selected"])
def test_a_related_row_takes_the_chassis_namesake_only_while_it_is_not_selected(client, related_row):
    """The unbound interfaces of the chassis are all on member 1, and the ports say member 2."""
    _chassis, (page, member) = make_virtual_chassis_members("writer-namesake")
    seed_mapping(page, SERVER_KEY, own=501)
    parent = make_interface(page, "Ethernet2/1")
    child = make_interface(page, "Ethernet2/1.10", iface_type="virtual")
    seed_ports(page, [sync_port(2, "Ethernet2/1"), sync_port(3, "Ethernet2/1.10", if_type="l2vlan")])
    selected, members = [3], {3: page.pk}
    if related_row == "selected":
        selected, members = [2, 3], {2: member.pk, 3: page.pk}

    auto_select = related_row == "auto-selected"
    post_interface_sync(
        client, page, selected, htmx=False, members=members, auto_select=auto_select, taken=[2] if auto_select else []
    )

    child.refresh_from_db()
    assert _port_of(child) == 3
    if related_row == "not selected":
        assert child.parent_id == parent.pk
    else:
        assert child.parent == Interface.objects.get(device=member, name="Ethernet2/1")


def test_the_type_that_a_member_link_gives_keeps_a_concurrent_edit_of_the_aggregate(client, monkeypatch):
    """Another user edits both interfaces after the attributes are written: the edit survives the link and the type."""
    # No type mapping gives the type, so it comes with the link.
    InterfaceTypeMapping.objects.all().delete()
    device = _device("writer-lag-concurrent")
    member = bound_interface(device, "eth1", 1)
    aggregate = bound_interface(device, "Po1", 100, iface_type="1000base-t")
    seed_ports(device, [sync_port(1, "eth1"), sync_port(100, "Po1", if_type=LAG_TYPE)], [port_pair(1, 100)])
    real_link_pass = interface_apply._write_links

    def edit_first(*args):
        Interface.objects.filter(pk__in=[member.pk, aggregate.pk]).update(description="edited")
        return real_link_pass(*args)

    monkeypatch.setattr(interface_apply, "_write_links", edit_first)
    post_interface_sync(client, device, [1, 100], htmx=False)

    member.refresh_from_db()
    aggregate.refresh_from_db()
    assert (member.lag_id, aggregate.type) == (aggregate.pk, "lag")
    assert (member.description, aggregate.description) == ("edited", "edited")


def test_a_stored_lag_gets_its_member_when_a_controller_row_has_its_name(client):
    """The second row makes the name ambiguous, so the link waits for the row of the LAG, which keeps its type."""
    device = seed_mapping(make_device("writer-lag-shared-name"), SERVER_KEY, own=501, oob=502, oob_type="idrac")
    aggregate = make_interface(device, "bond0", iface_type="lag")
    member = bound_interface(device, "eth1", 1)
    seed_ports(
        device,
        [sync_port(1, "eth1"), sync_port(100, "bond0", if_type=LAG_TYPE)],
        [port_pair(1, 100)],
        oob_ports=[sync_port(9001, "bond0")],
    )

    post_interface_sync(client, device, [1, 100], htmx=False, exclude_columns=("vlans", "type"))

    member.refresh_from_db()
    assert member.lag_id == aggregate.pk


def test_a_link_that_matches_moves_when_the_same_sync_writes_the_lag_on_another_member(client):
    """The controller row makes the name ambiguous, and both members have the LAG: the selected row decides."""
    _chassis, (page, other) = make_virtual_chassis_members("writer-lag-moves")
    seed_mapping(page, SERVER_KEY, own=501, oob=502, oob_type="idrac")
    present, chosen = (make_interface(device, "Port-channel1", iface_type="lag") for device in (page, other))
    member = bound_interface(page, "Ethernet1/1", 1)
    Interface.objects.filter(pk=member.pk).update(lag=present)
    seed_ports(
        page,
        [sync_port(1, "Ethernet1/1"), sync_port(100, "Port-channel1", if_type=LAG_TYPE)],
        [port_pair(1, 100)],
        oob_ports=[sync_port(9001, "Port-channel1")],
    )

    post_interface_sync(client, page, [1, 100], htmx=False, members={100: other.pk})

    member.refresh_from_db()
    assert member.lag_id == chosen.pk


def test_a_parent_row_is_created_when_a_rule_ignores_the_port_on_the_member_of_its_namesake(client):
    """The unbound interface of the other member may not stand for the port, so the child gets the new parent."""
    _chassis, (page, member) = make_virtual_chassis_members("writer-namesake-ignored")
    page.platform = Platform.objects.create(name="writer-namesake-ignored", slug="writer-namesake-ignored")
    seed_mapping(page, SERVER_KEY, own=501)
    InterfaceTypeMapping.objects.create(name_pattern="^Ethernet2/1$", platform=page.platform, action="ignore")
    make_interface(page, "Ethernet2/1")
    child = bound_interface(member, "Ethernet2/1.10", 3, iface_type="virtual")
    seed_ports(page, [sync_port(2, "Ethernet2/1"), sync_port(3, "Ethernet2/1.10", if_type="l2vlan")])

    post_interface_sync(client, page, [3], htmx=False, members={3: member.pk}, auto_select=True, taken=[2])

    child.refresh_from_db()
    assert child.parent == Interface.objects.get(device=member, name="Ethernet2/1")
