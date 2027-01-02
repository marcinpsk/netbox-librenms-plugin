"""
A VLAN without a group is available to a device only when it has no site or the device's site, as NetBox requires.

The tests go through the real views: the interface sync, the VLAN tab refresh and writer, and the
two VLAN group verify endpoints. A VLAN without a group at another site must never match.
"""

import json

import pytest
from dcim.models import Device, Interface, Site
from django.urls import reverse
from ipam.models import VLAN, VLANGroup
from virtualization.models import VirtualMachine, VMInterface

from netbox_librenms_plugin.tests.conftest import (
    configure_default_librenms_server,
    make_device,
    make_superuser,
    make_vm,
)
from netbox_librenms_plugin.tests.interface_sync_post_helpers import post_interface_sync, seed_ports, sync_port
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.source_snapshot_helpers import port_vlans
from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms, messages_on
from netbox_librenms_plugin.tests.vlan_intent_helpers import (
    reassess,
    row_tokens,
    seed_vlans,
    sync,
    sync_url,
    tab_tokens,
)
from netbox_librenms_plugin.views.mixins import VlanAssignmentMixin

LIBRENMS_ID = 4300
SITE_CASES = pytest.mark.parametrize(
    "vlan_site, available",
    [("other", False), ("own", True), ("none", True)],
    ids=["other-site", "own-site", "no-site"],
)


def _other_site():
    site, _ = Site.objects.get_or_create(name="Groupless other site", slug="groupless-other-site")
    return site


def _vlan_site(vlan_site, owner):
    """Return the site for a VLAN that is at another site, at the owner's site, or at no site."""
    return {"other": _other_site(), "own": owner.site, "none": None}[vlan_site]


def _owner(owner_type, name):
    """Return a device, or a VM at the site of a device, so the VM has a site too."""
    device = make_device(name, librenms_cf={"default": {"id": LIBRENMS_ID}})
    if owner_type == "device":
        return device
    vm = make_vm(f"{name}-vm")
    vm.site = device.site
    vm.save()
    return seed_mapping(vm, "default", own=LIBRENMS_ID)


def _interface(owner, name):
    if isinstance(owner, VirtualMachine):
        return VMInterface.objects.get(virtual_machine=owner, name=name)
    return Interface.objects.get(device=owner, name=name)


@pytest.fixture(autouse=True)
def _server(settings):
    configure_default_librenms_server(settings)


@pytest.mark.django_db
@pytest.mark.parametrize("owner_type", ["device", "vm"])
@SITE_CASES
def test_the_interface_sync_sets_an_untagged_vlan_without_a_group_only_at_its_site(
    client, owner_type, vlan_site, available
):
    """An untagged VID that matches only a VLAN at another site is missing; the interface gets no VLAN."""
    owner = _owner(owner_type, f"groupless-untagged-{owner_type}-{vlan_site}")
    vlan = VLAN.objects.create(vid=1, name="default", site=_vlan_site(vlan_site, owner))
    seed_ports(owner, [sync_port(10, "ether1", **port_vlans("access", untagged=1))])
    client.force_login(make_superuser(f"groupless-untagged-{owner_type}-{vlan_site}-user"))

    response = post_interface_sync(client, owner, [10], htmx=False, exclude_columns=("mac_address",))

    assert response.status_code == 302
    assert _interface(owner, "ether1").untagged_vlan == (vlan if available else None)


@pytest.mark.django_db
@SITE_CASES
def test_the_interface_sync_tags_a_vlan_without_a_group_only_at_its_site(client, vlan_site, available):
    """A tagged VID that matches only a VLAN at another site is missing; the interface gets no tagged VLAN."""
    device = make_device(f"groupless-tagged-{vlan_site}", librenms_cf={"default": {"id": LIBRENMS_ID}})
    vlan = VLAN.objects.create(vid=1, name="default", site=_vlan_site(vlan_site, device))
    seed_ports(device, [sync_port(10, "ether1", **port_vlans("tagged", tagged=[1]))])
    client.force_login(make_superuser(f"groupless-tagged-{vlan_site}-user"))

    response = post_interface_sync(client, device, [10], htmx=False, exclude_columns=("mac_address",))

    assert response.status_code == 302
    assert list(_interface(device, "ether1").tagged_vlans.all()) == ([vlan] if available else [])


@pytest.mark.django_db
def test_a_hidden_vlan_without_a_group_at_another_site_does_not_stop_the_vlan_write(client):
    """The device cannot use that VLAN, so a grant that hides it hides nothing in the device's scope."""
    device = make_device("groupless-hidden-other", librenms_cf={"default": {"id": LIBRENMS_ID}})
    vlan = VLAN.objects.create(vid=1, name="default")
    VLAN.objects.create(vid=1, name="default", site=_other_site())
    seed_ports(device, [sync_port(10, "ether1", **port_vlans("access", untagged=1))])
    user = make_user_with_perms("groupless-hidden-other-user", [("view", Device), ("view", VLANGroup)])
    user = grant(user, "view", VLAN, constraints={"site__isnull": True})
    for action in ("view", "add", "change"):
        user = grant(user, action, Interface)
    client.force_login(user)

    response = post_interface_sync(client, device, [10], htmx=False, exclude_columns=("mac_address",))

    assert response.status_code == 302
    assert _interface(device, "ether1").untagged_vlan == vlan


@pytest.mark.django_db
def test_the_maps_of_one_member_drop_a_vlan_without_a_group_at_the_site_of_another_member():
    """The union of a virtual chassis holds the VLANs of each member's site; each member keeps only its own."""
    own = make_device("groupless-member-own")
    other = make_device("groupless-member-other")
    other.site = _other_site()
    other.save()
    own_vlan = VLAN.objects.create(vid=1, name="own", site=own.site)
    other_vlan = VLAN.objects.create(vid=1, name="other", site=other.site)
    global_vlan = VLAN.objects.create(vid=2, name="global")
    mixin = VlanAssignmentMixin()

    union = mixin._build_vlan_lookup_maps([], devices=[own, other])
    member_maps = mixin.restrict_vlan_lookup_maps(union, [], device=own)

    assert set(union["vid_to_vlans"][1]) == {own_vlan, other_vlan}
    assert member_maps["vid_to_vlans"] == {1: [own_vlan], 2: [global_vlan]}


@pytest.fixture
def vlan_librenms(live_librenms, configure_librenms):
    """Serve VLAN rows from a loopback LibreNMS, and keep the refreshed snapshot for the writer."""
    configure_librenms(
        {"default": {"librenms_url": live_librenms.server.url, "api_token": "test-token", "verify_ssl": False}}
    )

    def serve(rows):
        body = {"status": "ok", "vlans": [{"device_id": LIBRENMS_ID, **row} for row in rows]}
        live_librenms.server.register("/api/v0/resources/vlans", body, method="GET")

    return serve


@pytest.mark.django_db
@SITE_CASES
def test_the_vlan_tab_finds_and_writes_a_vlan_without_a_group_only_at_its_site(
    client, vlan_librenms, vlan_site, available
):
    """The tab does not show a VLAN at another site as present, and the writer creates a global VLAN instead."""
    device = make_device(f"groupless-tab-{vlan_site}", librenms_cf={"default": {"id": LIBRENMS_ID}})
    existing = VLAN.objects.create(vid=1, name="office", site=_vlan_site(vlan_site, device))
    vlan_librenms([{"vlan_vlan": 1, "vlan_name": "office"}])
    client.force_login(make_superuser(f"groupless-tab-{vlan_site}-user"))

    refreshed = client.post(
        reverse("plugins:netbox_librenms_plugin:device_vlan_sync", kwargs={"pk": device.pk}),
        {"server_key": "default"},
        HTTP_HX_REQUEST="true",
    )
    row = refreshed.context["vlan_sync"]["vlan_table"].data[0]
    written = sync(client, device, [row_tokens(refreshed.content.decode())[1]], htmx=False)

    assert refreshed.status_code == 200
    assert row["exists_in_netbox"] is available
    assert written.status_code == 302
    existing.refresh_from_db()
    assert (existing.name, existing.site) == ("office", _vlan_site(vlan_site, device))
    created = VLAN.objects.exclude(pk=existing.pk).filter(vid=1)
    assert [(vlan.group, vlan.site, vlan.name) for vlan in created] == ([] if available else [(None, None, "office")])


def _device_with_vlan_row(name, vlan_name):
    """Return a device whose VLAN snapshot holds one row for VID 1."""
    device = make_device(name, librenms_cf={"default": {"id": LIBRENMS_ID}})
    seed_vlans(device, [{"vlan_vlan": 1, "vlan_name": vlan_name}])
    return device


@pytest.mark.django_db
@SITE_CASES
def test_the_vlan_tab_group_check_finds_a_vlan_without_a_group_only_at_its_site(client, vlan_site, available):
    """The VLAN tab's group check reads the VLANs of the device, not every VLAN without a group."""
    device = _device_with_vlan_row(f"groupless-tab-check-{vlan_site}", "office")
    VLAN.objects.create(vid=1, name="office", site=_vlan_site(vlan_site, device))
    client.force_login(make_superuser(f"groupless-tab-check-{vlan_site}-user"))

    response = reassess(client, device, "1", None)

    assert response.status_code == 200
    assert response.json()["exists_in_netbox"] is available


@pytest.mark.django_db
@SITE_CASES
def test_the_interface_tab_group_check_finds_a_vlan_without_a_group_only_at_its_site(client, vlan_site, available):
    """The interface tab's group check counts a VLAN without a group as missing when it is at another site."""
    device = make_device(f"groupless-iface-check-{vlan_site}")
    VLAN.objects.create(vid=1, name="default", site=_vlan_site(vlan_site, device))
    client.force_login(make_superuser(f"groupless-iface-check-{vlan_site}-user"))

    body = {"device_id": device.pk, "interface_name": "ether1", "vid": "1", "vlan_type": "U", "vlan_group_id": ""}
    response = client.post(
        reverse("plugins:netbox_librenms_plugin:verify_vlan_group"),
        data=json.dumps(body),
        content_type="application/json",
    )

    assert response.status_code == 200
    assert response.json()["is_missing"] is not available


@pytest.mark.django_db
def test_the_interface_sync_prefers_the_vlan_at_the_device_site_to_a_global_vlan(client):
    """NetBox allows a global VLAN and a site VLAN with one VID; the VLAN at the device's site is the more specific."""
    device = make_device("groupless-prefer-site", librenms_cf={"default": {"id": LIBRENMS_ID}})
    VLAN.objects.create(vid=1, name="global")
    local = VLAN.objects.create(vid=1, name="local", site=device.site)
    seed_ports(device, [sync_port(10, "ether1", **port_vlans("tagged", untagged=1, tagged=[1]))])
    client.force_login(make_superuser("groupless-prefer-site-user"))

    response = post_interface_sync(client, device, [10], htmx=False, exclude_columns=("mac_address",))

    assert response.status_code == 302
    interface = _interface(device, "ether1")
    assert (interface.untagged_vlan, list(interface.tagged_vlans.all())) == (local, [local])


@pytest.mark.django_db
@pytest.mark.parametrize("other_site", ["global", "other"])
def test_the_vlan_tab_renames_only_the_vlan_at_the_device_site_after_confirmation(client, other_site):
    """A second VLAN without a group, global or at another site, neither blocks nor takes the confirmed rename."""
    device = _device_with_vlan_row(f"groupless-rename-{other_site}", "new")
    local = VLAN.objects.create(vid=1, name="old", site=device.site)
    other = VLAN.objects.create(vid=1, name="old", site=_other_site() if other_site == "other" else None)
    client.force_login(make_superuser(f"groupless-rename-{other_site}-user"))

    disclosed = sync(client, device, [tab_tokens(client, device)[1]])
    conflicts = disclosed.context["conflicts"]
    confirmed = sync(client, device, [conflicts[0]["token"]], confirm=True, htmx=False)

    assert [(conflict["current_name"], conflict["group"]) for conflict in conflicts] == [("old", device.site.name)]
    assert confirmed.status_code == 302
    local.refresh_from_db()
    other.refresh_from_db()
    assert (local.name, other.name) == ("new", "old")
    assert VLAN.objects.filter(vid=1).count() == 2


@pytest.mark.django_db
def test_a_missing_vlan_grant_does_not_stop_the_vlan_write_when_only_another_site_has_the_vlan(client):
    """The device cannot use a VLAN without a group at another site, so a missing VLAN grant hides nothing from it."""
    device = make_device("groupless-no-vlan-grant", librenms_cf={"default": {"id": LIBRENMS_ID}})
    VLAN.objects.create(vid=1, name="default", site=_other_site())
    seed_ports(device, [sync_port(10, "ether1", **port_vlans("access", untagged=1))])
    user = make_user_with_perms("groupless-no-vlan-grant-user", [("view", Device), ("view", VLANGroup)])
    for action in ("view", "add", "change"):
        user = grant(user, action, Interface)
    client.force_login(user)

    response = post_interface_sync(client, device, [10], htmx=False, exclude_columns=("mac_address",))

    assert [level for level, _text in messages_on(response.wsgi_request)] == ["success"]
    interface = _interface(device, "ether1")
    assert (interface.mode, interface.untagged_vlan) == ("access", None)


@pytest.mark.django_db
def test_the_vlan_tab_group_check_shows_the_vlan_at_the_device_site_before_a_global_vlan(client):
    """The check answers with the VLAN that the writer takes, so it compares the VLAN at the device's site."""
    device = _device_with_vlan_row("groupless-check-prefer-site", "local")
    VLAN.objects.create(vid=1, name="global")
    VLAN.objects.create(vid=1, name="local", site=device.site)
    client.force_login(make_superuser("groupless-check-prefer-site-user"))

    response = reassess(client, device, "1", None)

    assert (response.json()["exists_in_netbox"], response.json()["name_matches"]) == (True, True)


@pytest.mark.django_db
def test_the_vlan_tab_refuses_a_confirmed_rename_after_the_disclosed_site_of_the_vlan_changes(client):
    """The disclosure names the site of the VLAN, so a VLAN made global after it needs a new confirmation."""
    device = _device_with_vlan_row("groupless-rename-site-cleared", "new")
    local = VLAN.objects.create(vid=1, name="old", site=device.site)
    client.force_login(make_superuser("groupless-rename-site-cleared-user"))

    disclosed = sync(client, device, [tab_tokens(client, device)[1]])
    local.site = None
    local.save()
    confirmed = sync(client, device, [disclosed.context["conflicts"][0]["token"]], confirm=True, htmx=False)

    assert confirmed.status_code == 302
    local.refresh_from_db()
    assert (local.name, local.site) == ("old", None)
    assert [level for level, _text in messages_on(confirmed.wsgi_request)] == ["error", "warning"]


@pytest.mark.django_db
def test_the_name_map_keeps_the_vlan_at_the_device_site_before_a_global_vlan_with_the_same_name():
    """Every map prefers the VLAN at the device's site, so the VID and name map agrees with the group map."""
    device = make_device("groupless-name-map")
    VLAN.objects.create(vid=1, name="office")
    local = VLAN.objects.create(vid=1, name="office", site=device.site)

    maps = VlanAssignmentMixin()._build_vlan_lookup_maps([], devices=[device])

    assert (maps["vid_group_to_vlan"][(1, None)], maps["vid_name_to_vlan"][(1, "office")]) == (local, local)


@pytest.mark.django_db
@pytest.mark.parametrize("current_name", ["old", "new"], ids=["rename", "unchanged"])
def test_the_vlan_tab_skips_a_vlan_that_moves_to_another_site_before_the_row_lock(client, current_name):
    """The writer locks the VLANs in the scope of the row, so a VLAN that left it after the check is skipped."""
    from django.db import connection

    device = _device_with_vlan_row(f"groupless-moved-{current_name}", "new")
    global_vlan = VLAN.objects.create(vid=1, name="global")
    local = VLAN.objects.create(vid=1, name=current_name, site=device.site)
    other_site = _other_site()
    client.force_login(make_superuser(f"groupless-moved-{current_name}-user"))
    tokens = tab_tokens(client, device)
    moved = []

    def move_before_the_vlan_lock(execute, sql, params, many, context):
        if not moved and "FOR UPDATE" in sql and '"ipam_vlan"' in sql:
            moved.append(True)
            VLAN.objects.filter(pk=local.pk).update(site=other_site)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(move_before_the_vlan_lock):
        response = sync(client, device, [tokens[1]], htmx=False)

    assert moved
    assert response.status_code == 302
    assert [level for level, _text in messages_on(response.wsgi_request)] == ["error", "warning"]
    assert set(VLAN.objects.filter(vid=1).values_list("pk", "name", "site")) == {
        (global_vlan.pk, "global", None),
        (local.pk, current_name, other_site.pk),
    }


@pytest.mark.django_db
@pytest.mark.parametrize("current_name", ["old", None], ids=["at-the-site", "at-another-site"])
def test_the_vlan_review_step_reads_only_the_vlans_that_the_device_may_use(client, current_name):
    """The review page names the site of a VLAN at the device's site, and offers a create for a VLAN elsewhere."""
    device = _device_with_vlan_row(f"groupless-review-{current_name}", "new")
    VLAN.objects.create(vid=1, name="old", site=device.site if current_name else _other_site())
    client.force_login(make_superuser(f"groupless-review-{current_name}-user"))

    response = client.post(
        sync_url(device),
        {"server_key": "default", "action": "create_vlans", "review_choices": "1", "select": ["1"], "vlan_group_1": ""},
    )

    assert response.status_code == 200
    assert [(entry["current_name"], entry["group"]) for entry in response.context["conflicts"]] == [
        (current_name, device.site.name if current_name else "Global")
    ]
