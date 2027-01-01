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

        response = _json_post(client, "verify_vlan_group", {"device_id": device.pk, "vid": "110"})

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

        response = _json_post(client, "verify_vlan_group", {"vid": "110"})

        assert response.status_code == 400
        assert response.json() == {"status": "error", "message": "No device ID provided"}

    def test_missing_vid_is_rejected(self, client):
        """A payload with a device but no VID returns the VID error."""
        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser

        device = make_device("vlan-verify-no-vid")
        client.force_login(make_superuser("vlan-verify-no-vid-user"))

        response = _json_post(client, "verify_vlan_group", {"device_id": device.pk})

        assert response.status_code == 400
        assert response.json() == {"status": "error", "message": "No VID provided"}

    def test_non_numeric_vid_is_rejected(self, client):
        """A VID that is not an integer returns a structured 400 instead of raising."""
        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser

        device = make_device("vlan-verify-bad-vid")
        client.force_login(make_superuser("vlan-verify-bad-vid-user"))

        response = _json_post(client, "verify_vlan_group", {"device_id": device.pk, "vid": "not-a-vid"})

        assert response.status_code == 400
        assert response.json() == {"status": "error", "message": "Invalid VID"}


@pytest.mark.django_db
class TestSingleVlanGroupVerifyGlobalScope:
    """With no group selected only group-less VLANs count as available."""

    def test_a_grouped_vlan_is_missing_when_no_group_is_selected(self, client):
        """Without a VLAN group only global VLANs resolve, so a grouped VID reads as missing."""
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
            {"device_id": device.pk, "interface_name": "Ethernet1", "vid": "940", "vlan_type": "U"},
        )
        globally = _json_post(
            client,
            "verify_vlan_group",
            {"device_id": device.pk, "interface_name": "Ethernet1", "vid": "950", "vlan_type": "U"},
        )

        assert grouped.json()["is_missing"] is True
        assert grouped.json()["css_class"] == "text-danger"
        assert globally.json()["is_missing"] is False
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
                "device_id": device.pk,
                "interface_name": "Ethernet2",
                "vid": "930",
                "vlan_type": "T",
                "vlan_group_id": own_group.pk,
            },
        )
        other = _json_post(
            client,
            "verify_vlan_group",
            {
                "device_id": device.pk,
                "interface_name": "Ethernet2",
                "vid": "930",
                "vlan_type": "T",
                "vlan_group_id": other_group.pk,
            },
        )

        assert same_group.json()["is_missing"] is False
        assert same_group.json()["css_class"] == "text-success"
        assert other.json()["is_missing"] is False
        assert other.json()["css_class"] == "text-warning"
        assert ">930(T)</span>" in same_group.json()["formatted_vlans"]

    def test_a_tagged_vlan_outside_every_group_carries_the_missing_warning(self, client):
        """A tagged VID that exists in no visible VLAN renders the missing-VLAN warning icon."""
        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser

        device = make_device("vlan-verify-tagged-missing")
        _tagged_interface(device, "Ethernet3", [])
        client.force_login(make_superuser("vlan-verify-tagged-missing-user"))

        response = _json_post(
            client,
            "verify_vlan_group",
            {"device_id": device.pk, "interface_name": "Ethernet3", "vid": "931", "vlan_type": "T"},
        )

        body = response.json()
        assert body["is_missing"] is True
        assert body["css_class"] == "text-danger"
        assert "931(T)" in body["formatted_vlans"]
        assert "mdi-alert" in body["formatted_vlans"]

    def test_a_row_that_renders_no_vlan_falls_back_to_a_dash(self, client):
        """VID 0 renders nothing, so the cell degrades to the placeholder instead of an empty string."""
        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser

        device = make_device("vlan-verify-empty-cell")
        client.force_login(make_superuser("vlan-verify-empty-cell-user"))

        response = _json_post(
            client,
            "verify_vlan_group",
            {"device_id": device.pk, "interface_name": "Ethernet1", "vid": "0", "vlan_type": "U"},
        )

        assert response.status_code == 200
        assert response.json()["formatted_vlans"] == "\u2014"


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
            {"device_id": device.pk, "server_key": SERVER_KEY, "vid_group_map": {"940": "21"}},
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
            {"server_key": SERVER_KEY, "vid_group_map": {"941": "22"}},
        )

        assert response.status_code == 400
        assert response.json() == {"status": "error", "message": "No device ID provided"}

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
            {"device_id": member.pk, "server_key": SERVER_KEY, "vid_group_map": {"943": "24"}},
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
            {"device_id": device.pk, "server_key": SERVER_KEY, "vid_group_map": {"942": "23"}},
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
        "device_id": device.pk,
        "interface_name": hidden.name,
        "vid": "932",
        "vlan_type": "T",
        "vlan_group_id": group.pk,
    }

    hidden_response = _json_post(client, "verify_vlan_group", body)
    hidden.delete()
    absent_response = _json_post(client, "verify_vlan_group", body)

    # Both answers come from the interface lookup, not from an error that a missing input gives.
    assert (hidden_response.status_code, absent_response.status_code) == (200, 200)
    absent_answer = absent_response.json()
    assert (absent_answer["status"], absent_answer["css_class"], absent_answer["is_missing"]) == (
        "success",
        "text-danger",
        False,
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
            "device_id": device.pk,
            "interface_name": interface.name,
            "vid": "933",
            "vlan_type": "T",
            "vlan_group_id": group.pk,
        },
    )

    assert response.status_code == 200
    assert response.json()["css_class"] == "text-success"
