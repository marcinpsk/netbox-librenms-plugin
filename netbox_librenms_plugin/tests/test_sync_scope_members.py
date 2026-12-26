"""
A sync tab, a sync dialog or a banner never shows the pk or name of a device the actor may not view.

Rows are still attributed to every chassis member; only the disclosure goes through the view scope.
Each test renders the real page or endpoint as a constrained user and reads the HTML or JSON.
"""

import json
import re
from contextlib import ExitStack
from copy import deepcopy
from types import SimpleNamespace

import pytest
from django.urls import reverse

from netbox_librenms_plugin.models import LibreNMSSettings
from netbox_librenms_plugin.tests.conftest import make_device, make_virtual_chassis
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.mock_librenms_server import librenms_mock_server
from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

pytestmark = pytest.mark.django_db


def _configure(settings, primary, secondary):
    plugin_config = deepcopy(settings.PLUGINS_CONFIG)
    plugin_config["netbox_librenms_plugin"]["servers"] = {
        key: {
            "display_name": f"{key.title()} LibreNMS",
            "librenms_url": server.url,
            "api_token": "scope-members-token",
            "cache_timeout": 300,
            "verify_ssl": False,
        }
        for key, server in (("primary", primary), ("secondary", secondary))
    }
    plugin_config["netbox_librenms_plugin"].pop("librenms_url", None)
    settings.PLUGINS_CONFIG = plugin_config


@pytest.fixture
def servers(settings, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    with ExitStack() as stack:
        primary = stack.enter_context(librenms_mock_server())
        secondary = stack.enter_context(librenms_mock_server())
        _configure(settings, primary, secondary)
        LibreNMSSettings.objects.update_or_create(pk=1, defaults={"selected_server": "primary"})
        yield SimpleNamespace(primary=primary, secondary=secondary)


def _serve_default(settings, server):
    """Point the "default" server of the plugin at *server*."""
    from netbox_librenms_plugin.tests.conftest import configure_librenms_servers

    config = {"librenms_url": server.url, "api_token": "scope-members-token", "cache_timeout": 300, "verify_ssl": False}
    configure_librenms_servers(settings, {"default": config})


def _register(server, device_id, *, inventory=()):
    # A LibreNMS name is a LibreNMS fact: keep it apart from the NetBox names the tests look for.
    name = f"lnms-{device_id}"
    server.register(
        f"/api/v0/devices/{device_id}",
        {"status": "ok", "devices": [{"device_id": device_id, "sysName": name, "hostname": name, "serial": "-"}]},
    )
    for path in (f"/api/v0/inventory/{device_id}/all", f"/api/v0/inventory/{device_id}"):
        server.register(path, {"status": "ok", "inventory": list(inventory)})


def _sync_url(obj):
    name = "vm_librenms_sync" if obj._meta.model_name == "virtualmachine" else "device_librenms_sync"
    return reverse(f"plugins:netbox_librenms_plugin:{name}", args=[obj.pk])


def _chassis(tag):
    """Return a chassis of a visible page member and a hidden member."""
    page = make_device(f"{tag}-page", serial=f"{tag.upper()}-PAGE")
    hidden = make_device(f"{tag}-hidden", serial=f"{tag.upper()}-HIDDEN")
    make_virtual_chassis(f"{tag}-vc", page, hidden)
    return page, hidden


def _hidden_master_chassis(tag):
    """Return a chassis of a visible page member and a hidden master, which owns the mappings of the chassis."""
    page = make_device(f"{tag}-page", serial=f"{tag.upper()}-PAGE")
    hidden = make_device(f"{tag}-hidden", serial=f"{tag.upper()}-HIDDEN")
    make_virtual_chassis(f"{tag}-vc", hidden, page)
    return page, hidden


def _linked_chassis(tag, server, device_id, *extra_serials):
    """Return a chassis whose master links to a LibreNMS stack of the member serials and *extra_serials*."""
    page, member = _chassis(tag)
    seed_mapping(page, "primary", own=device_id)
    _register(server, device_id, inventory=_stack(page.serial, member.serial, *extra_serials))
    return page, member


def _page_only_user(username, page, *, extra=()):
    """Return a plugin writer who may view (and change) only *page* among the devices."""
    from dcim.models import Device

    user = make_user_with_perms(username, [("view", Device), ("change", Device)], constraints={"pk": page.pk})
    for action, model, constraints in extra:
        user = grant(user, action, model, constraints=constraints)
    return user


def _stack(*serials):
    root = {"entPhysicalIndex": 1, "entPhysicalClass": "stack", "entPhysicalContainedIn": 0}
    rows = [
        {
            "entPhysicalIndex": 100 + offset,
            "entPhysicalClass": "chassis",
            "entPhysicalContainedIn": 1,
            "entPhysicalSerialNum": serial,
            "entPhysicalModelName": "Stack member",
        }
        for offset, serial in enumerate(serials)
    ]
    return [root, *rows]


def _between(html, start_marker, end_marker):
    start = html.index(start_marker)
    return html[start : html.index(end_marker, start)]


def _assert_hidden(html, device):
    assert device.name not in html
    assert device.get_absolute_url() not in html
    assert _sync_url(device) not in html


# =============================================================================
# Sync page: the VC serial dialog and its POST
# =============================================================================


def test_the_vc_serial_dialog_lists_only_visible_members_and_withholds_a_hidden_match(client, servers):
    page, hidden = _chassis("serial-dialog")
    seed_mapping(page, "primary", own=14101)
    _register(servers.primary, 14101, inventory=_stack(page.serial, hidden.serial, "SERIAL-DIALOG-FREE"))
    client.force_login(_page_only_user("serial-dialog-user", page))

    response = client.get(_sync_url(page), {"server_key": "primary"})

    html = response.content.decode()
    assert response.status_code == 200
    _assert_hidden(html, hidden)
    form = _between(html, 'id="vc-serials-form"', "</form>")
    assert f'value="{hidden.pk}"' not in form
    assert set(re.findall(r'<option value="(\d+)"', form)) == {str(page.pk)}
    # The hidden member keeps its serial, so its row offers no member.
    assert not re.findall(r'<option value="\d+"', _between(form, f"<code>{hidden.serial}</code>", "</tr>"))
    shown = {item["serial"]: item for item in response.context["vc_inventory_serials"]}
    # The row of a hidden holder names it nowhere and offers no member.
    assert shown[hidden.serial]["holder_visible"] is False
    assert shown[hidden.serial]["member_options"] == []
    assert shown["SERIAL-DIALOG-FREE"]["assigned_member"] is None
    assert shown[page.serial]["assigned_member"] == page


@pytest.mark.parametrize("constrained", [True, False])
def test_a_later_serial_of_the_post_cannot_move_an_earlier_member_out_of_the_change_scope(client, servers, constrained):
    """The change grant holds the member while the master has its old serial, and the post writes the master last."""
    from dcim.models import Device

    page, member = _linked_chassis("serial-order", servers.primary, 14103, "SERIAL-ORDER-MEMBER", "SERIAL-ORDER-MASTER")
    old = (page.serial, member.serial)
    user = make_user_with_perms("serial-order-user", [("view", Device)])
    user = grant(user, "change", Device, constraints={"pk": page.pk})
    scope = {"pk": member.pk} | ({"virtual_chassis__master__serial": page.serial} if constrained else {})
    client.force_login(grant(user, "change", Device, constraints=scope))

    client.post(
        reverse("plugins:netbox_librenms_plugin:assign_vc_serial", args=[page.pk]),
        {
            "librenms_serial_1": "SERIAL-ORDER-MEMBER",
            "member_id_1": str(member.pk),
            "librenms_serial_2": "SERIAL-ORDER-MASTER",
            "member_id_2": str(page.pk),
            "server_key": "primary",
        },
    )

    page.refresh_from_db()
    member.refresh_from_db()
    assert (page.serial, member.serial) == (old if constrained else ("SERIAL-ORDER-MASTER", "SERIAL-ORDER-MEMBER"))


@pytest.mark.parametrize(
    ("grants", "written"),
    [("view_and_change", True), ("change_only", True), ("view_only", False), ("outside_chassis", False)],
)
def test_a_serial_post_needs_change_and_current_membership(client, servers, grants, written):
    from dcim.models import Device

    page, member = _linked_chassis(f"serial-post-{grants}", servers.primary, 14102, "SERIAL-POST-NEW")
    outsider = make_device(f"serial-post-{grants}-outsider", serial="OUTSIDER-OLD")
    target = outsider if grants == "outside_chassis" else member
    view_pks = {"change_only": [page.pk]}.get(grants, [page.pk, member.pk, outsider.pk])
    change_pks = {"view_only": [page.pk]}.get(grants, [page.pk, member.pk, outsider.pk])
    user = make_user_with_perms(f"serial-post-{grants}-user", [])
    user = grant(user, "view", Device, constraints={"pk__in": view_pks})
    user = grant(user, "change", Device, constraints={"pk__in": change_pks})
    client.force_login(user)
    before = target.serial

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:assign_vc_serial", args=[page.pk]),
        {"librenms_serial_1": "SERIAL-POST-NEW", "member_id_1": str(target.pk), "server_key": "primary"},
        follow=True,
    )

    from django.contrib import messages

    from netbox_librenms_plugin.views.sync.device_fields import VC_MEMBER_LEFT, VC_MEMBER_NOT_FOUND

    target.refresh_from_db()
    assert target.serial == ("SERIAL-POST-NEW" if written else before)
    errors = [str(message) for message in response.context["messages"] if message.level == messages.ERROR]
    assert (
        errors
        == {
            "view_and_change": [],
            "change_only": [],
            "view_only": [VC_MEMBER_NOT_FOUND.format(member_id=member.pk)],
            "outside_chassis": [VC_MEMBER_LEFT.format(member=outsider.name)],
        }[grants]
    )
    if grants == "change_only":
        # A change grant lets the user see the member; the writer still needs view and change on it.
        assert member.name in response.content.decode()


def test_a_serial_post_writes_nothing_when_the_page_device_moves_to_another_chassis(client, servers, monkeypatch):
    """The dialog belongs to the page's chassis; a page device that moved before the chassis lock makes it stale."""
    from dcim.models import Device, VirtualChassis

    from netbox_librenms_plugin.views.sync import device_fields

    page, member = _linked_chassis("serial-post-page-moved", servers.primary, 14103, "SERIAL-MOVED-NEW")
    other = VirtualChassis.objects.create(name="serial-post-page-moved-other")
    client.force_login(make_user_with_perms("serial-post-page-moved-user", [("view", Device), ("change", Device)]))
    before = member.serial
    lock = device_fields.assignment_lock
    moved = []

    def move_then_lock(*args, **kwargs):
        # Another request moves the page device after this request read it, before the chassis lock.
        moved.append(Device.objects.filter(pk=page.pk).update(virtual_chassis=other, vc_position=1))
        return lock(*args, **kwargs)

    monkeypatch.setattr(device_fields, "assignment_lock", move_then_lock)

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:assign_vc_serial", args=[page.pk]),
        {"librenms_serial_1": "SERIAL-MOVED-NEW", "member_id_1": str(member.pk), "server_key": "primary"},
        follow=True,
    )

    member.refresh_from_db()
    assert moved == [1]
    assert member.serial == before
    assert [str(message) for message in response.context["messages"]] == [device_fields.VC_SERIALS_DIALOG_STALE]


# =============================================================================
# Sync page: the "managed by" banner and the mapping owner
# =============================================================================


def test_the_managed_by_banner_does_not_name_a_hidden_sync_member(client, servers):
    page, hidden = _hidden_master_chassis("managed-by")
    seed_mapping(hidden, "primary", own=14111)
    _register(servers.primary, 14111)
    client.force_login(_page_only_user("managed-by-user", page))

    response = client.get(_sync_url(page), {"server_key": "primary"})

    html = response.content.decode()
    assert response.status_code == 200
    assert response.context["is_vc_member"] is True
    assert response.context["viewable_sync_device"] is None
    _assert_hidden(html, hidden)
    assert f"/{hidden.pk}/" not in html


def test_the_preference_forms_exist_only_for_a_visible_mapping_owner(client, servers):
    """The hidden owner holds two usable mappings: a change grant alone must not render its forms."""
    page, hidden = _hidden_master_chassis("preference-owner")
    seed_mapping(hidden, "primary", own=14121)
    seed_mapping(hidden, "secondary", own=14122)
    _register(servers.primary, 14121)
    client.force_login(_page_only_user("preference-owner-user", page))

    response = client.get(_sync_url(page), {"server_key": "primary"})

    html = response.content.decode()
    assert response.status_code == 200
    assert response.context["mapping_owner_pk"] is None
    assert response.context["can_manage_server_preference"] is False
    preference_url = reverse("plugins:netbox_librenms_plugin:set_preferred_server", args=[hidden.pk])
    assert preference_url not in html
    _assert_hidden(html, hidden)


def test_a_vm_with_the_hidden_owner_pk_does_not_disclose_the_owner(client, servers):
    """A Device pk never resolves a VirtualMachine: a visible VM with the same pk does not make the owner visible."""
    from virtualization.models import Cluster, ClusterType, VirtualMachine

    page, hidden = _hidden_master_chassis("same-pk-owner")
    seed_mapping(hidden, "primary", own=14131)
    seed_mapping(hidden, "secondary", own=14132)
    _register(servers.primary, 14131)
    cluster_type, _ = ClusterType.objects.get_or_create(name="Scope CType", slug="scope-ctype")
    cluster, _ = Cluster.objects.get_or_create(name="Scope Cluster", defaults={"type": cluster_type})
    VirtualMachine.objects.create(pk=hidden.pk, name="same-pk-owner-vm", cluster=cluster, status="active")
    client.force_login(
        _page_only_user(
            "same-pk-owner-user",
            page,
            extra=[("view", VirtualMachine, None), ("change", VirtualMachine, None)],
        )
    )

    response = client.get(_sync_url(page), {"server_key": "primary"})

    html = response.content.decode()
    assert response.status_code == 200
    assert response.context["mapping_owner_pk"] is None
    assert reverse("plugins:netbox_librenms_plugin:set_preferred_server", args=[hidden.pk]) not in html


def test_a_selection_required_page_does_not_link_a_hidden_mapping_owner(client, settings, servers):
    plugin_config = deepcopy(settings.PLUGINS_CONFIG)
    plugin_config["netbox_librenms_plugin"]["servers"]["tertiary"] = {
        "display_name": "Tertiary LibreNMS",
        "librenms_url": servers.secondary.url,
        "api_token": "tertiary-token",
        "verify_ssl": False,
    }
    settings.PLUGINS_CONFIG = plugin_config
    page, hidden = _hidden_master_chassis("blocked-owner")
    # Two usable mappings, no preference and no mapping on the installation default: the user must select one.
    seed_mapping(hidden, "secondary", own=14141)
    seed_mapping(hidden, "tertiary", own=14142)
    client.force_login(_page_only_user("blocked-owner-user", page))

    response = client.get(_sync_url(page))

    html = response.content.decode()
    assert response.status_code == 200
    assert response.context["server_selection_state"] == "selection_required"
    assert response.context["mapping_owner_pk"] is None
    _assert_hidden(html, hidden)


def test_an_invalid_server_page_offers_no_form_of_a_hidden_mapping_owner(client, servers):
    page, hidden = _hidden_master_chassis("invalid-owner")
    seed_mapping(hidden, "primary", own=14151)
    seed_mapping(hidden, "secondary", own=14152)
    seed_mapping(hidden, "retired", own=14153)
    client.force_login(_page_only_user("invalid-owner-user", page))

    response = client.get(_sync_url(page), {"server_key": "missing"})

    html = response.content.decode()
    assert response.status_code == 200
    assert response.context["server_selection_state"] == "invalid"
    assert response.context["mapping_owner_pk"] is None
    assert response.context["can_manage_server_preference"] is False
    assert reverse("plugins:netbox_librenms_plugin:set_preferred_server", args=[hidden.pk]) not in html
    _assert_hidden(html, hidden)


def test_preference_management_needs_view_and_change_on_the_owner(client, servers):
    """A view grant alone, or a change grant alone, does not render the star forms."""
    from dcim.models import Device

    owner = make_device("preference-view-change")
    seed_mapping(owner, "primary", own=14161)
    seed_mapping(owner, "secondary", own=14162)
    _register(servers.primary, 14161)
    user = make_user_with_perms("preference-view-only", [("view", Device)], constraints={"pk": owner.pk})
    client.force_login(user)

    view_only = client.get(_sync_url(owner), {"server_key": "primary"})

    assert view_only.context["can_manage_server_preference"] is False
    user = grant(user, "change", Device, constraints={"pk": owner.pk})
    client.force_login(user)
    view_and_change = client.get(_sync_url(owner), {"server_key": "primary"})
    assert view_and_change.context["can_manage_server_preference"] is True


# =============================================================================
# Sync page: the migration winner
# =============================================================================


def _mark(donor, winner_pk, server_key="primary"):
    seed_mapping(donor, server_key, migrated_to=winner_pk)


def test_the_htmx_ip_card_does_not_name_a_hidden_winner(client, servers):
    from dcim.models import Device, Interface
    from ipam.models import IPAddress

    from netbox_librenms_plugin.tests.conftest import make_interface, make_ip

    winner = make_device("ip-card-hidwinner")
    donor = make_device("ip-card-donor")
    make_ip("198.18.141.10/24", assigned_object=make_interface(donor, "Ethernet1", iface_type="1000base-t"))
    # The refresh names a removed server, so the card reads the marker of the unbound default key.
    _mark(donor, winner.pk, "default")
    user = make_user_with_perms("ip-card-user", [("view", Device)], constraints={"pk": donor.pk})
    for model in (Interface, IPAddress):
        user = grant(user, "view", model)
    client.force_login(user)

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[donor.pk]),
        {"server_key": "removed"},
        HTTP_HX_REQUEST="true",
    )

    html = response.content.decode()
    assert response.status_code == 200
    assert 'id="librenms-ipaddress-migrate-table"' in html
    _assert_hidden(html, winner)


# =============================================================================
# Interfaces tab: rows owned by a hidden member, the member selects and the Bulk VC Member dialog
# =============================================================================


def _interface_port(port_id, name, *, if_type="ethernetCsmacd"):
    return {
        "port_id": port_id,
        "ifName": name,
        "ifDescr": name,
        "ifType": if_type,
        "ifAdminStatus": "up",
        "ifSpeed": 1_000_000_000,
        "ifMtu": 1500,
        "ifPhysAddress": "",
        "ifAlias": "",
        "untagged_vlan": 10,
        "tagged_vlans": [],
    }


def _interface_tab(client, device):
    from html import unescape

    response = client.get(
        reverse(
            "plugins:netbox_librenms_plugin:sync_cache_fragment",
            kwargs={"object_type": "device", "pk": device.pk, "tab": "interfaces"},
        ),
        {"server_key": "default", "interface_name_field": "ifName"},
    )
    assert response.status_code == 200
    return unescape(response.content.decode())


def _table_rows(html, attribute):
    return {
        int(match.group(1)): match.group(0)
        for match in re.finditer(rf'<tr[^>]*{attribute}="([^"]+)"[^>]*>.*?</tr>', html, flags=re.S)
        if match.group(1).isdigit()
    }


@pytest.fixture
def default_server(settings):
    from netbox_librenms_plugin.tests.conftest import configure_default_librenms_server

    return configure_default_librenms_server(settings)


def test_an_interface_row_on_a_hidden_member_names_no_member_and_offers_no_action(client, default_server):
    from dcim.models import Interface

    from netbox_librenms_plugin.tests.conftest import make_interface
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
    from netbox_librenms_plugin.tests.source_snapshot_helpers import seed_interfaces_snapshot

    page, hidden = _chassis("iface-scope")
    seed_mapping(page, "default", own=14201)
    bound = make_interface(hidden, "Ethernet9", iface_type="1000base-t")
    seed_mapping(bound, "default", own=702, save=True)
    # This interface holds the reported name of row 703 through a port that LibreNMS no longer reports.
    holder = make_interface(hidden, "Gi2/0/3", iface_type="1000base-t")
    seed_mapping(holder, "default", own=799, save=True)
    seed_interfaces_snapshot(
        page,
        [
            _interface_port(700, "Gi1/0/1"),
            # The name puts this row on member 2, the binding puts the next one there.
            _interface_port(701, "Gi2/0/1"),
            _interface_port(702, "Ethernet9"),
            _interface_port(703, "Gi2/0/3"),
        ],
        server_key="default",
    )
    client.force_login(_page_only_user("iface-scope-user", page, extra=[("view", Interface, None)]))

    html = _interface_tab(client, page)

    _assert_hidden(html, hidden)
    for interface in (bound, holder):
        assert interface.get_absolute_url() not in html
    # A timestamp can hold these digits, so only a whole number counts.
    assert re.search(r"(?<!\d)799(?!\d)", html) is None
    assert f'data-device-id="{hidden.pk}"' not in html
    for select in re.findall(
        r"<select[^>]*vc-member-select.*?</select>|<select[^>]*bulk-vc-member.*?</select>", html, re.S
    ):
        assert f'value="{hidden.pk}"' not in select
    (bulk,) = re.findall(r'<select id="bulk-vc-member-select".*?</select>', html, re.S)
    assert re.findall(r'<option value="(\d+)"', bulk) == [str(page.pk)]
    rows = _table_rows(html, "data-port-id")
    assert f'value="{page.pk}" selected' in rows[700]
    for port_id in (701, 702, 703):
        row = rows[port_id]
        assert '<option value="" selected>' in row
        assert f'value="{page.pk}" selected' not in row
        assert 'name="sync_one"' not in row
        assert "data-device-id" not in row
        (checkbox,) = re.findall(r'<input[^>]*name="select"[^>]*>', row)
        assert "disabled" in checkbox
    blocked = json.loads(re.search(r'data-blocked-port-ids="(\[[^\]]*\])"', html).group(1))
    assert {"701", "702", "703"} <= set(blocked)
    assert "700" not in blocked


def test_the_interface_verify_of_a_hidden_member_row_returns_no_hidden_identity(client, default_server):
    from dcim.models import Interface

    from netbox_librenms_plugin.tests.conftest import make_interface
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
    from netbox_librenms_plugin.tests.source_snapshot_helpers import seed_interfaces_snapshot

    page, hidden = _chassis("iface-verify-scope")
    seed_mapping(page, "default", own=14211)
    bound = make_interface(hidden, "Ethernet9", iface_type="1000base-t")
    seed_mapping(bound, "default", own=712, save=True)
    seed_interfaces_snapshot(page, [_interface_port(712, "Ethernet9")], server_key="default")
    client.force_login(_page_only_user("iface-verify-scope-user", page, extra=[("view", Interface, None)]))

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:verify_interface"),
        data=json.dumps({"device_id": page.pk, "origin_device_id": page.pk, "port_id": 712, "server_key": "default"}),
        content_type="application/json",
    )

    body = json.dumps(response.json())
    assert response.status_code == 200
    assert hidden.name not in body
    assert hidden.get_absolute_url() not in body
    assert bound.get_absolute_url() not in body
    assert f'\\"{hidden.pk}\\"' not in body


def _verify_port(client, device, port_id):
    response = client.post(
        reverse("plugins:netbox_librenms_plugin:verify_interface"),
        data=json.dumps(
            {"device_id": device.pk, "origin_device_id": device.pk, "port_id": port_id, "server_key": "default"}
        ),
        content_type="application/json",
    )
    assert response.status_code == 200
    return json.dumps(response.json(), sort_keys=True)


def test_an_interface_the_user_may_neither_view_nor_change_is_absent_from_the_tab_and_the_verify(
    client, default_server
):
    """An interface outside the view and the change grant: the row and the verify read as if it did not exist."""
    from dcim.models import Device, Interface

    from netbox_librenms_plugin.tests.conftest import make_interface
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
    from netbox_librenms_plugin.tests.source_snapshot_helpers import seed_interfaces_snapshot

    owner = make_device("iface-changeonly-owner")
    seed_mapping(owner, "default", own=14221)
    hidden = make_interface(owner, "HiddenEth5", iface_type="100gbase-x-qsfp28")
    seed_mapping(hidden, "default", own=905, save=True)
    seed_interfaces_snapshot(owner, [_interface_port(905, "Ethernet5")], server_key="default")
    user = make_user_with_perms("iface-changeonly-user", [("view", Device), ("change", Device)])
    for action in ("view", "change"):
        user = grant(user, action, Interface, constraints={"name": "VisibleOnly"})
    client.force_login(user)
    hidden_marks = (hidden.name, hidden.get_absolute_url(), hidden.type, f'"{hidden.pk}"')

    hidden_html = _interface_tab(client, owner)
    hidden_verify = _verify_port(client, owner, 905)
    hidden.delete()
    absent_html = _interface_tab(client, owner)
    absent_verify = _verify_port(client, owner, 905)

    for mark in hidden_marks:
        assert mark not in hidden_html
        assert mark not in hidden_verify
    assert hidden_verify == absent_verify
    assert _table_rows(hidden_html, "data-port-id")[905] == _table_rows(absent_html, "data-port-id")[905]


def test_a_port_bound_on_an_interface_the_user_cannot_view_never_resolves_to_a_visible_namesake(client, default_server):
    """A hidden interface holds port 906; the visible Ethernet6 has the port's name but stands for no port."""
    from dcim.models import Device, Interface

    from netbox_librenms_plugin.tests.conftest import make_interface
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
    from netbox_librenms_plugin.tests.source_snapshot_helpers import seed_interfaces_snapshot

    owner = make_device("iface-bound-namesake-owner")
    seed_mapping(owner, "default", own=14223)
    hidden = make_interface(owner, "HiddenEth6", iface_type="1000base-t")
    seed_mapping(hidden, "default", own=906, save=True)
    namesake = make_interface(owner, "Ethernet6", iface_type="1000base-t")
    seed_interfaces_snapshot(owner, [_interface_port(906, "Ethernet6")], server_key="default")
    user = make_user_with_perms("iface-bound-namesake-user", [("view", Device), ("change", Device)])
    # A view or a change grant shows an interface, so both leave the bound HiddenEth6 out.
    for action in ("view", "change"):
        user = grant(user, action, Interface, constraints={"name": "Ethernet6"})
    client.force_login(user)

    with_namesake = (_table_rows(_interface_tab(client, owner), "data-port-id")[906], _verify_port(client, owner, 906))
    namesake.delete()
    without_namesake = (
        _table_rows(_interface_tab(client, owner), "data-port-id")[906],
        _verify_port(client, owner, 906),
    )

    # The row compares with no interface in both cases: the namesake does not stand in for the bound port.
    assert with_namesake == without_namesake
    assert hidden.name not in "".join(with_namesake)


def test_a_hidden_members_platform_does_not_decide_its_rows(client, default_server):
    """An Ignore rule of the hidden member's platform would drop its row and so tell that platform."""
    from dcim.models import Interface, Platform

    from netbox_librenms_plugin.models import InterfaceTypeMapping
    from netbox_librenms_plugin.tests.conftest import make_interface
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
    from netbox_librenms_plugin.tests.source_snapshot_helpers import seed_interfaces_snapshot

    page, hidden = _chassis("iface-hidden-platform")
    hidden.platform = Platform.objects.create(name="iface-hidden-platform", slug="iface-hidden-platform")
    hidden.save()
    InterfaceTypeMapping.objects.create(
        action=InterfaceTypeMapping.ACTION_IGNORE, platform=hidden.platform, name_pattern="^Ethernet9$"
    )
    seed_mapping(page, "default", own=14224)
    bound = make_interface(hidden, "Ethernet9", iface_type="1000base-t")
    seed_mapping(bound, "default", own=742, save=True)
    seed_interfaces_snapshot(
        page, [_interface_port(740, "Gi1/0/1"), _interface_port(742, "Ethernet9")], server_key="default"
    )
    client.force_login(_page_only_user("iface-hidden-platform-user", page, extra=[("view", Interface, None)]))

    rows = _table_rows(_interface_tab(client, page), "data-port-id")

    # The row is decided on the global rules, which ignore nothing here.
    assert set(rows) == {740, 742}


def test_a_visible_cross_member_lag_reads_the_same_in_the_table_and_the_verify(client, default_server):
    """Interface A on member 1 is in LAG B on member 2, and LibreNMS reports no LAG: both show the NetBox-only LAG."""
    from netbox_librenms_plugin.tests.conftest import make_interface, make_superuser
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
    from netbox_librenms_plugin.tests.source_snapshot_helpers import seed_interfaces_snapshot

    page, other = _chassis("rel-cross-member")
    seed_mapping(page, "default", own=14271)
    member = make_interface(page, "Gi1/0/1", iface_type="1000base-t")
    seed_mapping(member, "default", own=901, save=True)
    member.lag = make_interface(other, "Po2", iface_type="lag")
    member.save()
    seed_interfaces_snapshot(page, [_interface_port(901, "Gi1/0/1")], server_key="default")
    client.force_login(make_superuser("rel-cross-member-user"))

    row = _table_rows(_interface_tab(client, page), "data-port-id")[901]
    table_cell = re.search(r'<td data-col="parent">(.*?)</td>', row, re.S).group(1)
    verify_cell = json.loads(_verify_port(client, page, 901))["formatted_row"]["parent"]

    assert table_cell
    assert verify_cell == table_cell


@pytest.mark.parametrize("relation", ["lag", "parent", "bridge"])
def test_a_hidden_relationship_target_renders_the_same_as_no_target(client, default_server, relation):
    """A visible interface whose LAG, parent or bridge the user cannot view: table and verify read as no target."""
    from dcim.models import Device, Interface

    from netbox_librenms_plugin.tests.conftest import make_interface
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
    from netbox_librenms_plugin.tests.source_snapshot_helpers import seed_interfaces_snapshot

    owner = make_device(f"rel-hidden-{relation}")
    seed_mapping(owner, "default", own=14251)
    visible = make_interface(owner, "eth1", iface_type="1000base-t")
    seed_mapping(visible, "default", own=801, save=True)
    target = make_interface(owner, f"private-{relation}", iface_type="lag" if relation == "lag" else "1000base-t")
    seed_interfaces_snapshot(owner, [_interface_port(801, "eth1")], server_key="default")
    user = make_user_with_perms(f"rel-hidden-{relation}-user", [("view", Device)])
    client.force_login(grant(user, "view", Interface, constraints={"name__startswith": "eth"}))

    setattr(visible, relation, target)
    visible.save()
    hidden_row = _table_rows(_interface_tab(client, owner), "data-port-id")[801]
    hidden_verify = _verify_port(client, owner, 801)
    setattr(visible, relation, None)
    visible.save()
    absent_row = _table_rows(_interface_tab(client, owner), "data-port-id")[801]
    absent_verify = _verify_port(client, owner, 801)

    assert hidden_row == absent_row
    assert hidden_verify == absent_verify


# =============================================================================
# Cables tab: local and remote ends on hidden members
# =============================================================================


def _cable_tab(client, device):
    from html import unescape

    response = client.get(
        reverse(
            "plugins:netbox_librenms_plugin:sync_cache_fragment",
            kwargs={"object_type": "device", "pk": device.pk, "tab": "cables"},
        ),
        {"server_key": "default"},
    )
    assert response.status_code == 200
    return unescape(response.content.decode())


def test_a_cable_row_on_a_hidden_local_or_remote_member_names_no_member(client, default_server):
    from dcim.models import Device, Interface

    from netbox_librenms_plugin.tests.conftest import make_interface
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
    from netbox_librenms_plugin.tests.source_snapshot_helpers import link_row, port_row, seed_cables_snapshot

    page, hidden = _chassis("cable-scope")
    seed_mapping(page, "default", own=14221)
    page_port = make_interface(page, "Ethernet1", iface_type="1000base-t")
    hidden_port = make_interface(hidden, "Ethernet2", iface_type="1000base-t")
    seed_mapping(hidden_port, "default", own=722, save=True)
    remote_visible = make_device("cable-scope-remote-a")
    remote_hidden = make_device("cable-scope-remote-b")
    make_virtual_chassis("cable-scope-remote-vc", remote_visible, remote_hidden)
    remote_port = make_interface(remote_hidden, "ge-2/0/5", iface_type="1000base-t")
    seed_cables_snapshot(
        page,
        [
            link_row(721, "ge-2/0/5", local_port=page_port.name, remote_hostname=remote_visible.name, id=None),
            link_row(722, "Ethernet7", local_port=hidden_port.name, remote_hostname="unknown-neighbour", id=None),
        ],
        [
            port_row(721, page_port.name, device_id=14221, if_descr=None),
            port_row(722, hidden_port.name, device_id=14221, if_descr=None),
        ],
        server_key="default",
    )
    user = _page_only_user(
        "cable-scope-user",
        page,
        extra=[("view", Interface, None), ("view", Device, {"pk": remote_visible.pk})],
    )
    client.force_login(user)

    html = _cable_tab(client, page)

    for device in (hidden, remote_hidden):
        _assert_hidden(html, device)
    for port in (hidden_port, remote_port):
        assert port.get_absolute_url() not in html
    selects = re.findall(r'<select name="device_selection_[^"]*".*?</select>', html, re.S)
    assert len(selects) == 2
    assert all(f'value="{hidden.pk}"' not in select for select in selects)
    (withheld,) = [select for select in selects if "disabled" in select]
    assert '<option value="" selected>' in withheld
    assert 'name="sync_one"' not in html


def _remote_bound_on_a_hidden_member(tag):
    """Return a row whose remote port is bound on hidden member B while its name points at visible member A."""
    from dcim.models import Cable, Device, Interface

    from netbox_librenms_plugin.tests.conftest import make_interface
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
    from netbox_librenms_plugin.tests.source_snapshot_helpers import link_row, port_row, seed_cables_snapshot

    page = make_device(f"{tag}-page")
    seed_mapping(page, "default", own=14231)
    local = make_interface(page, "Ethernet1", iface_type="1000base-t")
    remote_a = make_device(f"{tag}-remote-a")
    remote_b = make_device(f"{tag}-remote-b")
    make_virtual_chassis(f"{tag}-remote-vc", remote_a, remote_b)
    # The name ge-1/0/5 selects member 1 (A); the stable binding of port 9731 is on B.
    namesake = make_interface(remote_a, "ge-1/0/5", iface_type="1000base-t")
    bound = make_interface(remote_b, "Bound-B", iface_type="1000base-t")
    seed_mapping(bound, "default", own=9731, save=True)
    seed_cables_snapshot(
        page,
        [link_row(731, "ge-1/0/5", local_port=local.name, remote_hostname=remote_a.name, remote_port_id=9731)],
        [port_row(731, local.name, device_id=14231, if_descr=None)],
        server_key="default",
    )
    visible = {"pk__in": [page.pk, remote_a.pk]}
    user = make_user_with_perms(f"{tag}-user", [("view", Device), ("change", Device)], constraints=visible)
    for action, model in (
        ("view", Interface),
        ("change", Interface),
        ("view", Cable),
        ("add", Cable),
        ("change", Cable),
    ):
        user = grant(user, action, model)
    return page, local, remote_a, namesake, user


@pytest.mark.parametrize("seen", [0, 1, 2], ids=["none-visible", "one-visible", "both-visible"])
@pytest.mark.parametrize("match", ["name", "id"])
def test_two_hidden_devices_of_one_neighbour_read_as_a_neighbour_that_netbox_does_not_have(
    client, default_server, match, seen
):
    """A cable row tells that a match is ambiguous only to a user who may see two of the matched devices."""
    from dcim.models import Device, Interface, Site

    from netbox_librenms_plugin.tests.conftest import make_interface
    from netbox_librenms_plugin.tests.source_snapshot_helpers import link_row, port_row, seed_cables_snapshot

    page = make_device(f"twin-page-{match}-{seen}")
    seed_mapping(page, "default", own=14231)
    twins = [make_device(f"twin-{number}-{match}-{seen}") for number in (1, 2)]
    if match == "name":
        other_site = Site.objects.create(name=f"Twin site {seen}", slug=f"twin-site-{seen}")
        Device.objects.filter(pk=twins[1].pk).update(name=twins[0].name, site=other_site)
    else:
        for twin in twins:
            seed_mapping(twin, "default", own=14239)
    neighbours = {731: (twins[0].name, None if match == "name" else 14239), 732: ("absent-neighbour", None)}
    for port in neighbours:
        make_interface(page, f"Ethernet{port}")
    seed_cables_snapshot(
        page,
        [
            link_row(
                port, "ge-0/0/1", local_port=f"Ethernet{port}", remote_hostname=name, remote_device_id=number, id=None
            )
            for port, (name, number) in neighbours.items()
        ],
        [port_row(port, f"Ethernet{port}", device_id=14231, if_descr=None) for port in neighbours],
        neighbour_ports={14239: [port_row(739, "ge-0/0/1", device_id=14239)]} if match == "id" else None,
        server_key="default",
    )
    visible = [("view", Interface, None), ("view", Device, {"pk__in": [twin.pk for twin in twins[:seen]]})]
    client.force_login(_page_only_user(f"twin-user-{match}-{seen}", page, extra=visible))

    html = _cable_tab(client, page)
    shown = re.findall(r'<td[^>]*data-col="cable_status"[^>]*>(.*?)</td>', html, re.S)
    verified = [
        client.post(
            reverse("plugins:netbox_librenms_plugin:verify_cable"),
            data=json.dumps({"device_id": page.pk, "row_id": str(port), "server_key": "default"}),
            content_type="application/json",
        ).json()["formatted_row"]["cable_status"]
        for port in neighbours
    ]

    for ambiguous, absent in (shown, verified):
        assert (ambiguous.strip() == absent.strip()) is (seen < 2)


def test_a_remote_port_bound_on_a_hidden_member_never_resolves_to_a_visible_namesake(client, default_server):
    page, _local, _remote_a, namesake, user = _remote_bound_on_a_hidden_member("cable-remote-bound")
    client.force_login(user)

    html = _cable_tab(client, page)

    assert namesake.get_absolute_url() not in html
    assert 'name="sync_one"' not in html


def test_the_cable_verify_never_resolves_a_hidden_bound_port_to_a_visible_namesake(client, default_server):
    page, _local, remote_a, namesake, user = _remote_bound_on_a_hidden_member("cable-verify-bound")
    client.force_login(user)
    _cable_tab(client, page)

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:verify_cable"),
        data=json.dumps({"device_id": page.pk, "row_id": "731", "server_key": "default"}),
        content_type="application/json",
    )

    assert response.status_code == 200
    row = response.json()["formatted_row"]
    assert row["expected_remote_id"] is None
    assert row["can_create_cable"] is False
    assert namesake.get_absolute_url() not in json.dumps(row)


def test_a_forged_cable_post_cannot_cable_the_visible_namesake_of_a_hidden_bound_port(client, default_server):
    from dcim.models import Cable

    page, local, remote_a, namesake, user = _remote_bound_on_a_hidden_member("cable-remote-forged")
    client.force_login(user)
    _cable_tab(client, page)

    client.post(
        reverse("plugins:netbox_librenms_plugin:sync_device_cables", args=[page.pk]),
        {
            "sync_one": "731",
            "server_key": "default",
            "expected_local_id_731": local.pk,
            "expected_local_device_id_731": page.pk,
            "expected_remote_id_731": namesake.pk,
            "expected_remote_device_id_731": remote_a.pk,
        },
        HTTP_HX_REQUEST="true",
    )

    namesake.refresh_from_db()
    assert namesake.cable_id is None
    assert not Cable.objects.exists()


def _local_bound_on_a_hidden_member(tag):
    """Return a row whose local port is bound on hidden member B while its name points at the visible page member."""
    from dcim.models import Cable, Device, Interface

    from netbox_librenms_plugin.tests.conftest import make_interface
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
    from netbox_librenms_plugin.tests.source_snapshot_helpers import link_row, port_row, seed_cables_snapshot

    page, hidden = _chassis(tag)
    seed_mapping(page, "default", own=14261)
    # The name Gi1/0/5 selects member 1 (the page); the stable binding of port 751 is on B.
    namesake = make_interface(page, "Gi1/0/5", iface_type="1000base-t")
    bound = make_interface(hidden, "Gi2/0/9", iface_type="1000base-t")
    seed_mapping(bound, "default", own=751, save=True)
    remote = make_device(f"{tag}-remote")
    remote_port = make_interface(remote, "Ethernet9", iface_type="1000base-t")
    seed_cables_snapshot(
        page,
        [link_row(751, remote_port.name, local_port="Gi1/0/5", remote_hostname=remote.name)],
        [port_row(751, "Gi1/0/5", device_id=14261, if_descr=None)],
        server_key="default",
    )
    user = make_user_with_perms(
        f"{tag}-user", [("view", Device), ("change", Device)], constraints={"pk__in": [page.pk, remote.pk]}
    )
    for action, model in (
        ("view", Interface),
        ("change", Interface),
        ("view", Cable),
        ("add", Cable),
        ("change", Cable),
    ):
        user = grant(user, action, model)
    return page, namesake, remote, remote_port, user


def test_the_cable_verify_never_moves_a_hidden_bound_local_port_to_a_visible_namesake(client, default_server):
    page, namesake, _remote, _remote_port, user = _local_bound_on_a_hidden_member("cable-local-verify")
    client.force_login(user)
    _cable_tab(client, page)

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:verify_cable"),
        data=json.dumps({"device_id": page.pk, "row_id": "751", "server_key": "default"}),
        content_type="application/json",
    )

    assert response.status_code == 200
    row = response.json()["formatted_row"]
    assert row["expected_local_id"] is None
    assert row["can_create_cable"] is False
    assert namesake.get_absolute_url() not in json.dumps(row)


def test_a_forged_member_selection_cannot_cable_the_namesake_of_a_hidden_bound_local_port(client, default_server):
    from dcim.models import Cable

    page, namesake, remote, remote_port, user = _local_bound_on_a_hidden_member("cable-local-forged")
    client.force_login(user)
    _cable_tab(client, page)

    client.post(
        reverse("plugins:netbox_librenms_plugin:sync_device_cables", args=[page.pk]),
        {
            "sync_one": "751",
            "server_key": "default",
            "device_selection_751": page.pk,
            "expected_local_id_751": namesake.pk,
            "expected_local_device_id_751": page.pk,
            "expected_remote_id_751": remote_port.pk,
            "expected_remote_device_id_751": remote.pk,
        },
        HTTP_HX_REQUEST="true",
    )

    namesake.refresh_from_db()
    assert namesake.cable_id is None
    assert not Cable.objects.exists()


def test_a_forged_cable_post_cannot_cable_a_local_interface_that_the_user_cannot_view(client, default_server):
    """The user may neither view nor change the bound local interface: no cable reaches it."""
    from dcim.models import Cable, Device, Interface

    from netbox_librenms_plugin.tests.conftest import make_interface
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
    from netbox_librenms_plugin.tests.source_snapshot_helpers import link_row, port_row, seed_cables_snapshot

    page = make_device("cable-hidden-local-page")
    seed_mapping(page, "default", own=14241)
    hidden = make_interface(page, "private-uplink", iface_type="1000base-t")
    seed_mapping(hidden, "default", own=741, save=True)
    remote = make_device("cable-hidden-local-remote")
    remote_port = make_interface(remote, "Ethernet9", iface_type="1000base-t")
    seed_cables_snapshot(
        page,
        [link_row(741, remote_port.name, local_port="uplink", remote_hostname=remote.name)],
        [port_row(741, "uplink", device_id=14241, if_descr=None)],
        server_key="default",
    )
    user = make_user_with_perms("cable-hidden-local-user", [("view", Device), ("change", Device)])
    for action, model, constraints in (
        ("view", Interface, {"name__startswith": "Eth"}),
        ("change", Interface, {"name__startswith": "Eth"}),
        ("view", Cable, None),
        ("add", Cable, None),
        ("change", Cable, None),
    ):
        user = grant(user, action, model, constraints=constraints)
    client.force_login(user)

    html = _cable_tab(client, page)
    client.post(
        reverse("plugins:netbox_librenms_plugin:sync_device_cables", args=[page.pk]),
        {
            "sync_one": "741",
            "server_key": "default",
            "expected_local_id_741": hidden.pk,
            "expected_local_device_id_741": page.pk,
            "expected_remote_id_741": remote_port.pk,
            "expected_remote_device_id_741": remote.pk,
        },
        HTTP_HX_REQUEST="true",
    )

    assert hidden.get_absolute_url() not in html
    hidden.refresh_from_db()
    assert hidden.cable_id is None
    assert not Cable.objects.exists()


@pytest.mark.parametrize("view_interfaces", [True, False], ids=["hidden_member", "hidden_interface"])
def test_the_interface_delete_refuses_an_interface_the_user_cannot_view(client, view_interfaces):
    from dcim.models import Interface

    from netbox_librenms_plugin.tests.conftest import make_interface

    page, hidden = _chassis(f"delete-scope-{view_interfaces}")
    target = make_interface(hidden if view_interfaces else page, "Gi9/0/1", iface_type="1000base-t")
    # The delete grant covers every interface; only the view scope hides the target.
    extra = [("delete", Interface, None)]
    if view_interfaces:
        extra.append(("view", Interface, None))
    else:
        extra.append(("view", Interface, {"pk__in": [0]}))
    client.force_login(_page_only_user(f"delete-scope-user-{view_interfaces}", page, extra=extra))

    response = client.post(
        reverse(
            "plugins:netbox_librenms_plugin:delete_netbox_interfaces",
            kwargs={"object_type": "device", "object_id": page.pk},
        ),
        {"interface_ids": [str(target.pk)]},
    )

    assert Interface.objects.filter(pk=target.pk).exists()
    body = response.content.decode()
    assert target.name not in body
    assert hidden.name not in body


@pytest.mark.parametrize("hidden_by", ["owner", "interface"])
def test_the_vm_interface_delete_answers_a_hidden_interface_as_a_missing_one(client, hidden_by):
    from virtualization.models import VirtualMachine, VMInterface

    from netbox_librenms_plugin.tests.conftest import make_vm

    page = make_vm(f"vm-delete-scope-page-{hidden_by}")
    other = make_vm(f"vm-delete-scope-other-{hidden_by}")
    target = VMInterface.objects.create(virtual_machine=other, name=f"private-uplink-{hidden_by}")
    user = make_user_with_perms(
        f"vm-delete-scope-user-{hidden_by}",
        [("view", VirtualMachine)],
        constraints={"pk__in": [page.pk, other.pk] if hidden_by == "interface" else [page.pk]},
    )
    user = grant(user, "delete", VMInterface)
    user = grant(user, "view", VMInterface, constraints={"pk__in": [0]} if hidden_by == "interface" else None)
    client.force_login(user)

    response = client.post(
        reverse(
            "plugins:netbox_librenms_plugin:delete_netbox_interfaces",
            kwargs={"object_type": "virtualmachine", "object_id": page.pk},
        ),
        {"interface_ids": [str(target.pk)]},
    )

    assert VMInterface.objects.filter(pk=target.pk).exists()
    body = response.content.decode()
    assert target.name not in body
    assert other.name not in body


def test_a_cable_row_cannot_be_moved_onto_a_member_the_user_cannot_view():
    from types import SimpleNamespace

    from netbox_librenms_plugin.views.sync.cables import SyncCablesView

    page, hidden = _chassis("cable-target-scope")
    sync = object.__new__(SyncCablesView)
    sync.request = SimpleNamespace(user=_page_only_user("cable-target-scope-user", page))
    sync._initial_device = page

    assert sync._selected_device_is_in_page_context(page.pk)
    assert not sync._selected_device_is_in_page_context(hidden.pk)


@pytest.mark.parametrize("action", ["view", "change"])
def test_a_view_or_a_change_grant_shows_an_object_through_the_view_scope(action):
    """NetBox's edit form shows an object to a change holder, so the view scope treats both grants alike."""
    from dcim.models import Device
    from ipam.models import VRF, IPAddress

    from netbox_librenms_plugin.sync_view_scope import SyncViewScope, Visible, address_key
    from netbox_librenms_plugin.tests.conftest import make_ip

    page, member = _chassis(f"display-grant-{action}")
    vrf = VRF.objects.create(name=f"display-grant-{action}")
    address = make_ip(f"198.18.{150 + (action == 'change')}.10/24")
    user = make_user_with_perms(f"display-grant-{action}-user", [("view", Device)], constraints={"pk": page.pk})
    user = grant(user, action, Device, constraints={"pk": member.pk})
    user = grant(user, action, VRF, constraints={"pk": vrf.pk})
    user = grant(user, action, IPAddress, constraints={"pk": address.pk})

    scope = SyncViewScope.for_request(user, page)

    assert scope.chassis.visible_ids == {page.pk, member.pk}
    assert isinstance(scope.owner(Device, member.pk), Visible)
    assert scope.vrf(vrf.pk) == vrf
    state = scope.address_states([address.address])[address_key(address.address)]
    assert (state.visible, state.blocked) == ((address,), False)


def test_the_interface_rows_follow_a_change_grant_that_a_related_object_moves(client, default_server):
    """A member shown only through a change grant leaves the rows when a related edit moves it out of that grant."""
    from dcim.models import Device, Interface
    from tenancy.models import Tenant

    from netbox_librenms_plugin.tests.conftest import make_interface
    from netbox_librenms_plugin.tests.source_snapshot_helpers import seed_interfaces_snapshot

    page, member = _chassis("iface-change-member")
    tenant = Tenant.objects.create(name="Change Scope Tenant", slug="change-scope-tenant")
    member.tenant = tenant
    member.save()
    seed_mapping(page, "default", own=14281)
    bound = make_interface(member, "Ethernet9", iface_type="1000base-t")
    seed_mapping(bound, "default", own=951, save=True)
    seed_interfaces_snapshot(page, [_interface_port(951, "Ethernet9")], server_key="default")
    user = make_user_with_perms("iface-change-member-user", [("view", Interface)])
    user = grant(user, "view", Device, constraints={"pk": page.pk})
    client.force_login(grant(user, "change", Device, constraints={"tenant__name": tenant.name}))

    shown = _table_rows(_interface_tab(client, page), "data-port-id")[951]
    # The edit changes no device, interface or grant row: only the tenant that the grant reads.
    Tenant.objects.filter(pk=tenant.pk).update(name="Renamed Scope Tenant")
    withheld = _table_rows(_interface_tab(client, page), "data-port-id")[951]

    assert f'value="{member.pk}" selected' in shown
    assert 'name="sync_one"' in shown
    assert f'value="{member.pk}"' not in withheld
    assert '<option value="" selected>' in withheld
    assert 'name="sync_one"' not in withheld


@pytest.mark.parametrize("manufacturer_grant", [None, "view", "change"])
def test_the_platform_modal_lists_only_the_manufacturers_that_the_user_may_see(client, servers, manufacturer_grant):
    from dcim.models import Manufacturer

    page = make_device(f"platform-vendors-{manufacturer_grant}")
    seed_mapping(page, "primary", own=14291)
    _register(servers.primary, 14291)
    shown = Manufacturer.objects.create(name=f"Shown Vendor {manufacturer_grant}", slug=f"shown-{manufacturer_grant}")
    Manufacturer.objects.create(name=f"Hidden Vendor {manufacturer_grant}", slug=f"hidden-{manufacturer_grant}")
    user = _page_only_user(f"platform-vendors-{manufacturer_grant}-user", page)
    if manufacturer_grant:
        user = grant(user, manufacturer_grant, Manufacturer, constraints={"pk": shown.pk})
    client.force_login(user)

    response = client.get(_sync_url(page), {"server_key": "primary"})

    assert response.status_code == 200
    assert list(response.context["manufacturers"]) == ([shown] if manufacturer_grant else [])


@pytest.mark.parametrize("endpoint", ["verify_interface", "verify_cable"])
def test_a_verify_accepts_a_member_that_the_user_may_only_change(client, default_server, endpoint):
    """The member selector offers a change-only member, so the verify of that selection reads it too."""
    from dcim.models import Device, Interface

    from netbox_librenms_plugin.tests.source_snapshot_helpers import (
        link_row,
        port_row,
        seed_cables_snapshot,
        seed_interfaces_snapshot,
    )

    page, member = _chassis(f"verify-change-member-{endpoint}")
    seed_mapping(page, "default", own=14301)
    seed_interfaces_snapshot(page, [_interface_port(960, "Ethernet2/1")], server_key="default")
    seed_cables_snapshot(
        page,
        [link_row(960, "Ethernet9", local_port="Ethernet2/1", remote_hostname="far-end")],
        [port_row(960, "Ethernet2/1", device_id=14301, if_descr=None)],
        server_key="default",
    )
    user = make_user_with_perms(f"verify-change-member-{endpoint}-user", [("view", Interface)])
    user = grant(user, "view", Device, constraints={"pk": page.pk})
    client.force_login(grant(user, "change", Device, constraints={"pk__in": [page.pk, member.pk]}))
    body = {"device_id": member.pk, "origin_device_id": page.pk, "server_key": "default"}
    body.update({"port_id": 960} if endpoint == "verify_interface" else {"row_id": "960"})

    response = client.post(
        reverse(f"plugins:netbox_librenms_plugin:{endpoint}"), data=json.dumps(body), content_type="application/json"
    )

    assert response.status_code == 200, response.content.decode()


def test_the_relationship_context_keeps_a_member_that_the_user_may_only_change(default_server):
    """A proposed LAG on a change-only member stays a relationship target, as the table shows it."""
    from dcim.models import Device, Interface

    from netbox_librenms_plugin.interface_relationships import build_candidate_relationship_context
    from netbox_librenms_plugin.tests.conftest import make_interface

    page, member = _chassis("relationship-change-member")
    lag = make_interface(member, "Port-Channel5", iface_type="lag")
    seed_mapping(lag, "default", own=970, save=True)
    user = make_user_with_perms("relationship-change-member-user", [("view", Interface), ("change", Interface)])
    user = grant(user, "view", Device, constraints={"pk": page.pk})
    user = grant(user, "change", Device, constraints={"pk__in": [page.pk, member.pk]})

    # An interface of the page already sits in the LAG, so the LAG is also an existing target.
    source = make_interface(page, "Gi1/0/5", iface_type="1000base-t")
    source.lag = lag
    source.save()
    seed_mapping(source, "default", own=971, save=True)

    context = build_candidate_relationship_context(page, "default", user, True, {970}, {lag.name})
    targets_only = build_candidate_relationship_context(page, "default", user, True, {971}, {source.name})

    assert member.pk in context.actionable_owner_ids
    assert lag.pk in context.viewable_interface_ids
    assert lag.pk in context.changeable_interface_ids
    # The LAG is not a candidate here: only the existing-target read can show it.
    assert lag.pk in targets_only.viewable_interface_ids


def test_the_interface_delete_removes_an_interface_that_the_user_may_delete_and_change(client):
    """A change grant shows the interface, so delete and change without view still delete it."""
    from dcim.models import Interface

    from netbox_librenms_plugin.tests.conftest import make_interface

    page = make_device("delete-change-only-page")
    target = make_interface(page, "Gi9/0/2", iface_type="1000base-t")
    extra = [("delete", Interface, None), ("change", Interface, None), ("view", Interface, {"pk__in": [0]})]
    client.force_login(_page_only_user("delete-change-only-user", page, extra=extra))

    response = client.post(
        reverse(
            "plugins:netbox_librenms_plugin:delete_netbox_interfaces",
            kwargs={"object_type": "device", "object_id": page.pk},
        ),
        {"interface_ids": [str(target.pk)]},
    )

    assert not Interface.objects.filter(pk=target.pk).exists(), response.content.decode()


def _change_only_member_user(username, page, member, *grants):
    """Return a user who sees *page* through a view grant and *member* only through a change grant."""
    from dcim.models import Device

    user = make_user_with_perms(username, [("view", Device)], constraints={"pk": page.pk})
    user = grant(user, "change", Device, constraints={"pk__in": [page.pk, member.pk]})
    for action, model in grants:
        user = grant(user, action, model)
    return user


def test_the_interface_sync_writes_on_a_member_that_the_user_may_only_change(client, default_server):
    from dcim.models import Interface

    from netbox_librenms_plugin.tests.source_snapshot_helpers import seed_interfaces_snapshot

    page, member = _chassis("sync-change-member-interface")
    seed_mapping(page, "default", own=14311)
    seed_interfaces_snapshot(page, [_interface_port(961, "Ethernet2/1")], server_key="default")
    client.force_login(
        _change_only_member_user(
            "sync-change-member-interface-user", page, member, ("add", Interface), ("change", Interface)
        )
    )

    client.post(
        reverse(
            "plugins:netbox_librenms_plugin:sync_selected_interfaces",
            kwargs={"object_type": "device", "object_id": page.pk},
        ),
        {
            "server_key": "default",
            "interface_name_field": "ifName",
            "select": "961",
            "device_selection_961": member.pk,
        },
    )

    assert Interface.objects.get(name="Ethernet2/1").device == member


def test_the_relationship_sync_links_interfaces_of_a_member_that_the_user_may_only_change(client, default_server):
    from dcim.models import Interface

    from netbox_librenms_plugin.tests.conftest import make_interface
    from netbox_librenms_plugin.tests.source_snapshot_helpers import port_pair, seed_interfaces_snapshot

    page, member = _chassis("sync-change-member-lag")
    seed_mapping(page, "default", own=14312)
    port = make_interface(member, "Ethernet2/1", iface_type="1000base-t")
    lag = make_interface(member, "Port-Channel5", iface_type="lag")
    seed_mapping(port, "default", own=962, save=True)
    seed_mapping(lag, "default", own=963, save=True)
    seed_interfaces_snapshot(
        page,
        [_interface_port(962, port.name), _interface_port(963, lag.name, if_type="ieee8023adLag")],
        port_stack=[port_pair(962, 963)],
        server_key="default",
    )
    client.force_login(
        _change_only_member_user(
            "sync-change-member-lag-user", page, member, ("view", Interface), ("change", Interface)
        )
    )

    response = client.post(
        reverse(
            "plugins:netbox_librenms_plugin:sync_interface_lag",
            kwargs={"object_type": "device", "object_id": member.pk},
        ),
        {"port_id": "962", "lag_port_id": "963", "server_key": "default"},
    )

    assert response.status_code == 200, response.content.decode()
    port.refresh_from_db()
    assert port.lag == lag


def test_the_cable_sync_cables_a_selected_member_that_the_user_may_only_change(client, default_server):
    from dcim.models import Cable, Device, Interface

    from netbox_librenms_plugin.tests.conftest import make_interface
    from netbox_librenms_plugin.tests.source_snapshot_helpers import link_row, port_row, seed_cables_snapshot

    page, member = _chassis("sync-change-member-cable")
    seed_mapping(page, "default", own=14313)
    local = make_interface(member, "Ethernet2/1", iface_type="1000base-t")
    remote_port = make_interface(make_device("sync-change-member-cable-far"), "Ethernet9", iface_type="1000base-t")
    remote = remote_port.device
    seed_cables_snapshot(
        page,
        [link_row(964, remote_port.name, local_port=local.name, remote_hostname=remote.name)],
        [port_row(964, local.name, device_id=14313, if_descr=None)],
        server_key="default",
    )
    user = _change_only_member_user(
        "sync-change-member-cable-user",
        page,
        member,
        *((action, model) for model in (Interface, Cable) for action in ("view", "add", "change")),
    )
    client.force_login(grant(user, "view", Device, constraints={"pk": remote.pk}))

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:sync_device_cables", args=[page.pk]),
        {
            "sync_one": "964",
            "server_key": "default",
            "device_selection_964": member.pk,
            "expected_local_id_964": local.pk,
            "expected_local_device_id_964": member.pk,
            "expected_remote_id_964": remote_port.pk,
            "expected_remote_device_id_964": remote.pk,
        },
        HTTP_HX_REQUEST="true",
    )

    local.refresh_from_db()
    remote_port.refresh_from_db()
    assert local.cable_id is not None and local.cable_id == remote_port.cable_id, response.content.decode()


@pytest.mark.parametrize("action", ["vlan-verify", "vlan-overrides", "picker", "create"])
def test_an_action_of_a_member_row_accepts_a_member_that_the_user_may_only_change(client, default_server, action):
    """The verify answers with the actions of the selected member, so each of them reads the member in the same scope."""
    from dcim.models import Cable, Device, Interface
    from ipam.models import VLAN, VLANGroup

    from netbox_librenms_plugin.tests.conftest import make_interface
    from netbox_librenms_plugin.tests.source_snapshot_helpers import (
        link_row,
        port_row,
        seed_cables_snapshot,
        seed_interfaces_snapshot,
    )

    page, member = _chassis(f"action-change-member-{action}")
    remote = make_device(f"action-change-member-{action}-far")
    seed_mapping(page, "default", own=14321)
    seed_mapping(remote, "default", own=14322)
    local = make_interface(member, "Ethernet2/1", iface_type="1000base-t")
    seed_interfaces_snapshot(page, [_interface_port(965, "Ethernet2/1")], server_key="default")
    seed_cables_snapshot(
        page,
        [link_row(965, "Ethernet9", local_port="Ethernet2/1", remote_port_id=9965, remote_hostname=remote.name)],
        [port_row(965, "Ethernet2/1", device_id=14321, if_descr=None)],
        {14322: [port_row(9965, "Ethernet9", device_id=14322, if_descr=None)]},
        server_key="default",
    )
    grants = [(verb, model) for model in (Interface, Cable) for verb in ("view", "add", "change")]
    user = _change_only_member_user(
        f"action-change-member-{action}-user", page, member, *grants, ("view", VLAN), ("view", VLANGroup)
    )
    client.force_login(grant(user, "view", Device, constraints={"pk": remote.pk}))
    base, row = (
        "plugins:netbox_librenms_plugin",
        {"row_id": "965", "server_key": "default", "expected_local_id": local.pk},
    )

    if action == "vlan-verify":
        body = {"device_id": member.pk, "interface_name": "Ethernet2/1", "vlan_type": "U", "vid": "10"}
        response = client.post(reverse(f"{base}:verify_vlan_group"), json.dumps(body), content_type="application/json")
    elif action == "vlan-overrides":
        body = {"device_id": member.pk, "vid_group_map": {"10": ""}, "server_key": "default"}
        url = reverse(f"{base}:save_vlan_group_overrides")
        response = client.post(url, json.dumps(body), content_type="application/json")
    else:
        response = client.get(reverse(f"{base}:cable_remote_{action}", args=[member.pk]), row)

    assert response.status_code == 200, response.content.decode()


def test_the_rebind_of_a_verified_row_binds_an_interface_of_a_member_that_the_user_may_only_change(
    client, default_server
):
    """The verify of a change-only member gives a Rebind button whose URL names that member."""
    from dcim.models import Interface

    from netbox_librenms_plugin.server_mappings import read_mapping
    from netbox_librenms_plugin.tests.conftest import make_interface
    from netbox_librenms_plugin.tests.source_snapshot_helpers import seed_interfaces_snapshot

    page, member = _chassis("rebind-change-member")
    seed_mapping(page, "default", own=14331)
    holder = make_interface(member, "Ethernet2/1", iface_type="1000base-t")
    seed_mapping(holder, "default", own=9966, save=True)
    seed_interfaces_snapshot(page, [_interface_port(966, "Ethernet2/1")], server_key="default")
    client.force_login(
        _change_only_member_user("rebind-change-member-user", page, member, ("view", Interface), ("change", Interface))
    )
    body = {
        "device_id": member.pk,
        "origin_device_id": page.pk,
        "server_key": "default",
        "port_id": 966,
        "interface_name_field": "ifName",
    }
    verified = client.post(
        reverse("plugins:netbox_librenms_plugin:verify_interface"), json.dumps(body), content_type="application/json"
    )
    rebind_url = reverse(
        "plugins:netbox_librenms_plugin:rebind_interface_port",
        kwargs={"object_type": "device", "object_id": member.pk},
    )
    assert rebind_url in json.dumps(verified.json())

    rebound = client.post(
        f"{rebind_url}?interface_name_field=ifName",
        {"server_key": "default", "rebind_one": "966", "rebind_expected_port_966": "9966"},
        follow=True,
    )

    # The redirect ends on the sync page of the member, which the user may see too.
    assert rebound.status_code == 200
    holder.refresh_from_db()
    assert read_mapping(holder).own_id("default") == 966


def test_the_bay_mapping_of_a_member_row_accepts_a_member_that_the_user_may_only_change(client):
    from dcim.models import ModuleBay

    from netbox_librenms_plugin.models import ModuleBayMapping
    from netbox_librenms_plugin.tests.conftest import make_module_bay

    page, member = _chassis("bay-map-change-member")
    make_module_bay(member, "RE0")
    client.force_login(
        _change_only_member_user(
            "bay-map-change-member-user", page, member, ("view", ModuleBay), ("add", ModuleBayMapping)
        )
    )
    url = reverse("plugins:netbox_librenms_plugin:add_bay_template", args=[member.pk])
    row = {"mode": "map_existing", "librenms_name": "Routing Engine 0", "librenms_class": "module"}

    opened = client.get(url, row)
    client.post(url, {**row, "name": "RE0", "mapping_kind": "exact"})

    assert opened.context["available_bay_names"] == ["RE0"]
    assert ModuleBayMapping.objects.get().netbox_bay_name == "RE0"


@pytest.mark.parametrize("grant_on_type", ["view", "change", None])
def test_the_model_fix_opens_and_posts_for_a_module_type_that_the_user_may_see(client, grant_on_type):
    from dcim.models import Device, ModuleBay, ModuleBayTemplate, ModuleType

    from netbox_librenms_plugin.tests.conftest import make_module_type

    page = make_device("fix-model-page")
    module_type = make_module_type("FIX-MODEL")
    user = make_user_with_perms("fix-model-user", [("view", Device), ("add", ModuleBay), ("add", ModuleBayTemplate)])
    if grant_on_type is not None:
        user = grant(user, grant_on_type, ModuleType)
    client.force_login(user)
    url = reverse("plugins:netbox_librenms_plugin:add_bay_template", args=[page.pk])
    target = {"target_kind": "module_type", "target_pk": module_type.pk, "name": "PIC 0"}

    opened = client.get(url, target)
    client.post(url, target)

    assert opened.status_code == (404 if grant_on_type is None else 200)
    assert ModuleBayTemplate.objects.filter(module_type=module_type, name="PIC 0").exists() is (
        grant_on_type is not None
    )


@pytest.mark.parametrize("limited", ["bay", "template", "mapping", None])
def test_the_model_fix_writes_nothing_outside_the_add_constraints(client, limited):
    """The template of a device type also adds a bay to each device of the type, and maybe a bay mapping."""
    from dcim.models import Device, DeviceType, ModuleBay, ModuleBayTemplate

    from netbox_librenms_plugin.models import ModuleBayMapping

    page = make_device("fix-model-add-scope")
    other = make_device("fix-model-add-scope-other")
    other.device_type = page.device_type
    other.save()
    user = make_user_with_perms("fix-model-add-scope-user", [("view", Device), ("view", DeviceType)])
    constraints = {"bay": {"device_id": page.pk}, "template": {"name": "Other"}, "mapping": {"librenms_name": "Other"}}
    for kind, model in (("bay", ModuleBay), ("template", ModuleBayTemplate), ("mapping", ModuleBayMapping)):
        user = grant(user, "add", model, constraints=constraints[kind] if kind == limited else None)
    client.force_login(user)

    client.post(
        reverse("plugins:netbox_librenms_plugin:add_bay_template", args=[page.pk]),
        {
            "target_kind": "device_type",
            "target_pk": page.device_type.pk,
            "name": "Fan Tray 9",
            "librenms_name": "FT-9",
            "librenms_class": "fan",
            "also_create_mapping": "1",
        },
    )

    written = (
        ModuleBay.objects.filter(device__in=[page, other]).count(),
        ModuleBayTemplate.objects.count(),
        ModuleBayMapping.objects.count(),
    )
    assert written == ((2, 1, 1) if limited is None else (0, 0, 0))


def test_the_bay_mapping_of_a_row_is_not_saved_outside_the_add_constraints(client):
    from dcim.models import Device, ModuleBay

    from netbox_librenms_plugin.models import ModuleBayMapping
    from netbox_librenms_plugin.tests.conftest import make_module_bay

    page = make_device("bay-map-add-scope")
    make_module_bay(page, "RE0")
    user = make_user_with_perms("bay-map-add-scope-user", [("view", Device), ("view", ModuleBay)])
    client.force_login(grant(user, "add", ModuleBayMapping, constraints={"netbox_bay_name": "RE1"}))

    client.post(
        reverse("plugins:netbox_librenms_plugin:add_bay_template", args=[page.pk]),
        {"mode": "map_existing", "librenms_name": "Routing Engine 0", "name": "RE0", "mapping_kind": "exact"},
    )

    assert not ModuleBayMapping.objects.exists()


def test_a_card_of_a_hidden_member_does_not_name_the_module_that_holds_its_serial(client, default_server, settings):
    """A card moved to a member that the user may not view, and NetBox still has it in its old bay."""
    from dcim.models import Module, ModuleBay, ModuleType

    from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays
    from netbox_librenms_plugin.tests.view_test_helpers import stack_inventory

    page = make_device_with_module_bays("card-moved-page", ["Slot 1"], serial="CARD-MOVED-PAGE")
    hidden = make_device_with_module_bays("card-moved-hidden", ["Slot 1"], serial="CARD-MOVED-HIDDEN")
    make_virtual_chassis("card-moved-vc", page, hidden)
    seed_mapping(page, "default", own=14241)
    module = install_module(page, "Slot 1", "MOVED-CARD", serial="MOVED-CARD-SN-1")
    card = {
        "entPhysicalIndex": 21,
        "entPhysicalClass": "module",
        "entPhysicalName": "Slot 1",
        "entPhysicalModelName": "MOVED-CARD",
        "entPhysicalSerialNum": module.serial,
        "entPhysicalContainedIn": 0,
    }
    with librenms_mock_server() as server:
        _serve_default(settings, server)
        server.inventory_response(14241, stack_inventory([card], [page, hidden], on_member={21: hidden.vc_position}))
        server.register("/api/v0/devices/14241/transceivers", {"status": "ok", "transceivers": []})
        server.register("/api/v0/devices/14241/ports", {"status": "ok", "ports": []})
        views = [("view", model, None) for model in (Module, ModuleBay, ModuleType)]
        client.force_login(_page_only_user("card-moved-user", page, extra=views))

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:device_module_sync", args=[page.pk]),
            {"server_key": "default"},
            HTTP_HX_REQUEST="true",
        )

    assert response.status_code == 200
    (row,) = re.findall(r'<tr[^>]*data-ent-index="21".*?</tr>', response.content.decode(), re.S)
    assert module.get_absolute_url() not in row
    assert "<form" not in row
    _assert_hidden(response.content.decode(), hidden)


@pytest.mark.parametrize("page_name", ["sync", "banner"])
@pytest.mark.parametrize("view_elsewhere", [True, False])
def test_a_page_opens_for_a_change_only_object_when_the_user_may_view_the_model(
    client, default_server, page_name, view_elsewhere
):
    """Each tab request needs the view permission of the model, so the page needs it too."""
    from dcim.models import Device

    page = make_device("page-change-only")
    user = make_user_with_perms("page-change-only-user", [("change", Device)], constraints={"pk": page.pk})
    if view_elsewhere:
        user = grant(user, "view", Device, constraints={"pk": 0})
    client.force_login(user)
    name, args = (
        ("device_librenms_sync", [page.pk]) if page_name == "sync" else ("identity_banner", ["device", page.pk])
    )

    response = client.get(reverse(f"plugins:netbox_librenms_plugin:{name}", args=args))

    assert response.status_code == (200 if view_elsewhere else 404)


@pytest.mark.parametrize(
    "name",
    ["device_interface_sync", "device_ipaddress_sync", "device_vlan_sync", "device_module_sync"],
)
def test_a_tab_refresh_needs_the_view_permission_of_the_model(client, default_server, name):
    from dcim.models import Device

    page = make_device("refresh-change-only")
    client.force_login(make_user_with_perms("refresh-change-only-user", [("change", Device)]))

    response = client.post(
        reverse(f"plugins:netbox_librenms_plugin:{name}", args=[page.pk]),
        {"server_key": "unknown"},
        HTTP_HX_REQUEST="true",
    )

    assert response.status_code == 404


@pytest.mark.parametrize("name", ["capture_data_shape", "update_device_location", "move_chassis_mappings"])
def test_an_action_of_the_page_accepts_a_device_that_the_user_may_only_change(client, default_server, name):
    from dcim.models import Device

    page = make_device("action-change-only")
    user = make_user_with_perms("action-change-only-user", [("change", Device)], constraints={"pk": page.pk})
    client.force_login(grant(user, "view", Device, constraints={"pk": 0}))
    url = reverse(f"plugins:netbox_librenms_plugin:{name}", args=[page.pk])

    # An unknown server ends the request before LibreNMS is read.
    send = client.get if name == "capture_data_shape" else client.post
    response = send(url, {"server_key": "unknown"})

    assert response.status_code == (200 if name == "capture_data_shape" else 302)


def test_the_platform_create_takes_a_manufacturer_that_the_user_may_only_change(client, servers):
    """The modal offers a change-only manufacturer, so the create accepts it."""
    from dcim.models import Manufacturer, Platform

    page = make_device("platform-change-vendor")
    vendor = page.device_type.manufacturer
    seed_mapping(page, "primary", own=14341)
    servers.primary.register_device_row(14341, 14341, os="vendoros", version="1.0", hostname="lnms-14341")
    user = _page_only_user("platform-change-vendor-user", page)
    user = grant(user, "add", Platform)
    client.force_login(grant(user, "change", Manufacturer, constraints={"pk": vendor.pk}))

    client.post(
        reverse("plugins:netbox_librenms_plugin:create_and_assign_platform", args=[page.pk]),
        {
            "server_key": "primary",
            "platform_name": "Vendor OS",
            "manufacturer": vendor.pk,
            "librenms_os": "vendoros",
            "librenms_version": "1.0",
        },
    )

    assert Platform.objects.get(name="Vendor OS").manufacturer == vendor


def test_the_platform_row_counts_a_member_that_the_user_may_only_change(client, servers):
    """The sync writes every member, so a change-only member that differs keeps the chassis from "synced"."""
    from dcim.models import Platform

    page, member = _chassis("platform-change-member")
    platform = Platform.objects.create(name="vendoros", slug="vendoros")
    page.platform = platform
    page.save()
    seed_mapping(page, "primary", own=14351)
    _register(servers.primary, 14351, inventory=_stack(page.serial, member.serial))
    servers.primary.register_device_row(14351, 14351, os="vendoros", version="1.0", hostname="lnms-14351")
    client.force_login(_change_only_member_user("platform-change-member-user", page, member, ("view", Platform)))

    info = client.get(_sync_url(page), {"server_key": "primary"}).context["platform_info"]

    assert info["assessment"].state == "current"
    assert (info["chassis_members"], info["chassis_pending"]) == (2, 1)


def test_the_merge_winner_is_read_and_checked_in_one_query():
    """A rename after a separate scope check would show the new name of a winner that the user may not see now."""
    from dcim.models import Device
    from django.db import connection

    from netbox_librenms_plugin.utils import build_migrated_context

    winner, donor = make_device("winner-shown-name"), make_device("winner-race-donor")
    seed_mapping(donor, "default", migrated_to=winner.pk)
    user = make_user_with_perms("winner-race-user", [("view", Device)], constraints={"name": winner.name})
    context = build_migrated_context(donor, "default", user=user)

    def rename_after_a_device_read(execute, sql, params, many, wrapper_context):
        result = execute(sql, params, many, wrapper_context)
        if sql.startswith("SELECT") and 'FROM "dcim_device"' in sql:
            with connection.cursor() as cursor:
                cursor.execute("UPDATE dcim_device SET name = 'winner-hidden-name' WHERE id = %s", [winner.pk])
        return result

    with connection.execute_wrapper(rename_after_a_device_read):
        shown = context["migrated_to_winner"]
        assert not shown or shown.name == "winner-shown-name"
