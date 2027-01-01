"""
Branch coverage for the VLAN verify and override endpoints in ``views/object_sync/devices.py``.

The primary home for these endpoints is ``test_coverage_devices.py``. These cases live in their
own file because higher branches of the PR stack grow that file's tail, so appending there
conflicts on every restack.
"""

import json

import pytest
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping


SERVER_KEY = "default"


def _json_post(client, route_name, body):
    """POST a JSON body to one of the plugin's verify endpoints."""
    from django.urls import reverse

    return client.post(
        reverse(f"plugins:netbox_librenms_plugin:{route_name}"),
        data=json.dumps(body),
        content_type="application/json",
    )


def _plugin_reader(username):
    """Create a real user with plugin read access only: no plugin write, no NetBox object grants."""
    from django.apps import apps
    from django.contrib.auth import get_user_model
    from netbox_librenms_plugin.tests.view_test_helpers import grant

    user = get_user_model().objects.create_user(username=username, password="x")
    settings_model = apps.get_model("netbox_librenms_plugin", "LibreNMSSettings")
    return grant(user, "view", settings_model, name=f"{username}-plugin-view")


def _vlan_group(name):
    """Create a real VLANGroup."""
    from ipam.models import VLANGroup

    return VLANGroup.objects.create(name=name, slug=name.lower().replace(" ", "-"))


def _vlan(vid, name, *, group=None):
    """Create a real VLAN, optionally inside *group*."""
    from ipam.models import VLAN

    return VLAN.objects.create(vid=vid, name=name, group=group)


def _tagged_interface(device, name, vlans):
    """Create a real tagged interface carrying *vlans*."""
    from netbox_librenms_plugin.tests.conftest import make_interface

    interface = make_interface(device, name)
    interface.mode = "tagged"
    interface.save()
    interface.tagged_vlans.set(vlans)
    return interface


@pytest.mark.django_db
class TestSingleVlanGroupVerifyGate:
    """The endpoint checks the NetBox object permissions before it resolves the device."""

    def test_missing_object_permissions_are_reported_instead_of_the_device(self, client):
        """A plugin writer without the DCIM/IPAM view grants gets 403, not a device-scoped 404."""
        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

        device = make_device("vlan-verify-gate")
        client.force_login(make_user_with_perms("vlan-verify-gate-user", []))

        response = _json_post(
            client,
            "verify_vlan_group",
            {"object_type": "device", "device_id": device.pk, "vid": "110", "scope": "global"},
        )

        assert response.status_code == 403
        assert response.json() == {
            "error": "Missing permissions: dcim.view_device, ipam.view_vlangroup, ipam.view_vlan"
        }


@pytest.mark.django_db
class TestSingleVlanGroupVerifyPayloadGuards:
    """Each required payload field is rejected with its own structured 400."""

    def test_missing_device_id_is_rejected(self, client):
        """A payload without device_id returns the device error, not a 500."""
        from netbox_librenms_plugin.tests.conftest import make_superuser

        client.force_login(make_superuser("vlan-verify-no-device-user"))

        response = _json_post(client, "verify_vlan_group", {"object_type": "device", "vid": "110"})

        assert response.status_code == 400
        assert response.json() == {"status": "error", "message": "No device ID provided"}

    def test_missing_vid_is_rejected(self, client):
        """A payload with a device but no VID returns the VID error."""
        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser

        device = make_device("vlan-verify-no-vid")
        client.force_login(make_superuser("vlan-verify-no-vid-user"))

        response = _json_post(client, "verify_vlan_group", {"object_type": "device", "device_id": device.pk})

        assert response.status_code == 400
        assert response.json() == {"status": "error", "message": "No VID provided"}

    def test_non_numeric_vid_is_rejected(self, client):
        """A VID that is not an integer returns a structured 400 instead of raising."""
        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser

        device = make_device("vlan-verify-bad-vid")
        client.force_login(make_superuser("vlan-verify-bad-vid-user"))

        response = _json_post(
            client, "verify_vlan_group", {"object_type": "device", "device_id": device.pk, "vid": "not-a-vid"}
        )

        assert response.status_code == 400
        assert response.json() == {"status": "error", "message": "Invalid VID"}


@pytest.mark.django_db
class TestSingleVlanGroupVerifyGlobalScope:
    """The Global scope holds only VLANs without a group."""

    def test_a_grouped_vlan_is_missing_in_the_global_scope(self, client):
        """Only global VLANs resolve in the Global scope, so a grouped VID reads as missing."""
        from netbox_librenms_plugin.tests.conftest import make_device, make_interface, make_superuser

        device = make_device("vlan-verify-global-scope")
        group = _vlan_group("Verify Campus")
        _vlan(940, "grouped-only", group=group)
        global_vlan = _vlan(950, "global-only")
        interface = make_interface(device, "Ethernet1")
        interface.mode = "access"
        interface.untagged_vlan = global_vlan
        interface.save()
        client.force_login(make_superuser("vlan-verify-global-scope-user"))

        grouped = _json_post(
            client,
            "verify_vlan_group",
            {
                "object_type": "device",
                "device_id": device.pk,
                "interface_name": "Ethernet1",
                "vid": "940",
                "vlan_type": "U",
                "scope": "global",
            },
        )
        globally = _json_post(
            client,
            "verify_vlan_group",
            {
                "object_type": "device",
                "device_id": device.pk,
                "interface_name": "Ethernet1",
                "vid": "950",
                "vlan_type": "U",
                "scope": "global",
            },
        )

        assert grouped.json()["state"] == "missing"
        assert grouped.json()["css_class"] == "text-danger"
        assert globally.json()["state"] == "resolved"
        assert globally.json()["css_class"] == "text-success"


@pytest.mark.django_db
class TestSingleVlanGroupVerifyTaggedRows:
    """The tagged branch compares against the interface's real tagged VLANs and their groups."""

    def test_tagged_vlan_group_comparison_uses_the_netbox_vlan_group(self, client):
        """The same tagged VID matches in its own group and reads as a group mismatch in another."""
        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser

        device = make_device("vlan-verify-tagged")
        own_group = _vlan_group("Verify Tagged Own")
        other_group = _vlan_group("Verify Tagged Other")
        own_vlan = _vlan(930, "tagged-own", group=own_group)
        _vlan(930, "tagged-other", group=other_group)
        _tagged_interface(device, "Ethernet2", [own_vlan])
        client.force_login(make_superuser("vlan-verify-tagged-user"))

        same_group = _json_post(
            client,
            "verify_vlan_group",
            {
                "object_type": "device",
                "device_id": device.pk,
                "interface_name": "Ethernet2",
                "vid": "930",
                "vlan_type": "T",
                "scope": f"group:{own_group.pk}",
            },
        )
        other = _json_post(
            client,
            "verify_vlan_group",
            {
                "object_type": "device",
                "device_id": device.pk,
                "interface_name": "Ethernet2",
                "vid": "930",
                "vlan_type": "T",
                "scope": f"group:{other_group.pk}",
            },
        )

        assert same_group.json()["state"] == "resolved"
        assert same_group.json()["css_class"] == "text-success"
        assert other.json()["state"] == "resolved"
        assert other.json()["css_class"] == "text-warning"

    def test_a_tagged_vlan_that_netbox_does_not_have_is_missing(self, client):
        """A tagged VID that no visible VLAN has is missing, not resolved elsewhere."""
        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser

        device = make_device("vlan-verify-tagged-missing")
        _tagged_interface(device, "Ethernet3", [])
        client.force_login(make_superuser("vlan-verify-tagged-missing-user"))

        response = _json_post(
            client,
            "verify_vlan_group",
            {
                "object_type": "device",
                "device_id": device.pk,
                "interface_name": "Ethernet3",
                "vid": "931",
                "vlan_type": "T",
                "scope": "global",
            },
        )

        body = response.json()
        assert body["state"] == "missing"
        assert body["css_class"] == "text-danger"


@pytest.mark.django_db
class TestSaveVlanGroupOverridesBranches:
    """Persisting overrides needs plugin write access, a device id, and a resolvable cache scope."""

    def test_a_plugin_reader_cannot_persist_overrides(self, client, configure_librenms):
        """Plugin read access alone is refused with 403 and writes nothing to the cache."""
        from django.core.cache import cache
        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.views.object_sync.devices import SaveVlanGroupOverridesView

        device = seed_mapping(make_device("vlan-overrides-reader"), SERVER_KEY, own=161)
        overrides_key = SaveVlanGroupOverridesView().get_vlan_overrides_key(device, SERVER_KEY)
        client.force_login(_plugin_reader("vlan-overrides-reader-user"))

        response = _json_post(
            client,
            "save_vlan_group_overrides",
            {"object_type": "device", "device_id": device.pk, "server_key": SERVER_KEY, "choices": {"940": "group:21"}},
        )

        assert response.status_code == 403
        assert cache.get(overrides_key) is None

    def test_missing_device_id_is_rejected(self, client, configure_librenms):
        """A payload without device_id returns a structured 400 before the device lookup."""
        from netbox_librenms_plugin.tests.conftest import make_superuser

        client.force_login(make_superuser("vlan-overrides-no-device-user"))

        response = _json_post(
            client,
            "save_vlan_group_overrides",
            {"object_type": "device", "server_key": SERVER_KEY, "choices": {"941": "group:22"}},
        )

        assert response.status_code == 400
        assert response.json() == {"status": "error", "message": "No device ID provided"}

    @pytest.mark.parametrize(
        "choices", [None, [], {"10": "7"}, {"10": ""}, {"10": None}, {"0": "global"}, {"x": "global"}]
    )
    def test_a_choice_without_a_vid_or_a_scope_is_rejected(self, client, configure_librenms, choices):
        """Each choice names a VID and a scope; no other value becomes the Global scope."""
        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser
        from netbox_librenms_plugin.tests.source_snapshot_helpers import seed_interfaces_snapshot

        device = seed_mapping(make_device("vlan-overrides-malformed"), SERVER_KEY, own=162)
        seed_interfaces_snapshot(device, [], server_key=SERVER_KEY)
        client.force_login(make_superuser("vlan-overrides-malformed-user"))

        response = _json_post(
            client,
            "save_vlan_group_overrides",
            {"object_type": "device", "device_id": device.pk, "server_key": SERVER_KEY, "choices": choices},
        )

        assert response.status_code == 400
        assert response.json() == {"status": "error", "message": "Invalid VLAN choices"}

    def test_a_member_user_cannot_store_overrides_on_the_snapshot_of_a_hidden_master(self, client, configure_librenms):
        """The tab hides a snapshot whose owner the user cannot view, so the overrides refuse it too."""
        from dcim.models import Device
        from django.core.cache import cache
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members
        from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
        from netbox_librenms_plugin.tests.source_snapshot_helpers import seed_interfaces_snapshot
        from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms
        from netbox_librenms_plugin.views.object_sync.devices import SaveVlanGroupOverridesView

        _chassis, (master, member) = make_virtual_chassis_members("vlan-overrides-hidden-master")
        seed_mapping(master, SERVER_KEY, own=502)
        seed_interfaces_snapshot(master, [], server_key=SERVER_KEY)
        client.force_login(
            make_user_with_perms("vlan-overrides-hidden-master-user", [("view", Device)], constraints={"pk": member.pk})
        )

        response = _json_post(
            client,
            "save_vlan_group_overrides",
            {"object_type": "device", "device_id": member.pk, "server_key": SERVER_KEY, "choices": {"943": "group:24"}},
        )

        assert response.status_code == 400
        assert response.json() == {"status": "error", "message": "No cached port data; refresh interfaces first"}
        assert cache.get(SaveVlanGroupOverridesView().get_vlan_overrides_key(master, SERVER_KEY)) is None

    def test_a_chassis_without_a_master_refuses_the_overrides(self, client, configure_librenms):
        """A chassis without a master has no mapping owner, so no member stores the overrides in its place."""
        from django.core.cache import cache
        from netbox_librenms_plugin.mapping_owner import NO_MASTER_MESSAGE
        from netbox_librenms_plugin.tests.conftest import make_superuser, make_virtual_chassis_members
        from netbox_librenms_plugin.tests.source_snapshot_helpers import seed_interfaces_snapshot
        from netbox_librenms_plugin.views.object_sync.devices import SaveVlanGroupOverridesView

        chassis, (device, _sibling) = make_virtual_chassis_members("vlan-overrides-vc")
        cache.set(f"librenms_device_id_{device._meta.model_name}_{device.pk}_{SERVER_KEY}", 501, 300)
        view = SaveVlanGroupOverridesView()
        seed_interfaces_snapshot(device, [], server_key=SERVER_KEY, source_id=501)
        chassis.master = None
        chassis.save()
        client.force_login(make_superuser("vlan-overrides-vc-user"))

        response = _json_post(
            client,
            "save_vlan_group_overrides",
            {"object_type": "device", "device_id": device.pk, "server_key": SERVER_KEY, "choices": {"942": "group:23"}},
        )

        assert response.status_code == 409
        assert response.json() == {"error": NO_MASTER_MESSAGE}
        assert cache.get(view.get_vlan_overrides_key(device, SERVER_KEY)) is None


@pytest.mark.django_db
def test_the_vlan_verify_reads_an_interface_the_user_cannot_view_as_absent(client):
    """The verify compares only an interface in the view scope: a hidden one answers as a missing one."""
    from dcim.models import Device, Interface
    from ipam.models import VLAN, VLANGroup

    from netbox_librenms_plugin.tests.conftest import make_device
    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

    device = make_device("vlan-verify-hidden-iface")
    group = _vlan_group("Verify Hidden Iface")
    hidden = _tagged_interface(device, "Ethernet4", [_vlan(932, "hidden-iface", group=group)])
    user = make_user_with_perms("vlan-verify-hidden-user", [("view", Device), ("view", VLANGroup), ("view", VLAN)])
    client.force_login(grant(user, "view", Interface, constraints={"name": "VisibleOnly"}))
    body = {
        "object_type": "device",
        "device_id": device.pk,
        "interface_name": hidden.name,
        "vid": "932",
        "vlan_type": "T",
        "scope": f"group:{group.pk}",
    }

    hidden_response = _json_post(client, "verify_vlan_group", body)
    hidden.delete()
    absent_response = _json_post(client, "verify_vlan_group", body)

    # Both answers come from the interface lookup, not from an error that a missing input gives.
    assert (hidden_response.status_code, absent_response.status_code) == (200, 200)
    absent_answer = absent_response.json()
    assert (absent_answer["status"], absent_answer["css_class"], absent_answer["state"]) == (
        "success",
        "text-danger",
        "resolved",
    )
    assert hidden_response.json() == absent_answer


@pytest.mark.django_db
def test_the_vlan_verify_compares_an_interface_that_the_user_may_only_change(client):
    """A change grant shows the interface, so the verify compares its tagged VLAN as the table does."""
    from dcim.models import Device, Interface
    from ipam.models import VLAN, VLANGroup

    from netbox_librenms_plugin.tests.conftest import make_device
    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

    device = make_device("vlan-verify-change-iface")
    group = _vlan_group("Verify Change Iface")
    interface = _tagged_interface(device, "Ethernet5", [_vlan(933, "change-iface", group=group)])
    user = make_user_with_perms("vlan-verify-change-user", [("view", Device), ("view", VLANGroup), ("view", VLAN)])
    user = grant(user, "view", Interface, constraints={"name": "VisibleOnly"})
    client.force_login(grant(user, "change", Interface))

    response = _json_post(
        client,
        "verify_vlan_group",
        {
            "object_type": "device",
            "device_id": device.pk,
            "interface_name": interface.name,
            "vid": "933",
            "vlan_type": "T",
            "scope": f"group:{group.pk}",
        },
    )

    assert response.status_code == 200
    assert response.json()["css_class"] == "text-success"


def _vm_beside_a_device_with_its_pk(name):
    """
    Return a VM whose site has a VLAN group, that group, and a Device of another site with the primary key of the VM.

    VID 100 is in the group and in a group of the Device's site.
    """
    from dcim.models import Site
    from ipam.models import VLAN, VLANGroup
    from virtualization.models import VirtualMachine

    from netbox_librenms_plugin.tests.conftest import make_device
    from netbox_librenms_plugin.tests.interface_sync_post_helpers import seed_ports, sync_port
    from netbox_librenms_plugin.tests.source_snapshot_helpers import port_vlans

    device = make_device(f"{name}-device")
    site = Site.objects.create(name=f"{name}-vm", slug=f"{name}-vm")
    vm = VirtualMachine.objects.create(pk=device.pk, name=f"{name}-vm", site=site, status="active")
    seed_mapping(vm, SERVER_KEY, own=501)
    group, other = (
        VLANGroup.objects.create(name=f"{name}-{tag}", slug=f"{name}-{tag}", scope=scope)
        for tag, scope in (("vm-site", site), ("device-site", device.site))
    )
    for owner_group in (group, other):
        VLAN.objects.create(vid=100, name=owner_group.name, group=owner_group)
    VLAN.objects.create(vid=100, name=f"{name}-global")
    ports = [sync_port(port, f"ens{port}", **port_vlans("access", 100)) for port in (1, 2)]
    seed_ports(vm, ports)
    return vm, group, device


def _dialog_owner(client, vm, port_id):
    """Return the object that the VLAN dialog of a row posts, as the button of the row on the tab names it."""
    import re

    from netbox_librenms_plugin.tests.interface_sync_post_helpers import sync_page

    page = client.get(sync_page(vm), {"server_key": SERVER_KEY, "interface_name_field": "ifName"}).content.decode()
    [button] = re.findall(rf'<button[^>]*data-row-key="{port_id}"[^>]*>', page)
    return {
        "object_type": re.search(r'data-object-type="([^"]*)"', button).group(1),
        "device_id": re.search(r'data-device-id="([^"]*)"', button).group(1),
    }


@pytest.mark.django_db
def test_the_vlan_dialog_of_a_vm_checks_the_scope_of_the_vm(client, configure_librenms):
    """The Device with the primary key of the VM is at another site, so its scope does not have the group."""
    from netbox_librenms_plugin.tests.conftest import make_superuser

    vm, group, _device = _vm_beside_a_device_with_its_pk("vlan-verify-vm")
    interface = vm.interfaces.create(name="ens1", mode="access", untagged_vlan=group.vlans.get(vid=100))
    client.force_login(make_superuser("vlan-verify-vm-user"))

    response = _json_post(
        client,
        "verify_vlan_group",
        {
            **_dialog_owner(client, vm, 1),
            "interface_name": interface.name,
            "vid": "100",
            "vlan_type": "U",
            "scope": f"group:{group.pk}",
        },
    )

    assert response.status_code == 200, response.content
    assert (response.json()["state"], response.json()["css_class"]) == ("resolved", "text-success")


@pytest.mark.django_db
def test_a_scope_applied_to_all_rows_of_a_vm_shows_on_its_rows_and_is_synced(client, configure_librenms):
    from netbox_librenms_plugin.tests.conftest import make_superuser
    from netbox_librenms_plugin.tests.interface_sync_post_helpers import post_interface_sync, shown_vlan_choices

    vm, group, _device = _vm_beside_a_device_with_its_pk("vlan-overrides-vm")
    client.force_login(make_superuser("vlan-overrides-vm-user"))
    owner = _dialog_owner(client, vm, 1)
    before = shown_vlan_choices(client, vm)

    choices = {"100": "global"}
    response = _json_post(client, "save_vlan_group_overrides", {**owner, "server_key": SERVER_KEY, "choices": choices})
    shown = shown_vlan_choices(client, vm)
    post_interface_sync(client, vm, [1, 2], htmx=False, exclude_columns=("mac_address",), extra=shown)

    assert response.status_code == 200, response.content
    assert before == {f"vlan_group_{port}_100": f"group:{group.pk}" for port in (1, 2)}
    assert shown == {f"vlan_group_{port}_100": "global" for port in (1, 2)}
    assert [interface.untagged_vlan.group for interface in vm.interfaces.all()] == [None, None]


@pytest.mark.django_db
def test_a_scope_applied_to_all_rows_is_synced_only_where_the_owner_of_the_row_offers_it(client, configure_librenms):
    """Ports 1 and 2 have an ambiguous VID, and the member of port 3 is at a site without the chosen group."""
    from dcim.models import Interface, Site
    from ipam.models import VLAN, VLANGroup

    from netbox_librenms_plugin.tests.conftest import make_superuser, make_virtual_chassis_members
    from netbox_librenms_plugin.tests.interface_sync_post_helpers import (
        post_interface_sync,
        seed_ports,
        shown_vlan_choices,
        sync_port,
    )
    from netbox_librenms_plugin.tests.source_snapshot_helpers import port_vlans

    _chassis, (page, member) = make_virtual_chassis_members("vlan-overrides-owners")
    seed_mapping(page, SERVER_KEY, own=501)
    member.site = Site.objects.create(name="vlan-overrides-owners", slug="vlan-overrides-owners")
    member.save()
    twins = [VLANGroup.objects.create(name=f"owners-{n}", slug=f"owners-{n}", scope=page.site) for n in (1, 2)]
    elsewhere = VLANGroup.objects.create(name="owners-3", slug="owners-3", scope=member.site)
    for group in (*twins, elsewhere):
        VLAN.objects.create(vid=100, name=group.name, group=group)
    names = {1: "Ethernet1/1", 2: "Ethernet1/2", 3: "Ethernet2/1"}
    seed_ports(page, [sync_port(port, name, **port_vlans("access", 100)) for port, name in names.items()])
    client.force_login(make_superuser("vlan-overrides-owners-user"))
    before = shown_vlan_choices(client, page)

    chosen = f"group:{twins[1].pk}"
    body = {"object_type": "device", "device_id": page.pk, "server_key": SERVER_KEY, "choices": {"100": chosen}}
    assert _json_post(client, "save_vlan_group_overrides", body).status_code == 200
    shown = shown_vlan_choices(client, page)
    members = {"device_selection_1": page.pk, "device_selection_2": page.pk, "device_selection_3": member.pk}
    post_interface_sync(
        client, page, list(names), htmx=False, exclude_columns=("mac_address",), extra={**shown, **members}
    )

    own = f"group:{elsewhere.pk}"
    assert before == {"vlan_group_3_100": own}
    assert shown == {"vlan_group_1_100": chosen, "vlan_group_2_100": chosen, "vlan_group_3_100": own}
    written = Interface.objects.filter(device__in=(page, member)).values_list("name", "untagged_vlan__group")
    assert dict(written) == {names[1]: twins[1].pk, names[2]: twins[1].pk, names[3]: elsewhere.pk}


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["verify_vlan_group", "save_vlan_group_overrides"])
def test_the_vlan_dialog_of_a_vm_needs_a_vm_that_the_user_may_see(client, configure_librenms, route):
    """A grant for the Device with the same primary key gives no access to the VM."""
    from dcim.models import Device
    from ipam.models import VLAN, VLANGroup
    from virtualization.models import VirtualMachine

    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

    vm, group, _device = _vm_beside_a_device_with_its_pk("vlan-scope-vm")
    user = make_user_with_perms("vlan-scope-vm-user", [("view", Device), ("view", VLANGroup), ("view", VLAN)])
    body = {
        "object_type": "virtualmachine",
        "device_id": vm.pk,
        "vid": "100",
        "scope": f"group:{group.pk}",
        "choices": {"100": f"group:{group.pk}"},
        "server_key": SERVER_KEY,
    }

    client.force_login(user)
    ungranted = _json_post(client, route, body).status_code
    client.force_login(grant(user, "view", VirtualMachine, constraints={"name": "another"}))
    out_of_scope = _json_post(client, route, body).status_code

    # As for a Device: the verify needs the view permission of the model, and the save only the object.
    assert (ungranted, out_of_scope) == (403 if route == "verify_vlan_group" else 404, 404)


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["verify_vlan_group", "save_vlan_group_overrides"])
@pytest.mark.parametrize("object_type", [None, "", "rack", ["device"]])
def test_a_vlan_dialog_request_without_an_object_type_is_rejected(client, configure_librenms, route, object_type):
    """A number names a Device and a VM, so the request must say which one it means."""
    from netbox_librenms_plugin.tests.conftest import make_device, make_superuser

    device = seed_mapping(make_device("vlan-object-type"), SERVER_KEY, own=164)
    client.force_login(make_superuser("vlan-object-type-user"))
    body = {"object_type": object_type, "device_id": device.pk, "vid": "100", "scope": "global"}

    response = _json_post(client, route, {**body, "choices": {"100": "global"}, "server_key": SERVER_KEY})

    assert response.status_code == 400
    assert response.json()["message"] == "Invalid object type"
