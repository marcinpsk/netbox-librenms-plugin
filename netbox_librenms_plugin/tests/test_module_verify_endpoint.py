"""
Row rebuild coverage for the verify endpoints in ``views/object_sync/devices.py``.

``SingleModuleVerifyView`` re-derives one module row from the cached inventory snapshot the
modules tab wrote, and ``SingleInterfaceVerifyView`` normalises a chassis member to its sync
device first. The primary home for both is ``test_verify_views.py``; these cases live in their
own file because higher branches of the PR stack grow that file's tail.
"""

import html
import json
import re

import pytest

from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.view_test_helpers import STACK_ROOT_INDEX, module_tab_forms, rendered_module_form


SERVER_KEY = "default"
LIBRENMS_ID = 42
INVENTORY = [
    {
        "entPhysicalIndex": 1,
        "entPhysicalName": "Bay 1",
        "entPhysicalDescr": "24 port line card",
        "entPhysicalModelName": "LC-24",
        "entPhysicalClass": "module",
        "entPhysicalContainedIn": 0,
        "entPhysicalSerialNum": "MOD-SERIAL-1",
    },
    {
        "entPhysicalIndex": 2,
        "entPhysicalName": "GigabitEthernet0/1",
        "entPhysicalDescr": "1000BASE-T port",
        "entPhysicalModelName": "GLC-T",
        "entPhysicalClass": "port",
        "entPhysicalContainedIn": 1,
        "entPhysicalSerialNum": "PORT-SERIAL-1",
    },
]


@pytest.fixture
def librenms_server(settings, monkeypatch):
    """Point the plugin at a loopback LibreNMS whose snapshots outlive one request."""
    from netbox_librenms_plugin.tests.conftest import configure_librenms_servers
    from netbox_librenms_plugin.tests.mock_librenms_server import librenms_mock_server

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    with librenms_mock_server() as server:
        configure_librenms_servers(
            settings,
            {
                SERVER_KEY: {
                    "librenms_url": server.url,
                    "api_token": "module-verify-token",
                    "cache_timeout": 300,
                    "verify_ssl": False,
                }
            },
        )
        yield server


def _register_inventory(server, inventory):
    """Register the three routes a modules-tab refresh reads; the inventory also reports the stack of two members."""
    from types import SimpleNamespace

    from netbox_librenms_plugin.tests.view_test_helpers import stack_inventory

    members = [SimpleNamespace(serial="", vc_position=position) for position in (1, 2)]
    server.inventory_response(LIBRENMS_ID, [*inventory, *stack_inventory([], members)])
    server.register(f"/api/v0/devices/{LIBRENMS_ID}/transceivers", {"status": "ok", "transceivers": []})
    server.register(f"/api/v0/devices/{LIBRENMS_ID}/ports", {"status": "ok", "ports": []})


def _refresh_modules(client, device):
    """Run the real modules-tab refresh so it writes the inventory snapshot to the cache."""
    from django.urls import reverse

    return client.post(
        reverse("plugins:netbox_librenms_plugin:device_module_sync", args=[device.pk]),
        {"server_key": SERVER_KEY},
        HTTP_HX_REQUEST="true",
    )


def _verify_module(client, refreshed, page, body):
    """POST the verify request that the member select of the asked row on the refreshed tab sends."""
    from django.urls import reverse

    (select,) = [
        attrs
        for attrs in module_tab_forms(refreshed.content.decode()).selects
        if attrs.get("data-module") == str(body["ent_physical_index"])
    ]
    return client.post(
        reverse("plugins:netbox_librenms_plugin:verify_module"),
        data=json.dumps({"page_device_id": page.pk, "verify_binding": select["data-verify-binding"], **body}),
        content_type="application/json",
    )


def _in_a_chassis(device):
    """Enroll *device* in a two-member Virtual Chassis, so its Modules table renders a member select per row."""
    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_virtual_chassis

    make_virtual_chassis(f"{device.name}-vc", device, make_device_with_module_bays(f"{device.name}-member", []))
    device.refresh_from_db()
    return device


def _carrier_with_optics(client, server, serials):
    """Render a chassis page whose carrier holds optics with *serials* and one optic with an identity serial."""
    from netbox_librenms_plugin.tests.conftest import (
        make_device_with_module_bays,
        make_module_type,
        make_superuser,
        make_virtual_chassis,
    )

    bays = ["Slot 1", "Slot 2", "Slot 3"]
    page = make_device_with_module_bays("module-verify-unattributed", bays, serial="CHASSIS-7")
    member = make_device_with_module_bays("module-verify-unattributed-member", bays)
    make_virtual_chassis("module-verify-unattributed-vc", page, member)
    page.refresh_from_db()
    seed_mapping(page, SERVER_KEY, own=LIBRENMS_ID, save=False)
    page.save()
    make_module_type("VERIFY-OPTIC")
    # Directly under the stack root, the carrier belongs to the open page device.
    carrier = {
        "entPhysicalIndex": 1,
        "entPhysicalName": "Carrier",
        "entPhysicalModelName": "VERIFY-CARRIER",
        "entPhysicalClass": "module",
        "entPhysicalContainedIn": STACK_ROOT_INDEX,
    }
    children = [
        {
            "entPhysicalIndex": number + 1,
            "entPhysicalName": f"Slot {number}",
            "entPhysicalModelName": "VERIFY-OPTIC",
            "entPhysicalClass": "module",
            "entPhysicalContainedIn": 1,
            "entPhysicalSerialNum": serial,
        }
        for number, serial in enumerate([*serials, "OPTIC-SN-0003"], start=1)
    ]
    _register_inventory(server, [carrier, *children])
    client.force_login(make_superuser("module-verify-unattributed-user"))
    refreshed = _refresh_modules(client, page)
    assert refreshed.status_code == 200
    return page, member, refreshed


@pytest.mark.django_db
class TestSingleModuleVerifyRow:
    """The verify endpoint rebuilds one row from the snapshot the modules tab cached."""

    def test_a_cached_inventory_row_is_rebuilt_and_formatted(self, client, librenms_server):
        """A refreshed snapshot yields the matched bay, module type and serial for the asked index."""
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type, make_superuser

        device = make_device_with_module_bays("module-verify-row", ["Bay 1"], serial="CHASSIS-1")
        seed_mapping(device, SERVER_KEY, own=LIBRENMS_ID, save=False)
        device.save()
        make_module_type("LC-24")
        _register_inventory(librenms_server, INVENTORY)
        client.force_login(make_superuser("module-verify-row-user"))

        refreshed = _refresh_modules(client, _in_a_chassis(device))
        assert refreshed.status_code == 200

        response = _verify_module(
            client,
            refreshed,
            device,
            {"device_id": device.pk, "ent_physical_index": 1, "server_key": SERVER_KEY},
        )

        body = response.json()
        assert response.status_code == 200
        assert body["status"] == "success"
        row = body["formatted_row"]
        assert row["name"] == "Bay 1"
        assert row["description"] == "24 port line card"
        assert "MOD-SERIAL-1" in row["serial"]
        assert "Bay 1" in row["module_bay"]
        assert "LC-24" in row["module_type"]
        assert "Matched" in row["status"]
        # The rebuilt row is the one the asked index selected, and it carries the write actions
        # the caller's real permissions allow.
        assert 'name="ent_index" value="1"' in row["actions"]
        assert 'name="inventory_binding" value="' in row["actions"]
        assert 'name="inventory_binding" value=""' not in row["actions"]
        assert "Install" in row["actions"]

    def test_a_row_depth_that_matches_nothing_falls_back_to_the_index_match(self, client, librenms_server):
        """A posted depth no row carries still resolves the row through the index-only fallback."""
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type, make_superuser

        device = make_device_with_module_bays("module-verify-depth", ["Bay 1"], serial="CHASSIS-2")
        seed_mapping(device, SERVER_KEY, own=LIBRENMS_ID, save=False)
        device.save()
        make_module_type("LC-24")
        _register_inventory(librenms_server, INVENTORY)
        client.force_login(make_superuser("module-verify-depth-user"))

        refreshed = _refresh_modules(client, _in_a_chassis(device))
        assert refreshed.status_code == 200

        response = _verify_module(
            client,
            refreshed,
            device,
            {"device_id": device.pk, "ent_physical_index": 1, "depth": 5, "server_key": SERVER_KEY},
        )

        body = response.json()
        assert response.status_code == 200
        assert body["status"] == "success"
        assert body["formatted_row"]["name"] == "Bay 1"
        assert "MOD-SERIAL-1" in body["formatted_row"]["serial"]

    def test_a_rule_broken_after_the_render_is_named_in_the_verify_answer(self, client, librenms_server):
        """A refresh may never evaluate the broken rule, so the verify answer itself must identify it."""
        from netbox_librenms_plugin.models import ModuleBayMapping
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type, make_superuser

        device = make_device_with_module_bays("module-verify-broken-rule", ["Bay 1"], serial="CHASSIS-6")
        seed_mapping(device, SERVER_KEY, own=LIBRENMS_ID, save=False)
        device.save()
        make_module_type("LC-24")
        _register_inventory(librenms_server, INVENTORY)
        client.force_login(make_superuser("module-verify-broken-rule-user"))
        refreshed = _refresh_modules(client, _in_a_chassis(device))
        assert refreshed.status_code == 200
        # bulk_create skips clean(), the way an import or old data stores a broken pattern.
        (mapping,) = ModuleBayMapping.objects.bulk_create(
            [ModuleBayMapping(librenms_name="(", librenms_class="", netbox_bay_name="Bay 1", is_regex=True)]
        )

        response = _verify_module(
            client,
            refreshed,
            device,
            {"device_id": device.pk, "ent_physical_index": 1, "server_key": SERVER_KEY},
        )

        assert response.status_code == 409
        from netbox_librenms_plugin.models import RuleConfigurationError

        assert response.json() == {"status": "error", "message": str(RuleConfigurationError(mapping, "librenms_name"))}
        assert "Traceback" not in response.json()["message"]
        assert "unterminated subpattern" not in response.json()["message"]

    def test_a_broken_rule_without_a_snapshot_is_named_in_the_verify_answer(self, client, librenms_server):
        """Without a snapshot, the verify answer still names the broken rule."""
        from django.core.cache import cache

        from netbox_librenms_plugin.models import ModuleBayMapping, RuleConfigurationError
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type, make_superuser
        from netbox_librenms_plugin.views.mixins import CacheMixin

        device = make_device_with_module_bays("module-verify-no-snapshot", ["Bay 1"], serial="CHASSIS-7")
        seed_mapping(device, SERVER_KEY, own=LIBRENMS_ID, save=False)
        device.save()
        make_module_type("LC-24")
        _register_inventory(librenms_server, INVENTORY)
        client.force_login(make_superuser("module-verify-no-snapshot-user"))
        refreshed = _refresh_modules(client, _in_a_chassis(device))
        assert refreshed.status_code == 200
        # bulk_create skips clean(), the way an import or old data stores a broken pattern.
        (mapping,) = ModuleBayMapping.objects.bulk_create(
            [ModuleBayMapping(librenms_name="(", librenms_class="", netbox_bay_name="Bay 1", is_regex=True)]
        )
        # The snapshot expires, as its cache timeout makes it.
        cache.delete(CacheMixin().get_cache_key(device, "inventory", SERVER_KEY))

        response = _verify_module(
            client,
            refreshed,
            device,
            {"device_id": device.pk, "ent_physical_index": 1, "server_key": SERVER_KEY},
        )

        assert response.status_code == 409
        assert response.json() == {"status": "error", "message": str(RuleConfigurationError(mapping, "librenms_name"))}

    def test_a_verified_row_uses_the_same_carrier_rules_as_the_modules_table(self, client, librenms_server):
        """The verify adapter must preserve the production table builder's carrier-rule state."""
        from dcim.models import ModuleType

        from netbox_librenms_plugin.models import CarrierAutoInstallRule
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_superuser

        device = make_device_with_module_bays("module-verify-carrier", ["Carrier Bay"])
        seed_mapping(device, SERVER_KEY, own=LIBRENMS_ID, save=False)
        device.save()
        carrier_type = ModuleType.objects.create(
            manufacturer=device.device_type.manufacturer,
            model="Verify Carrier",
        )
        CarrierAutoInstallRule.objects.create(
            manufacturer=device.device_type.manufacturer,
            device_type_pattern=device.device_type.model,
            librenms_child_class="powerSupply",
            librenms_child_name_pattern="Orphan Power Unit",
            netbox_bay_name_pattern="Carrier Bay",
            carrier_module_type=carrier_type,
        )
        inventory = [
            {
                "entPhysicalIndex": 3,
                "entPhysicalName": "Orphan Power Unit",
                "entPhysicalModelName": "UNMAPPED-POWER",
                "entPhysicalClass": "powerSupply",
                "entPhysicalContainedIn": 0,
                "entPhysicalSerialNum": "POWER-SERIAL-1",
            }
        ]
        _register_inventory(librenms_server, inventory)
        client.force_login(make_superuser("module-verify-carrier-user"))

        refreshed = _refresh_modules(client, _in_a_chassis(device))
        assert refreshed.status_code == 200

        response = _verify_module(
            client,
            refreshed,
            device,
            {"device_id": device.pk, "ent_physical_index": 3, "server_key": SERVER_KEY},
        )

        assert response.status_code == 200
        actions = response.json()["formatted_row"]["actions"]
        assert 'data-action="install-carrier"' in actions
        assert "Install Verify Carrier into 'Carrier Bay'" in html.unescape(actions)

    def test_a_manual_chassis_member_selection_overrides_inventory_position(self, client, librenms_server):
        """Row verification must bind actions to the member selected in the row dropdown."""
        from dcim.models import VirtualChassis

        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type, make_superuser

        first = make_device_with_module_bays("module-verify-vc-first", ["Bay 1"], serial="VERIFY-VC-FIRST")
        selected = make_device_with_module_bays("module-verify-vc-selected", ["Bay 1"], serial="VERIFY-VC-SELECTED")
        chassis = VirtualChassis.objects.create(name="module-verify-vc", master=first)
        for position, member in ((1, first), (2, selected)):
            member.virtual_chassis = chassis
            member.vc_position = position
            member.save(update_fields=["virtual_chassis", "vc_position"])
        seed_mapping(first, SERVER_KEY, own=LIBRENMS_ID, save=False)
        first.save()
        make_module_type("LC-24")
        inventory = [{**INVENTORY[0], "entPhysicalParentRelPos": 1}]
        _register_inventory(librenms_server, inventory)
        client.force_login(make_superuser("module-verify-vc-user"))

        refreshed = _refresh_modules(client, first)
        assert refreshed.status_code == 200

        response = _verify_module(
            client,
            refreshed,
            first,
            {"device_id": selected.pk, "ent_physical_index": 1, "server_key": SERVER_KEY},
        )

        assert response.status_code == 200
        actions = response.json()["formatted_row"]["actions"]
        assert f'name="selected_device_id" value="{selected.pk}"' in actions

    def test_a_verify_and_its_install_accept_a_member_that_the_user_may_only_change(self, client, librenms_server):
        """The member select offers a change-only member, so the verify of that selection reads it too."""
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType, VirtualChassis

        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        first = make_device_with_module_bays("module-verify-change-first", ["Bay 1"], serial="VERIFY-CH-FIRST")
        selected = make_device_with_module_bays("module-verify-change-other", ["Bay 1"], serial="VERIFY-CH-OTHER")
        chassis = VirtualChassis.objects.create(name="module-verify-change", master=first)
        for position, member in ((1, first), (2, selected)):
            member.virtual_chassis = chassis
            member.vc_position = position
            member.save(update_fields=["virtual_chassis", "vc_position"])
        seed_mapping(first, SERVER_KEY, own=LIBRENMS_ID, save=False)
        first.save()
        make_module_type("LC-24")
        _register_inventory(librenms_server, [{**INVENTORY[0], "entPhysicalParentRelPos": 1}])
        user = make_user_with_perms("module-verify-change-user", [("view", Module), ("view", ModuleBay)])
        user = grant(user, "view", ModuleType)
        user = grant(user, "view", Device, constraints={"pk": first.pk})
        for action, model in (("add", Module), ("add", Interface), ("change", Interface), ("delete", Interface)):
            user = grant(user, action, model)
        client.force_login(grant(user, "change", Device, constraints={"pk__in": [first.pk, selected.pk]}))

        refreshed = _refresh_modules(client, first)
        assert refreshed.status_code == 200
        response = _verify_module(
            client,
            refreshed,
            first,
            {"device_id": selected.pk, "ent_physical_index": 1, "server_key": SERVER_KEY},
        )

        assert response.status_code == 200, response.content.decode()
        # The offered control installs on that member.
        url, fields = rendered_module_form(response.json()["formatted_row"]["actions"], "install-module", 1)
        assert fields["selected_device_id"] == str(selected.pk)
        assert client.post(url, fields).status_code == 302
        assert list(Module.objects.values_list("device", "module_bay__name")) == [(selected.pk, "Bay 1")]

    def test_a_carrier_verify_keeps_the_branch_offer_of_a_daughter_whose_bay_exists(self, client, librenms_server):
        """The user may not view the type of the installed carrier, which only holds the bay of the daughter."""
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType

        from netbox_librenms_plugin.tests.conftest import (
            install_module,
            make_device_with_module_bays,
            make_module_type,
            make_virtual_chassis,
        )
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        page = make_device_with_module_bays("module-verify-held-bay", ["Bay 1"], serial="CHASSIS-21")
        make_virtual_chassis("module-verify-held-bay-vc", page, make_device_with_module_bays("held-bay-member", []))
        page.refresh_from_db()
        seed_mapping(page, SERVER_KEY, own=LIBRENMS_ID)
        install_module(page, "Bay 1", "HELD-BAY-CARRIER", serial="HELD-CARRIER-SN-1", child_bays=["Sub Bay 1"])
        daughter = make_module_type("HELD-BAY-DAUGHTER")
        row = {"entPhysicalClass": "module", "entPhysicalDescr": ""}
        carrier = {"entPhysicalIndex": 1, "entPhysicalName": "Bay 1", "entPhysicalModelName": "HELD-BAY-CARRIER"}
        card = {"entPhysicalIndex": 2, "entPhysicalName": "Sub Bay 1", "entPhysicalModelName": daughter.model}
        _register_inventory(
            librenms_server,
            [
                {
                    **row,
                    **carrier,
                    "entPhysicalContainedIn": STACK_ROOT_INDEX,
                    "entPhysicalSerialNum": "HELD-CARRIER-SN-1",
                },
                {**row, **card, "entPhysicalContainedIn": 1, "entPhysicalSerialNum": "HELD-DAUGHTER-SN-1"},
            ],
        )
        user = make_user_with_perms("module-verify-held-bay-user", [("view", Module), ("view", ModuleBay)])
        user = grant(user, "view", ModuleType, constraints={"pk": daughter.pk})
        for action, model in (("view", Device), ("change", Device), ("add", Module)):
            user = grant(user, action, model)
        for action in ("add", "change", "delete"):
            user = grant(user, action, Interface)
        client.force_login(user)
        refreshed = _refresh_modules(client, page)
        rendered_module_form(refreshed.content.decode(), "install-branch", 1)

        response = _verify_module(
            client, refreshed, page, {"device_id": page.pk, "ent_physical_index": 1, "server_key": SERVER_KEY}
        )

        assert response.status_code == 200
        url, fields = rendered_module_form(response.json()["formatted_row"]["actions"], "install-branch", 1)
        client.post(url, fields)
        assert Module.objects.get(module_type=daughter).module_bay.name == "Sub Bay 1"

    @pytest.mark.parametrize(
        ("serials", "installed"),
        [(("12", "34"), {"Slot 3"}), (("OPTIC-SN-0001", "OPTIC-SN-0002"), {"Slot 1", "Slot 2", "Slot 3"})],
        ids=["short-serials", "identity-serials"],
    )
    def test_a_carrier_verify_pins_no_unattributed_child_to_the_member(
        self, client, librenms_server, serials, installed
    ):
        """A child whose serial has no identity installs only after its own member pick, not after its carrier's."""
        from dcim.models import Module

        page, member, refreshed = _carrier_with_optics(client, librenms_server, serials)

        response = _verify_module(
            client,
            refreshed,
            page,
            {"device_id": member.pk, "ent_physical_index": 1, "server_key": SERVER_KEY},
        )

        assert response.status_code == 200
        url, fields = rendered_module_form(response.json()["formatted_row"]["actions"], "install-branch", 1)
        assert fields["selected_device_id"] == str(member.pk)
        assert client.post(url, fields).status_code == 302
        assert set(Module.objects.filter(device=member).values_list("module_bay__name", flat=True)) == installed
        assert not Module.objects.filter(device=page).exists()

    @pytest.mark.parametrize(
        ("serials", "placeholders"),
        [(("12", "34"), [" selected"]), (("OPTIC-SN-0001", "OPTIC-SN-0002"), [])],
        ids=["short-serials", "identity-serials"],
    )
    def test_an_unattributed_row_offers_one_member_placeholder(self, client, librenms_server, serials, placeholders):
        """A row that no member reported selects the one placeholder; an attributed row offers none."""
        _page, _member, refreshed = _carrier_with_optics(client, librenms_server, serials)

        (select,) = re.findall(
            r'<select[^>]*id="device_selection_2"[^>]*>(.*?)</select>', refreshed.content.decode(), re.S
        )
        assert re.findall(r'<option value=""([^>]*)>', select) == placeholders

    @pytest.mark.parametrize(
        ("serial", "fix_model"), [("12", False), ("DAUGHTER-SN-0001", True)], ids=["short-serial", "identity-serial"]
    )
    def test_a_carrier_verify_offers_no_fix_model_from_an_unattributed_daughter(
        self, client, librenms_server, serial, fix_model
    ):
        """The verify of a carrier does not sign its unattributed daughter, so that daughter gives no Fix Model."""
        from netbox_librenms_plugin.tests.conftest import (
            install_module,
            make_device_with_module_bays,
            make_module_type,
            make_superuser,
            make_virtual_chassis,
        )

        page = make_device_with_module_bays("module-verify-fix-model", ["Slot 1"], serial="CHASSIS-8")
        member = make_device_with_module_bays("module-verify-fix-model-member", ["Slot 1"])
        make_virtual_chassis("module-verify-fix-model-vc", page, member)
        page.refresh_from_db()
        seed_mapping(page, SERVER_KEY, own=LIBRENMS_ID, save=False)
        page.save()
        # The carrier's module type has no bay templates, so its daughter has no bay on the member.
        install_module(member, "Slot 1", "VERIFY-BAYLESS-CARRIER", serial="CARRIER-SN-0001")
        make_module_type("VERIFY-DAUGHTER")
        # Directly under the stack root, the carrier belongs to the open page device.
        inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "Slot 1",
                "entPhysicalModelName": "VERIFY-BAYLESS-CARRIER",
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": STACK_ROOT_INDEX,
                "entPhysicalSerialNum": "CARRIER-SN-0001",
            },
            {
                "entPhysicalIndex": 2,
                "entPhysicalName": "Daughter Bay 1",
                "entPhysicalModelName": "VERIFY-DAUGHTER",
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": 1,
                "entPhysicalSerialNum": serial,
            },
        ]
        _register_inventory(librenms_server, inventory)
        client.force_login(make_superuser("module-verify-fix-model-user"))
        refreshed = _refresh_modules(client, page)
        assert refreshed.status_code == 200

        response = _verify_module(
            client,
            refreshed,
            page,
            {"device_id": member.pk, "ent_physical_index": 1, "server_key": SERVER_KEY},
        )

        assert response.status_code == 200
        assert ('data-action="fix-model"' in response.json()["formatted_row"]["status"]) is fix_model

    @pytest.mark.parametrize("signed_first", [True, False], ids=["signed-first", "unattributed-first"])
    def test_a_carrier_verify_takes_fix_model_from_its_signed_daughter(self, client, librenms_server, signed_first):
        """The daughters' inventory order does not change the Fix Model that a carrier verify offers."""
        from netbox_librenms_plugin.tests.conftest import (
            install_module,
            make_device_with_module_bays,
            make_module_type,
            make_superuser,
            make_virtual_chassis,
        )

        page = make_device_with_module_bays("module-verify-fix-order", ["Slot 1"], serial="CHASSIS-9")
        member = make_device_with_module_bays("module-verify-fix-order-member", ["Slot 1"])
        make_virtual_chassis("module-verify-fix-order-vc", page, member)
        page.refresh_from_db()
        seed_mapping(page, SERVER_KEY, own=LIBRENMS_ID, save=False)
        page.save()
        install_module(member, "Slot 1", "VERIFY-ORDER-CARRIER", serial="CARRIER-SN-0002")
        make_module_type("VERIFY-ORDER-DAUGHTER")
        daughters = [("Signed Daughter", "DAUGHTER-SN-0002"), ("Short Daughter", "12")]
        if not signed_first:
            daughters.reverse()
        inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "Slot 1",
                "entPhysicalModelName": "VERIFY-ORDER-CARRIER",
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": STACK_ROOT_INDEX,
                "entPhysicalSerialNum": "CARRIER-SN-0002",
            },
            *(
                {
                    "entPhysicalIndex": index,
                    "entPhysicalName": name,
                    "entPhysicalModelName": "VERIFY-ORDER-DAUGHTER",
                    "entPhysicalClass": "module",
                    "entPhysicalContainedIn": 1,
                    "entPhysicalSerialNum": serial,
                }
                for index, (name, serial) in enumerate(daughters, start=2)
            ),
        ]
        _register_inventory(librenms_server, inventory)
        client.force_login(make_superuser("module-verify-fix-order-user"))
        refreshed = _refresh_modules(client, page)
        assert refreshed.status_code == 200

        response = _verify_module(
            client,
            refreshed,
            page,
            {"device_id": member.pk, "ent_physical_index": 1, "server_key": SERVER_KEY},
        )

        assert response.status_code == 200
        status = response.json()["formatted_row"]["status"]
        assert 'data-action="fix-model"' in status
        assert "suggested_name=Signed+Daughter" in status

    def test_a_carrier_verify_takes_no_fix_model_from_the_optic_of_an_unattributed_adapter(
        self, client, librenms_server
    ):
        """The optic sits in the adapter, not in the carrier, so it gives the carrier's type no bay template."""
        from dcim.models import ModuleBayTemplate

        from netbox_librenms_plugin.tests.conftest import (
            install_module,
            make_device_with_module_bays,
            make_module_type,
            make_superuser,
            make_virtual_chassis,
        )

        page = make_device_with_module_bays("module-verify-fix-nested", ["Slot 1"], serial="CHASSIS-10")
        member = make_device_with_module_bays("module-verify-fix-nested-member", ["Slot 1"], serial="MEMBER-SN-0010")
        make_virtual_chassis("module-verify-fix-nested-vc", page, member)
        page.refresh_from_db()
        seed_mapping(page, SERVER_KEY, own=LIBRENMS_ID, save=False)
        page.save()
        carrier = install_module(member, "Slot 1", "VERIFY-NESTED-CARRIER", serial="CARRIER-SN-0003")
        make_module_type("VERIFY-NESTED-ADAPTER")
        make_module_type("VERIFY-NESTED-OPTIC")
        rows = [
            ("Slot 1", "VERIFY-NESTED-CARRIER", STACK_ROOT_INDEX, "CARRIER-SN-0003"),
            # The adapter's "12" names no member, so the verify grant of the carrier omits it.
            ("Adapter", "VERIFY-NESTED-ADAPTER", 1, "12"),
            # The optic's own serial names the member, so the grant signs it.
            ("Optic Port", "VERIFY-NESTED-OPTIC", 2, "MEMBER-SN-0010"),
        ]
        inventory = [
            {
                "entPhysicalIndex": index,
                "entPhysicalName": name,
                "entPhysicalModelName": model,
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": parent,
                "entPhysicalSerialNum": serial,
            }
            for index, (name, model, parent, serial) in enumerate(rows, start=1)
        ]
        _register_inventory(librenms_server, inventory)
        client.force_login(make_superuser("module-verify-fix-nested-user"))
        refreshed = _refresh_modules(client, page)
        assert refreshed.status_code == 200

        response = _verify_module(
            client,
            refreshed,
            page,
            {"device_id": member.pk, "ent_physical_index": 1, "server_key": SERVER_KEY},
        )

        assert response.status_code == 200
        status = response.json()["formatted_row"]["status"]
        for url in re.findall(r'data-action="fix-model"[^>]*?hx-get="([^"]*)"', status):
            (form,) = module_tab_forms(client.get(html.unescape(url)).content.decode()).forms
            client.post(form["action"], form["fields"])
        assert not ModuleBayTemplate.objects.filter(module_type=carrier.module_type).exists()
        assert 'data-action="fix-model"' not in status

    def test_a_carrier_verify_takes_fix_model_from_the_optic_of_its_integrated_row(self, client, librenms_server):
        """The Integrated row is part of the carrier, so the optic below it sits in a bay of the carrier's type."""
        from dcim.models import ModuleBayTemplate

        from netbox_librenms_plugin.tests.conftest import (
            install_module,
            make_device_with_module_bays,
            make_module_type,
            make_superuser,
            make_virtual_chassis,
        )

        page = make_device_with_module_bays("module-verify-fix-integrated", ["Slot 1"], serial="CHASSIS-11")
        member = make_device_with_module_bays(
            "module-verify-fix-integrated-member", ["Slot 1"], serial="MEMBER-SN-0011"
        )
        make_virtual_chassis("module-verify-fix-integrated-vc", page, member)
        page.refresh_from_db()
        seed_mapping(page, SERVER_KEY, own=LIBRENMS_ID, save=False)
        page.save()
        carrier = install_module(member, "Slot 1", "VERIFY-INTEGRATED-CARRIER", serial="CARRIER-SN-0004")
        make_module_type("VERIFY-INTEGRATED-OPTIC")
        rows = [
            ("Slot 1", "VERIFY-INTEGRATED-CARRIER", STACK_ROOT_INDEX, "CARRIER-SN-0004"),
            # LibreNMS reports the carrier twice, so the second row is Integrated in the first.
            ("Carrier Card", "VERIFY-INTEGRATED-CARRIER", 1, "CARRIER-SN-0004"),
            ("Optic Port", "VERIFY-INTEGRATED-OPTIC", 2, "MEMBER-SN-0011"),
        ]
        inventory = [
            {
                "entPhysicalIndex": index,
                "entPhysicalName": name,
                "entPhysicalModelName": model,
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": parent,
                "entPhysicalSerialNum": serial,
            }
            for index, (name, model, parent, serial) in enumerate(rows, start=1)
        ]
        _register_inventory(librenms_server, inventory)
        client.force_login(make_superuser("module-verify-fix-integrated-user"))
        refreshed = _refresh_modules(client, page)
        assert refreshed.status_code == 200

        response = _verify_module(
            client,
            refreshed,
            page,
            {"device_id": member.pk, "ent_physical_index": 1, "server_key": SERVER_KEY},
        )

        assert response.status_code == 200
        status = response.json()["formatted_row"]["status"]
        (url,) = re.findall(r'data-action="fix-model"[^>]*?hx-get="([^"]*)"', status)
        (form,) = module_tab_forms(client.get(html.unescape(url)).content.decode()).forms
        client.post(form["action"], form["fields"])
        assert list(
            ModuleBayTemplate.objects.filter(module_type=carrier.module_type).values_list("name", flat=True)
        ) == ["Optic Port"]

    @pytest.mark.parametrize("in_container", [False, True])
    def test_a_carrier_verify_offers_the_class_bay_of_a_nameless_daughter_only_where_it_matches(
        self, client, librenms_server, in_container
    ):
        """A nameless fan gets the class bay name only when the next Verify places the fan in that bay."""
        from dcim.models import ModuleBay, ModuleBayTemplate

        from netbox_librenms_plugin.tests.conftest import (
            install_module,
            make_device_with_module_bays,
            make_module_type,
            make_superuser,
            make_virtual_chassis,
        )

        tag = f"module-verify-fix-fan-{int(in_container)}"
        page = make_device_with_module_bays(tag, ["Slot 1"], serial=f"CHASSIS-13-{int(in_container)}")
        member_serial = f"MEMBER-SN-0013-{int(in_container)}"
        member = make_device_with_module_bays(f"{tag}-member", ["Slot 1"], serial=member_serial)
        make_virtual_chassis(f"{tag}-vc", page, member)
        page.refresh_from_db()
        seed_mapping(page, SERVER_KEY, own=LIBRENMS_ID, save=False)
        page.save()
        carrier = install_module(member, "Slot 1", "VERIFY-FAN-CARRIER", serial=f"CARRIER-SN-0006-{int(in_container)}")
        make_module_type("VERIFY-FAN")
        # A modelless container gives the fan a position below the carrier; without it the fan has no position.
        rows = [
            ("Slot 1", "VERIFY-FAN-CARRIER", "module", STACK_ROOT_INDEX, f"CARRIER-SN-0006-{int(in_container)}"),
            ("", "", "container", 1, ""),
            # The fan has no name; its own serial names the member, so the grant signs it.
            ("", "VERIFY-FAN", "fan", 2 if in_container else 1, member_serial),
        ]
        inventory = [
            {
                "entPhysicalIndex": index,
                "entPhysicalName": name,
                "entPhysicalModelName": model,
                "entPhysicalClass": phys_class,
                "entPhysicalContainedIn": parent,
                "entPhysicalSerialNum": serial,
            }
            for index, (name, model, phys_class, parent, serial) in enumerate(rows, start=1)
        ]
        _register_inventory(librenms_server, inventory)
        client.force_login(make_superuser(f"{tag}-user"))
        refreshed = _refresh_modules(client, page)
        assert refreshed.status_code == 200

        response = _verify_module(
            client,
            refreshed,
            page,
            {"device_id": member.pk, "ent_physical_index": 1, "server_key": SERVER_KEY},
        )

        assert response.status_code == 200
        status = response.json()["formatted_row"]["status"]
        urls = re.findall(r'data-action="fix-model"[^>]*?hx-get="([^"]*)"', status)
        assert len(urls) == int(in_container)
        for url in urls:
            (form,) = module_tab_forms(client.get(html.unescape(url)).content.decode()).forms
            client.post(form["action"], form["fields"])
        bays = list(ModuleBayTemplate.objects.filter(module_type=carrier.module_type).values_list("name", flat=True))
        assert bays == (["Fan Tray 1"] if in_container else [])
        if in_container:
            fan = _verify_module(
                client,
                _refresh_modules(client, page),
                page,
                {"device_id": member.pk, "ent_physical_index": 3, "server_key": SERVER_KEY},
            )
            assert fan.status_code == 200
            new_bay = ModuleBay.objects.get(module=carrier, name="Fan Tray 1")
            assert new_bay.get_absolute_url() in fan.json()["formatted_row"]["module_bay"]

    def test_a_fix_model_mapping_from_another_member_s_carrier_takes_that_member_s_manufacturer(
        self, client, librenms_server
    ):
        """The bay matcher reads mappings by the row member's manufacturer, so Fix Model saves the mapping under it."""
        from dcim.models import ModuleBay

        from netbox_librenms_plugin.models import ModuleBayMapping
        from netbox_librenms_plugin.tests.conftest import install_module, make_module_type, make_superuser
        from netbox_librenms_plugin.tests.test_modules_view import _make_mixed_manufacturer_chassis

        page, member, member_manufacturer = _make_mixed_manufacturer_chassis("fix-model-vendor")
        seed_mapping(page, SERVER_KEY, own=LIBRENMS_ID, save=False)
        page.save()
        carrier = install_module(member, "Carrier Bay", "FIX-VENDOR-CARRIER", serial="FIX-VENDOR-CARRIER-SN")
        make_module_type("FIX-VENDOR-DAUGHTER")
        rows = [
            ("Carrier Bay", "FIX-VENDOR-CARRIER", STACK_ROOT_INDEX, "FIX-VENDOR-CARRIER-SN"),
            # The daughter's own serial names the member, so the grant signs it.
            ("Daughter 1", "FIX-VENDOR-DAUGHTER", 1, member.serial),
        ]
        inventory = [
            {
                "entPhysicalIndex": index,
                "entPhysicalName": name,
                "entPhysicalModelName": model,
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": parent,
                "entPhysicalSerialNum": serial,
            }
            for index, (name, model, parent, serial) in enumerate(rows, start=1)
        ]
        _register_inventory(librenms_server, inventory)
        client.force_login(make_superuser("fix-model-vendor-user"))
        refreshed = _refresh_modules(client, page)
        assert refreshed.status_code == 200
        response = _verify_module(
            client,
            refreshed,
            page,
            {"device_id": member.pk, "ent_physical_index": 1, "server_key": SERVER_KEY},
        )
        assert response.status_code == 200
        (url,) = re.findall(
            r'data-action="fix-model"[^>]*?hx-get="([^"]*)"', response.json()["formatted_row"]["status"]
        )
        (form,) = module_tab_forms(client.get(html.unescape(url)).content.decode()).forms

        # The user names the bay as NetBox does and asks for the mapping from the LibreNMS name.
        fields = {**form["fields"], "name": "Daughter Slot 1", "also_create_mapping": "1", "mapping_kind": "exact"}
        client.post(form["action"], fields)

        assert ModuleBayMapping.objects.get(librenms_name="Daughter 1").manufacturer == member_manufacturer
        daughter = _verify_module(
            client,
            _refresh_modules(client, page),
            page,
            {"device_id": member.pk, "ent_physical_index": 2, "server_key": SERVER_KEY},
        )
        assert daughter.status_code == 200
        new_bay = ModuleBay.objects.get(module=carrier, name="Daughter Slot 1")
        assert new_bay.get_absolute_url() in daughter.json()["formatted_row"]["module_bay"]

    @pytest.mark.parametrize("token", ["forged", "other-page"])
    def test_the_bay_template_modal_refuses_a_row_device_signed_for_another_page(self, client, token):
        """The modal reads the mapping manufacturer only from a row device that the page itself signed."""
        from django.urls import reverse

        from netbox_librenms_plugin.module_grants import ROW_DEVICE_FIELD, sign_row_device
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_superuser

        page = make_device_with_module_bays("bay-template-row-device", [])
        other = make_device_with_module_bays("bay-template-row-device-other", [])
        signed = sign_row_device(other.pk, other.pk) if token == "other-page" else token
        client.force_login(make_superuser("bay-template-row-device-user"))

        response = client.get(
            reverse("plugins:netbox_librenms_plugin:add_bay_template", args=[page.pk]),
            {
                "target_kind": "device_type",
                "target_pk": page.device_type.pk,
                ROW_DEVICE_FIELD: signed,
            },
        )

        assert response.status_code == 400

    @pytest.mark.parametrize("manufacturer_grant", [None, "view", "change"])
    def test_the_bay_template_modal_names_the_manufacturer_only_to_a_user_who_may_see_it(
        self, client, manufacturer_grant
    ):
        """A view or a change grant shows the mapping manufacturer; without one, the modal names no manufacturer."""
        from dcim.models import Device, DeviceType, Manufacturer, ModuleBay, ModuleBayTemplate
        from django.urls import reverse

        from netbox_librenms_plugin.models import ModuleBayMapping
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        page = make_device_with_module_bays(f"bay-template-vendor-{manufacturer_grant}", [])
        manufacturer = page.device_type.manufacturer
        user = make_user_with_perms(
            f"bay-template-vendor-{manufacturer_grant}-user",
            [
                ("view", Device),
                ("view", DeviceType),
                ("add", ModuleBayTemplate),
                ("add", ModuleBay),
                ("add", ModuleBayMapping),
            ],
        )
        if manufacturer_grant:
            user = grant(user, manufacturer_grant, Manufacturer)
        client.force_login(user)

        response = client.get(
            reverse("plugins:netbox_librenms_plugin:add_bay_template", args=[page.pk]),
            {"target_kind": "device_type", "target_pk": page.device_type.pk, "librenms_name": "Daughter 9"},
        )

        assert response.status_code == 200
        assert (manufacturer.name in response.content.decode()) is (manufacturer_grant is not None)

    @pytest.mark.parametrize("manufacturer_grant", [None, "view"])
    def test_the_map_existing_modal_names_the_manufacturer_only_to_a_user_who_may_see_it(
        self, client, manufacturer_grant
    ):
        from dcim.models import Device, Manufacturer, ModuleBay
        from django.urls import reverse

        from netbox_librenms_plugin.models import ModuleBayMapping
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        page = make_device_with_module_bays(f"bay-map-vendor-{manufacturer_grant}", ["RE0"])
        user = make_user_with_perms(
            f"bay-map-vendor-{manufacturer_grant}-user",
            [("view", Device), ("view", ModuleBay), ("add", ModuleBayMapping)],
        )
        if manufacturer_grant:
            user = grant(user, manufacturer_grant, Manufacturer)
        client.force_login(user)

        response = client.get(
            reverse("plugins:netbox_librenms_plugin:add_bay_template", args=[page.pk]),
            # The kind step of the chosen bay states the manufacturer scope of the mapping.
            {
                "mode": "map_existing",
                "librenms_name": "Routing Engine 0",
                "librenms_class": "other",
                "step": "kind",
                "name": "RE0",
            },
        )

        assert response.status_code == 200
        name = page.device_type.manufacturer.name
        assert (name in response.content.decode()) is (manufacturer_grant is not None)

    @pytest.mark.parametrize("manufacturer_grant", [None, "change"])
    def test_the_bay_template_message_names_the_manufacturer_only_to_a_user_who_may_see_it(
        self, client, manufacturer_grant
    ):
        from dcim.models import Device, DeviceType, Manufacturer, ModuleBay, ModuleBayTemplate
        from django.contrib.messages import get_messages
        from django.urls import reverse

        from netbox_librenms_plugin.models import ModuleBayMapping
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        page = make_device_with_module_bays(f"bay-post-vendor-{manufacturer_grant}", [])
        user = make_user_with_perms(
            f"bay-post-vendor-{manufacturer_grant}-user",
            [
                ("view", Device),
                ("view", DeviceType),
                ("add", ModuleBayTemplate),
                ("add", ModuleBay),
                ("add", ModuleBayMapping),
            ],
        )
        if manufacturer_grant:
            user = grant(user, manufacturer_grant, Manufacturer)
        client.force_login(user)

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:add_bay_template", args=[page.pk]),
            {
                "target_kind": "device_type",
                "target_pk": str(page.device_type.pk),
                "name": "Fan Tray 0",
                "librenms_name": "0/FT0",
                "librenms_class": "fan",
                "also_create_mapping": "1",
                "mapping_kind": "exact",
            },
        )

        text = " ".join(str(message) for message in get_messages(response.wsgi_request))
        assert ModuleBayMapping.objects.filter(librenms_name="0/FT0").exists(), text
        assert (page.device_type.manufacturer.name in text) is (manufacturer_grant is not None)

    def test_a_carrier_of_another_type_takes_no_fix_model_from_its_daughter(self, client, librenms_server):
        """LibreNMS reports a carrier of another type, so its daughter's bay does not belong to the installed type."""
        from dcim.models import ModuleBayTemplate

        from netbox_librenms_plugin.tests.conftest import (
            install_module,
            make_device_with_module_bays,
            make_module_type,
            make_superuser,
            make_virtual_chassis,
        )

        page = make_device_with_module_bays("module-verify-fix-mismatch", ["Slot 1"], serial="CHASSIS-12")
        member = make_device_with_module_bays("module-verify-fix-mismatch-member", ["Slot 1"], serial="MEMBER-SN-0012")
        make_virtual_chassis("module-verify-fix-mismatch-vc", page, member)
        page.refresh_from_db()
        seed_mapping(page, SERVER_KEY, own=LIBRENMS_ID, save=False)
        page.save()
        carrier = install_module(member, "Slot 1", "VERIFY-MISMATCH-INSTALLED", serial="CARRIER-SN-0005")
        make_module_type("VERIFY-MISMATCH-REPORTED")
        make_module_type("VERIFY-MISMATCH-DAUGHTER")
        rows = [
            ("Slot 1", "VERIFY-MISMATCH-REPORTED", STACK_ROOT_INDEX, "CARRIER-SN-0005"),
            # The daughter's own serial names the member, so the grant signs it.
            ("Daughter Bay", "VERIFY-MISMATCH-DAUGHTER", 1, "MEMBER-SN-0012"),
        ]
        inventory = [
            {
                "entPhysicalIndex": index,
                "entPhysicalName": name,
                "entPhysicalModelName": model,
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": parent,
                "entPhysicalSerialNum": serial,
            }
            for index, (name, model, parent, serial) in enumerate(rows, start=1)
        ]
        _register_inventory(librenms_server, inventory)
        client.force_login(make_superuser("module-verify-fix-mismatch-user"))
        refreshed = _refresh_modules(client, page)
        assert refreshed.status_code == 200

        response = _verify_module(
            client,
            refreshed,
            page,
            {"device_id": member.pk, "ent_physical_index": 1, "server_key": SERVER_KEY},
        )

        assert response.status_code == 200
        status = response.json()["formatted_row"]["status"]
        for url in re.findall(r'data-action="fix-model"[^>]*?hx-get="([^"]*)"', status):
            (form,) = module_tab_forms(client.get(html.unescape(url)).content.decode()).forms
            client.post(form["action"], form["fields"])
        assert not ModuleBayTemplate.objects.filter(module_type=carrier.module_type).exists()
        assert 'data-action="fix-model"' not in status

    def test_a_verify_after_a_refresh_that_moves_a_member_serial_answers_the_numbering_refusal(
        self, client, librenms_server
    ):
        """The pinned table reads no member numbers, so the withheld rows must refuse the moved serial as a page does."""
        from types import SimpleNamespace

        from dcim.models import VirtualChassis

        from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_MISMATCH
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type, make_superuser
        from netbox_librenms_plugin.tests.view_test_helpers import stack_inventory

        first = make_device_with_module_bays("module-verify-moved-first", ["Bay 1"], serial="VERIFY-MOVED-FIRST")
        second = make_device_with_module_bays("module-verify-moved-second", ["Bay 1"], serial="VERIFY-MOVED-SECOND")
        chassis = VirtualChassis.objects.create(name="module-verify-moved-vc", master=first)
        for position, member in ((1, first), (2, second)):
            member.virtual_chassis = chassis
            member.vc_position = position
            member.save(update_fields=["virtual_chassis", "vc_position"])
        seed_mapping(first, SERVER_KEY, own=LIBRENMS_ID, save=False)
        first.save()
        make_module_type("LC-24")
        librenms_server.register(f"/api/v0/devices/{LIBRENMS_ID}/transceivers", {"status": "ok", "transceivers": []})
        librenms_server.register(f"/api/v0/devices/{LIBRENMS_ID}/ports", {"status": "ok", "ports": []})

        def report(positions):
            members = [SimpleNamespace(serial=member.serial, vc_position=position) for member, position in positions]
            rows = stack_inventory([dict(INVENTORY[0])], members, on_member={1: 1})
            librenms_server.inventory_response(LIBRENMS_ID, rows)

        report([(first, 1), (second, 2)])
        client.force_login(make_superuser("module-verify-moved-user"))
        refreshed = _refresh_modules(client, first)
        assert refreshed.status_code == 200
        report([(first, 2), (second, 1)])
        assert _refresh_modules(client, first).context["module_sync"]["vc_numbering_error"] == VC_NUMBERING_MISMATCH

        response = _verify_module(
            client,
            refreshed,
            first,
            {"device_id": second.pk, "ent_physical_index": 1, "server_key": SERVER_KEY},
        )

        assert response.status_code == 409
        assert response.json() == {"status": "error", "message": VC_NUMBERING_MISMATCH}


@pytest.mark.django_db
class TestSingleInterfaceVerifyChassisGuard:
    """A chassis member with no mapping owner stops before any cache read."""

    def test_a_chassis_without_a_master_refuses_with_a_conflict(self, client, librenms_server):
        """A virtual chassis without a master has no mapping owner, so the verify answers 409 and names it."""
        from django.urls import reverse
        from netbox_librenms_plugin.mapping_owner import NO_MASTER_MESSAGE
        from netbox_librenms_plugin.tests.conftest import make_superuser, make_virtual_chassis_members

        chassis, (device, _sibling) = make_virtual_chassis_members("iface-verify-vc")
        chassis.master = None
        chassis.save()
        client.force_login(make_superuser("iface-verify-vc-user"))

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:verify_interface"),
            data=json.dumps({"device_id": device.pk, "port_id": 101, "server_key": SERVER_KEY}),
            content_type="application/json",
        )

        assert response.status_code == 409
        assert response.json() == {"error": NO_MASTER_MESSAGE}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("endpoint", ["cached-page", "refresh", "verify"])
def test_a_module_render_refuses_a_page_that_leaves_its_chassis_during_the_policy_read(
    client, librenms_server, endpoint
):
    from dcim.models import Device, VirtualChassis
    from django.db import close_old_connections, connection, transaction
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import (
        bounded_executor,
        make_device_with_module_bays,
        make_module_type,
        make_superuser,
    )

    device = _in_a_chassis(make_device_with_module_bays("module-policy-race", ["Bay 1"], serial="CHASSIS-6"))
    seed_mapping(device, SERVER_KEY, own=LIBRENMS_ID, save=False)
    device.save()
    make_module_type("LC-24")
    _register_inventory(librenms_server, INVENTORY)
    client.force_login(make_superuser("module-policy-race-user"))
    refreshed = _refresh_modules(client, device)
    assert refreshed.status_code == 200
    page_query, page_params = (
        Device.objects.select_related("virtual_chassis").filter(pk=device.pk).order_by().query.sql_with_params()
    )
    page_read = False
    changed = False

    def leave_chassis():
        close_old_connections()
        try:
            with transaction.atomic():
                VirtualChassis.objects.filter(pk=device.virtual_chassis_id).update(master=None)
                Device.objects.filter(pk=device.pk).update(virtual_chassis=None, vc_position=None)
        finally:
            connection.close()

    with bounded_executor(max_workers=1) as executor:

        def change_between_policy_reads(execute, sql, params, many, context):
            nonlocal page_read, changed
            if sql.startswith(page_query) and tuple(params) == tuple(page_params):
                page_read = True
            elif (
                page_read
                and not changed
                and '"dcim_manufacturer"' in sql
                and '"dcim_device"."virtual_chassis_id" = %s' in sql
            ):
                # Commit on another connection after the page read and before its member read.
                executor.submit(leave_chassis).result(timeout=10)
                changed = True
            return execute(sql, params, many, context)

        with connection.execute_wrapper(change_between_policy_reads):
            if endpoint == "cached-page":
                response = client.get(
                    reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk]),
                    {"tab": "modules", "server_key": SERVER_KEY},
                )
            elif endpoint == "refresh":
                response = _refresh_modules(client, device)
            else:
                response = _verify_module(
                    client,
                    refreshed,
                    device,
                    {"device_id": device.pk, "ent_physical_index": 1, "server_key": SERVER_KEY},
                )

    assert changed, "the competing transaction did not reach the policy read"
    if endpoint == "verify":
        assert response.status_code == 404
        assert response.json() == {"status": "error", "message": "No cached inventory data"}
    else:
        assert response.status_code == 200
        assert response.context["module_sync"]["table"] is None
        assert "inventory_binding" not in response.content.decode()
        if endpoint == "refresh":
            from django.core.cache import cache

            from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab, SyncTabState

            # The failure belongs to the page's current scope, which the database row names.
            current = Device.objects.get(pk=device.pk)
            state = cache.get(SyncCacheConsistency(current).state_key(SyncTab.MODULES, SERVER_KEY))
            assert state["state"] == SyncTabState.REFRESH_FAILED.value


@pytest.mark.django_db
def test_a_refresh_whose_page_leaves_its_chassis_for_a_refused_snapshot_reports_no_success(
    client, librenms_server, monkeypatch
):
    """The page's new scope holds a snapshot that its binding refuses, so the refresh did not give it a table."""
    from dcim.models import Device
    from django.core.cache import cache

    from netbox_librenms_plugin import source_cache
    from netbox_librenms_plugin.acquisition.registry import Resource
    from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab, SyncTabState
    from netbox_librenms_plugin.tests.conftest import (
        make_device_with_module_bays,
        make_module_type,
        make_superuser,
        make_virtual_chassis,
    )
    from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

    owner = make_device_with_module_bays("module-scope-owner", ["Bay 1"], serial="CHASSIS-7")
    seed_mapping(owner, SERVER_KEY, own=LIBRENMS_ID, save=False)
    owner.save()
    page = make_device_with_module_bays("module-scope-page", ["Bay 1"])
    make_virtual_chassis("module-scope-vc", owner, page)
    page.refresh_from_db()
    make_module_type("LC-24")
    _register_inventory(librenms_server, INVENTORY)
    client.force_login(make_superuser("module-scope-user"))
    real_context = BaseModuleTableView.get_context_data
    seeded = []

    def leave_for_a_refused_snapshot(view, request, obj, server_key=None, **kwargs):
        chassis_key = source_cache.snapshot_key(obj, Resource.MODULES, server_key)
        Device.objects.filter(pk=obj.pk).update(virtual_chassis=None, vc_position=None)
        obj.refresh_from_db()
        # The page's own key now holds the chassis owner's snapshot, which the page's binding refuses.
        own_key = source_cache.snapshot_key(obj, Resource.MODULES, server_key)
        cache.set(own_key, cache.get(chassis_key), timeout=300)
        seeded.append(own_key != chassis_key)
        return real_context(view, request, obj, server_key=server_key, **kwargs)

    monkeypatch.setattr(BaseModuleTableView, "get_context_data", leave_for_a_refused_snapshot)

    response = _refresh_modules(client, page)

    assert seeded == [True]
    assert response.status_code == 200
    assert response.context["module_sync"]["table"] is None
    assert "Inventory data refreshed successfully" not in response.content.decode()
    # The failure belongs to the planned owner. The page's new scope stays unchanged.
    page.refresh_from_db()
    state = cache.get(SyncCacheConsistency(owner).state_key(SyncTab.MODULES, SERVER_KEY))
    assert state["state"] == SyncTabState.REFRESH_FAILED.value
    assert cache.get(SyncCacheConsistency(page).state_key(SyncTab.MODULES, SERVER_KEY)) is None


@pytest.mark.django_db
def test_a_member_that_leaves_its_chassis_in_the_database_during_the_refresh_gets_no_success(
    client, librenms_server, monkeypatch
):
    """Only the database row changes, so the request's device instance still names the old chassis."""
    from dcim.models import Device
    from django.core.cache import cache

    from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab, SyncTabState
    from netbox_librenms_plugin.tests.conftest import (
        make_device_with_module_bays,
        make_module_type,
        make_superuser,
        make_virtual_chassis,
    )

    owner = make_device_with_module_bays("module-db-leave-owner", ["Bay 1"], serial="CHASSIS-8")
    seed_mapping(owner, SERVER_KEY, own=LIBRENMS_ID, save=False)
    owner.save()
    page = make_device_with_module_bays("module-db-leave-page", ["Bay 1"])
    make_virtual_chassis("module-db-leave-vc", owner, page)
    make_module_type("LC-24")
    _register_inventory(librenms_server, INVENTORY)
    client.force_login(make_superuser("module-db-leave-user"))
    real_outcome = SyncCacheConsistency.mark_refresh_outcome
    left = []

    def publish_then_leave(coordinator, *args, **kwargs):
        published = real_outcome(coordinator, *args, **kwargs)
        if not left:
            # Another transaction commits the leave after the snapshot write; no instance is refreshed.
            left.append(Device.objects.filter(pk=page.pk).update(virtual_chassis=None, vc_position=None))
        return published

    monkeypatch.setattr(SyncCacheConsistency, "mark_refresh_outcome", publish_then_leave)

    response = _refresh_modules(client, page)

    assert left == [1]
    assert response.status_code == 200
    assert response.context["module_sync"]["table"] is None
    assert "Inventory data refreshed successfully" not in response.content.decode()
    standalone = Device.objects.get(pk=page.pk)
    state = cache.get(SyncCacheConsistency(owner).state_key(SyncTab.MODULES, SERVER_KEY))
    assert state["state"] == SyncTabState.REFRESH_FAILED.value
    assert cache.get(SyncCacheConsistency(standalone).state_key(SyncTab.MODULES, SERVER_KEY)) is None


@pytest.mark.django_db
def test_a_member_that_leaves_its_chassis_after_the_table_read_gets_no_rows_of_the_chassis(
    client, librenms_server, monkeypatch
):
    """The table is built for the chassis, then the database row leaves it, so the response refuses that table."""
    from dcim.models import Device
    from django.core.cache import cache

    from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab, SyncTabState
    from netbox_librenms_plugin.tests.conftest import (
        make_device_with_module_bays,
        make_module_type,
        make_superuser,
        make_virtual_chassis,
    )
    from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

    owner = make_device_with_module_bays("module-late-leave-owner", ["Bay 1"], serial="CHASSIS-9")
    seed_mapping(owner, SERVER_KEY, own=LIBRENMS_ID, save=False)
    owner.save()
    page = make_device_with_module_bays("module-late-leave-page", ["Bay 1"])
    make_virtual_chassis("module-late-leave-vc", owner, page)
    make_module_type("LC-24")
    _register_inventory(librenms_server, INVENTORY)
    client.force_login(make_superuser("module-late-leave-user"))
    real_context = BaseModuleTableView.get_context_data
    built = []

    def read_then_leave(view, request, obj, server_key=None, **kwargs):
        context = real_context(view, request, obj, server_key=server_key, **kwargs)
        # Another transaction commits the leave after the table is built; no instance is refreshed.
        built.append(context["table"] is not None)
        Device.objects.filter(pk=page.pk).update(virtual_chassis=None, vc_position=None)
        return context

    monkeypatch.setattr(BaseModuleTableView, "get_context_data", read_then_leave)

    response = _refresh_modules(client, page)

    assert built == [True]
    assert response.status_code == 200
    body = response.content.decode()
    assert response.context["module_sync"]["table"] is None
    assert "MOD-SERIAL-1" not in body
    assert "data-verify-binding" not in body
    assert "Inventory data refreshed successfully" not in body
    standalone = Device.objects.get(pk=page.pk)
    state = cache.get(SyncCacheConsistency(owner).state_key(SyncTab.MODULES, SERVER_KEY))
    assert state["state"] == SyncTabState.REFRESH_FAILED.value
    assert cache.get(SyncCacheConsistency(standalone).state_key(SyncTab.MODULES, SERVER_KEY)) is None


@pytest.mark.django_db
def test_a_cached_render_whose_page_joins_another_chassis_after_the_policy_read_shows_no_table(
    client, librenms_server, monkeypatch
):
    """The policy names chassis A; the source read then resolves chassis B, so the page shows no table of B."""
    from types import SimpleNamespace

    from dcim.models import Device
    from django.urls import reverse

    from netbox_librenms_plugin.inventory_policy import load_inventory_policy
    from netbox_librenms_plugin.tests.conftest import (
        make_device_with_module_bays,
        make_module_type,
        make_superuser,
        make_virtual_chassis,
    )
    from netbox_librenms_plugin.tests.view_test_helpers import stack_inventory

    other_id = LIBRENMS_ID + 1
    owner_a = make_device_with_module_bays("module-policy-scope-a", ["Bay 1"], serial="CHASSIS-A")
    seed_mapping(owner_a, SERVER_KEY, own=LIBRENMS_ID, save=False)
    owner_a.save()
    page = make_device_with_module_bays("module-policy-scope-page", ["Bay 1"])
    make_virtual_chassis("module-policy-scope-vc-a", owner_a, page)
    owner_b = make_device_with_module_bays("module-policy-scope-b", ["Bay 1"], serial="CHASSIS-B")
    seed_mapping(owner_b, SERVER_KEY, own=other_id, save=False)
    owner_b.save()
    chassis_b = make_virtual_chassis("module-policy-scope-vc-b", owner_b)
    make_module_type("LC-24")
    _register_inventory(librenms_server, INVENTORY)
    other_members = [SimpleNamespace(serial="", vc_position=position) for position in (1, 2)]
    other_inventory = [{**INVENTORY[0], "entPhysicalSerialNum": "CHASSIS-B-CARD"}]
    librenms_server.inventory_response(other_id, [*other_inventory, *stack_inventory([], other_members)])
    librenms_server.register(f"/api/v0/devices/{other_id}/transceivers", {"status": "ok", "transceivers": []})
    librenms_server.register(f"/api/v0/devices/{other_id}/ports", {"status": "ok", "ports": []})
    client.force_login(make_superuser("module-policy-scope-user"))
    assert _refresh_modules(client, page).status_code == 200
    assert _refresh_modules(client, owner_b).status_code == 200
    moved = []

    def read_then_join_b(page_device_id):
        policy = load_inventory_policy(page_device_id)
        if not moved:
            # Another transaction moves the page to chassis B after its policy read.
            moved.append(Device.objects.filter(pk=page.pk).update(virtual_chassis=chassis_b, vc_position=2))
        return policy

    monkeypatch.setattr("netbox_librenms_plugin.views.base.modules_view.load_inventory_policy", read_then_join_b)

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[page.pk]),
        {"tab": "modules", "server_key": SERVER_KEY},
    )

    assert moved == [1]
    assert response.status_code == 200
    assert response.context["module_sync"]["table"] is None
    assert "CHASSIS-B-CARD" not in response.content.decode()
