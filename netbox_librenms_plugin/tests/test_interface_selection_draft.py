"""
The Interfaces tab on the user's selection draft: the commands, the row read, the dialogs, and the submits that read it.

Each test seeds an interfaces snapshot and drives the real endpoints with a signed-in client; the NetBox
interfaces, the VLANs and the object permissions are real.
"""

import json
import re
from html import unescape

import pytest
from dcim.models import Device, Interface, Site
from django.contrib.auth import get_user
from django.db import DatabaseError, connection
from django.test import Client
from django.urls import reverse
from ipam.models import VLAN, VLANGroup
from virtualization.models import VirtualMachine

from netbox_librenms_plugin import source_cache
from netbox_librenms_plugin.acquisition.registry import Resource
from netbox_librenms_plugin.assessment.interfaces import TARGET_UNAVAILABLE_REASON
from netbox_librenms_plugin.assessment.vlans import GLOBAL, scope_choice
from netbox_librenms_plugin.mapping_owner import NO_MASTER_MESSAGE
from netbox_librenms_plugin.models import InterfaceTypeMapping
from netbox_librenms_plugin.server_mappings import read_mapping
from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab, SyncTabState
from netbox_librenms_plugin.sync_rows import hidden_digest, signed_operation
from netbox_librenms_plugin.tests._html_helpers import open_tags
from netbox_librenms_plugin.tests.conftest import (
    configure_default_librenms_server,
    make_device,
    make_interface,
    make_superuser,
    make_virtual_chassis_members,
    make_vm,
)
from netbox_librenms_plugin.tests.interface_sync_post_helpers import (
    SERVER_KEY,
    answered,
    bound_interface,
    check_rows,
    choose_member,
    choose_vlans,
    dialog_url,
    interface_tab,
    post_draft_command,
    post_interface_sync,
    select_interfaces,
    set_auto_select,
    submit_interfaces,
    sync_interface_row,
    sync_port,
    written_port_ids,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.source_snapshot_helpers import port_pair, port_vlans, seed_interfaces_snapshot
from netbox_librenms_plugin.tests.view_test_helpers import (
    answers_in_place,
    draft_state,
    grant,
    make_user_with_perms,
    row_action_fields,
)
from netbox_librenms_plugin.tests.vlan_intent_helpers import message_texts
from netbox_librenms_plugin.views.base.interfaces_view import INTERFACE_DRAFT

pytestmark = pytest.mark.django_db


def _operation(tab, port_id):
    """Return the operation that the evidence of a shown row signs."""
    return signed_operation(tab.rows[str(port_id)]["data-evidence"], INTERFACE_DRAFT.policy)


def _row_html(html, port_id):
    for match in re.finditer(r"<tr\b[^>]*>.*?</tr>", html, re.S):
        if f'data-row-key="{port_id}"' in match.group(0):
            return match.group(0)
    raise AssertionError(f"no row {port_id}")


def _box(html, port_id):
    """Return the attributes of the checkbox of one row."""
    (box,) = [a for a in open_tags(_row_html(html, port_id), "input") if a.get("name") == "select"]
    return box


def _member_shown(html, port_id):
    """Return the pk of the member that the select of a row shows, or None."""
    (value,) = [a["value"] for a in open_tags(_row_html(html, port_id), "option") if "selected" in a]
    return int(value) if value else None


def _next(tab, response, **state):
    """Return what the page of *tab* states after the JSON answer of a command: the revision, the count and its rows."""
    answered(response)
    checked = response.json()["checked"]
    return draft_state(
        tab,
        revision=response["X-Draft-Revision"],
        checked=checked,
        hidden_rows=response["X-Draft-Hidden-Rows"],
        **state,
    )


def _names(owner):
    return set(owner.interfaces.values_list("name", flat=True))


def _seed(owner, ports, port_stack=()):
    seed_interfaces_snapshot(owner, ports, port_stack, server_key=SERVER_KEY)


@pytest.fixture
def signed_in(client, settings):
    configure_default_librenms_server(settings)
    client.force_login(make_superuser("iface-draft-user"))
    return client


@pytest.fixture
def device(signed_in):
    """Return a device with a differing row 10, a row 11 that NetBox lacks, and a LAG po1 (20) with members 21 and 22."""
    owner = seed_mapping(make_device("iface-draft"), SERVER_KEY, own=4200)
    eth0 = bound_interface(owner, "eth0", 10, iface_type="1000base-t")
    Interface.objects.filter(pk=eth0.pk).update(mtu=9000)
    ports = [
        sync_port(10, "eth0"),
        sync_port(11, "eth1"),
        sync_port(20, "po1", if_type="ieee8023adLag"),
        sync_port(21, "eth21"),
        sync_port(22, "eth22"),
    ]
    _seed(owner, ports, [port_pair(21, 20), port_pair(22, 20)])
    return owner


@pytest.fixture
def chassis(signed_in):
    """Return two chassis members; the snapshot has row 2001 on member two, and rows 2002 and 2003 without an owner."""
    _vc, (first, second) = make_virtual_chassis_members("iface-draft-vc", 2)
    seed_mapping(first, SERVER_KEY, own=4300)
    bound_interface(second, "Ethernet2/1", 2001)
    _seed(first, [sync_port(2001, "Ethernet2/1"), sync_port(2002, "mgmt"), sync_port(2003, "console")])
    return first, second


@pytest.fixture
def vlan_device(signed_in):
    """Return a device whose rows 41 and 42 carry untagged VLAN 100, and the two device groups that hold it."""
    owner = seed_mapping(make_device("iface-draft-vlans"), SERVER_KEY, own=4400)
    groups = []
    for name in ("iface-draft-a", "iface-draft-b"):
        group = VLANGroup.objects.create(name=name, slug=name, scope=owner.site)
        VLAN.objects.create(vid=100, name=f"v100-{name}", group=group)
        groups.append(group)
    ports = [sync_port(41, "eth41", **port_vlans("access", 100)), sync_port(42, "eth42", **port_vlans("access", 100))]
    _seed(owner, ports)
    return owner, groups


class TestTheTab:
    """The tab renders every row from the draft, with its evidence and the rows that it requires."""

    def test_each_row_signs_its_operation_and_names_the_rows_it_requires(self, client, device):
        tab = interface_tab(client, device)

        assert tab.table["data-draft-revision"] == "0"
        assert _operation(tab, 11).identity.port_id == 11
        assert tab.rows["21"]["data-requires"].split() == ["20", "22"]
        assert tab.rows["20"]["data-requires"].split() == ["21", "22"]
        assert "data-requires" not in tab.rows["10"]

    def test_the_tab_says_beside_its_button_that_a_sync_needs_javascript(self, client, device):
        before_the_button = interface_tab(client, device).html.split('form="interface-sync-form"')[0]

        (line,) = re.findall(r"<noscript>(.+?)</noscript>", before_the_button, re.S)
        assert "<button" not in line and re.sub(r"<[^>]+>|\s", "", line)

    def test_a_row_that_the_tab_does_not_offer_carries_no_evidence(self, client, device):
        bound_interface(device, "eth1", 99)
        tab = interface_tab(client, device)

        assert "data-evidence" not in tab.rows["11"] and "disabled" in _box(tab.html, 11)

    def test_a_speed_that_librenms_reports_as_a_decimal_number_is_offered_and_written(self, client, device):
        _seed(device, [sync_port(11, "eth1", ifSpeed=1e9)])

        response = post_interface_sync(client, device, [11], htmx=True)

        assert written_port_ids(response) == {11}
        assert device.interfaces.get(name="eth1").speed == 1_000_000

    def test_a_data_refresh_clears_the_selection_and_says_so(self, client, device):
        select_interfaces(client, device, [11])
        _seed(device, [sync_port(11, "eth1")])

        tab = interface_tab(client, device)

        assert tab.checked == []
        assert "data-selection-cleared" in tab.html

    def test_a_filter_that_is_not_valid_keeps_the_draft_and_counts_every_selected_row(self, client, device):
        select_interfaces(client, device, [10, 11])

        tab = interface_tab(client, device, interfaces_sync_state="no-such-state")

        assert tab.rows == {} and tab.table["data-draft-hidden"] == "2"


class TestTheRowRead:
    """The row read answers the row as the tab renders it."""

    def test_the_row_is_the_row_of_the_tab_also_when_a_filter_leaves_it_out(self, client, device):
        select_interfaces(client, device, [11], auto_select=True)
        tab = interface_tab(client, device)

        def normalized(html):
            def payload(match):
                return f'data-evidence="{signed_operation(unescape(match.group(1)), INTERFACE_DRAFT.policy)!r}"'

            return re.sub(r"\s+", " ", re.sub(r'data-evidence="([^"]+)"', payload, html)).strip()

        for key in ("11", "20"):
            row = client.get(unescape(tab.rows[key]["hx-get"])).content.decode()
            assert normalized(row) == normalized(_row_html(tab.html, key))
        elsewhere = client.get(unescape(tab.rows["11"]["hx-get"]) + "&interfaces_filter_name=po1")
        assert elsewhere.status_code == 200 and 'data-row-key="11"' in elsewhere.content.decode()

    def test_an_unknown_row_and_a_hidden_device_answer_404(self, client, device):
        url = unescape(interface_tab(client, device).rows["11"]["hx-get"])
        viewer = make_user_with_perms("iface-draft-viewer", [])
        grant(viewer, "view", Device, constraints={"pk": -1})
        other = Client()
        other.force_login(viewer)

        assert client.get(url.replace("/11/", "/999/")).status_code == 404
        assert other.get(url).status_code == 404


class TestTheSelection:
    """A check takes the rows that the row requires; the answer says what the page shows."""

    def test_a_check_takes_the_required_rows_with_the_tokens_that_the_page_shows(self, client, device):
        tab = interface_tab(client, device)

        response = answered(check_rows(client, tab, [21]))

        assert response.json() == {"checked": ["20", "21", "22"], "refused": [], "read": [], "hidden_refused": []}
        assert response["X-Draft-Hidden"] == "0"
        assert sorted(interface_tab(client, device).checked) == ["20", "21", "22"]

    def test_a_hidden_required_row_is_counted_and_written(self, client, device):
        tab = interface_tab(client, device, interfaces_filter_name="eth21")
        assert list(tab.rows) == ["21"]

        response = answered(check_rows(client, tab, [21]))

        assert (response.json()["checked"], response["X-Draft-Hidden"]) == (["21"], "2")
        submitted = submit_interfaces(client, device, tab, page=_next(tab, response), port_ids=[20, 21, 22])
        assert written_port_ids(submitted) == {20, 21, 22}

    def test_a_shown_required_row_without_its_token_is_not_approved_and_named(self, client, device):
        tab = interface_tab(client, device)
        rows = {"21": {"state": "on", "token": tab.rows["21"]["data-evidence"]}}

        response = answered(
            post_draft_command(client, tab, "data-selection-url", tokens="{}", assignments=json.dumps(rows))
        )

        assert (response.json()["checked"], response.json()["refused"]) == (["21"], ["20", "22"])

    def test_an_unchecked_required_row_is_not_written(self, client, device):
        tab = interface_tab(client, device)
        page = _next(tab, check_rows(client, tab, [21]))

        page = _next(tab, check_rows(client, tab, [22], state="none", page=page))

        assert json.loads(page["checked"]) == ["20", "21"]
        assert written_port_ids(submit_interfaces(client, device, tab, page=page)) == {20, 21}

    def test_the_rows_that_nothing_requires_any_more_are_released(self, client, device):
        tab = interface_tab(client, device)
        page = _next(tab, check_rows(client, tab, [21]))

        response = check_rows(client, tab, [21], state="none", page=page)

        assert (response.json()["checked"], response["X-Draft-Hidden"]) == ([], "0")

    def test_a_row_that_its_own_button_wrote_is_not_taken_again(self, client, device):
        select_interfaces(client, device, [21], auto_select=True)
        assert written_port_ids(sync_interface_row(client, device, 22)) == {22}
        tab = interface_tab(client, device)
        assert sorted(tab.checked) == ["20", "21"]

        response = answered(check_rows(client, tab, [11]))

        assert (response.json()["checked"], response.json()["refused"]) == (["11", "20", "21"], [])

    def test_a_new_check_of_a_row_approves_the_changed_rows_that_it_requires(self, client, device):
        select_interfaces(client, device, [20], auto_select=True)
        # The user approved the creation of this interface.
        make_interface(device, "eth22")
        tab = interface_tab(client, device)
        assert tab.rows["22"]["data-evidence-changed"] == "true"
        unrelated = answered(check_rows(client, tab, [11]))
        assert unrelated.json()["refused"] == ["22"]

        response = answered(check_rows(client, tab, [20], page=_next(tab, unrelated)))

        assert (response.json()["checked"], response.json()["refused"]) == (["11", "20", "21", "22"], [])

    def test_the_option_takes_and_releases_the_required_rows_of_the_selection(self, client, device):
        tab = interface_tab(client, device)
        page = _next(tab, set_auto_select(client, tab, False))
        page = _next(tab, check_rows(client, tab, [21], page=page))
        assert json.loads(page["checked"]) == ["21"]

        page = _next(tab, set_auto_select(client, tab, True, page=page))
        assert json.loads(page["checked"]) == ["20", "21", "22"]
        page = _next(tab, set_auto_select(client, tab, False, page=page))
        assert json.loads(page["checked"]) == ["21"]

    def test_a_new_draft_starts_with_the_stored_option(self, client, device):
        url = reverse("plugins:netbox_librenms_plugin:save_user_pref")
        value = {"auto_select_lag_members": False, "exclude_columns": []}
        body = json.dumps({"key": "interface_sync_options", "value": value})
        assert client.post(url, body, content_type="application/json").status_code == 200

        tab = interface_tab(client, device)

        assert answered(check_rows(client, tab, [21])).json()["checked"] == ["21"]

    def test_a_token_of_another_row_changes_nothing(self, client, device):
        tab = interface_tab(client, device)
        forged = {"11": {"state": "on", "token": tab.rows["10"]["data-evidence"]}}

        response = post_draft_command(client, tab, "data-selection-url", assignments=json.dumps(forged))

        assert response.status_code == 400
        assert interface_tab(client, device).table["data-draft-revision"] == "0"

    def test_a_command_of_an_older_revision_or_snapshot_conflicts(self, client, device):
        tab = interface_tab(client, device)
        answered(check_rows(client, tab, [11]))

        assert check_rows(client, tab, [10]).status_code == 409
        assert interface_tab(client, device).checked == ["11"]
        tab = interface_tab(client, device)
        _seed(device, [sync_port(11, "eth1")])
        assert check_rows(client, tab, [11]).status_code == 409


# Select the LAG po1 (20), which takes its members 21 and 22, and clear member 22.
EXCLUDE_22 = [("select", 20), ("clear", 22)]
# The same with row 10, which the submit refuses, so that it stays selected.
SUBMIT_WITHOUT_22 = [("select", 10), *EXCLUDE_22, ("remove", "eth0"), ("submit", {20, 21})]
GROUP = {20, 21, 22}
EDIT = ("edit", ["po1", "eth21", "eth22"])


class TestTheExclusion:
    """A row that the user clears, or that a sync writes, stays out while a selected row needs it, and no longer."""

    @pytest.fixture
    def group(self, device):
        """Return the device with a VLAN on the LAG, which a VLAN group of the site holds."""
        vlan_group = VLANGroup.objects.create(name="iface-draft-x", slug="iface-draft-x", scope=device.site)
        VLAN.objects.create(vid=100, name="v100-x", group=vlan_group)
        ports = [
            sync_port(10, "eth0"),
            sync_port(11, "eth1"),
            sync_port(20, "po1", if_type="ieee8023adLag", **port_vlans("access", 100)),
            sync_port(21, "eth21"),
            sync_port(22, "eth22"),
        ]
        _seed(device, ports, [port_pair(21, 20), port_pair(22, 20)])
        return device

    @staticmethod
    def _step(client, device, command, value):
        """Do one step of the user on a fresh page of the tab."""
        tab = interface_tab(client, device)
        if command in ("select", "clear"):
            answered(check_rows(client, tab, [value], state="on" if command == "select" else "none"))
        elif command == "clear all but":
            page = interface_tab(client, device, interfaces_filter_name=value)
            answered(post_draft_command(client, page, "data-clear-url"))
        elif command == "vlan of":
            answered(choose_vlans(client, tab, device, value, {100: GLOBAL}))
        elif command == "option":
            answered(set_auto_select(client, tab, value))
        elif command == "sync row":
            assert written_port_ids(sync_interface_row(client, device, value)) == {value}
        elif command == "remove":
            # The user approved a change of this interface, so the submit refuses its row now.
            Interface.objects.filter(device=device, name=value).delete()
        elif command == "edit":
            # NetBox differs again, so a new sync of the written rows writes them.
            Interface.objects.filter(device=device, name__in=value).update(mtu=9000)
        else:
            assert written_port_ids(submit_interfaces(client, device, tab, port_ids=value)) == value

    @pytest.mark.parametrize("unrelated", [False, True], ids=["", "with an unrelated command after each step"])
    @pytest.mark.parametrize(
        ("steps", "checked", "refused"),
        [
            pytest.param([*EXCLUDE_22, ("vlan of", 20)], {21}, {20}, id="a choice takes the approval"),
            pytest.param([*EXCLUDE_22, ("vlan of", 20), ("select", 20)], {20, 21}, set(), id="approved again"),
            pytest.param(SUBMIT_WITHOUT_22, set(), {10}, id="submit"),
            pytest.param([*SUBMIT_WITHOUT_22, EDIT, ("select", 20)], GROUP, {10}, id="submit and select the group"),
            pytest.param(
                [*SUBMIT_WITHOUT_22, EDIT, ("select", 10), ("select", 20)],
                {10} | GROUP,
                set(),
                id="submit and select the refused row before the group",
            ),
            pytest.param(
                [("select", 10), ("select", 20), ("remove", "eth0"), ("submit", GROUP), EDIT, ("select", 20)],
                GROUP,
                {10},
                id="submit the whole group and select it again",
            ),
            pytest.param([("select", 20), ("clear all but", "po1")], {20}, set(), id="clear the hidden members"),
            pytest.param(
                [("select", 20), ("clear all but", "po1"), ("vlan of", 20), ("select", 20)],
                {20},
                set(),
                id="clear the hidden members and approve again",
            ),
            pytest.param(
                [*EXCLUDE_22, ("clear all but", "eth0"), ("select", 20)], GROUP, set(), id="clear the hidden group"
            ),
            pytest.param(
                [*EXCLUDE_22, ("clear all but", "eth22"), ("select", 20)],
                GROUP,
                set(),
                id="clear the hidden group beside the cleared row",
            ),
            pytest.param([("clear", 22), ("select", 20)], GROUP, set(), id="clear a row that was not selected"),
            pytest.param(
                [("clear", 22), ("clear all but", "eth0"), ("select", 20)],
                GROUP,
                set(),
                id="clear hidden rows that were not selected",
            ),
            pytest.param([*EXCLUDE_22, ("clear", 20)], set(), set(), id="clear the last row"),
            pytest.param([*EXCLUDE_22, ("clear", 20), ("select", 20)], GROUP, set(), id="clear and select the group"),
            pytest.param([*EXCLUDE_22, ("select", 21), ("clear", 20)], {21}, set(), id="a member stays selected"),
            pytest.param([*EXCLUDE_22, ("select", 22)], GROUP, set(), id="select the cleared row"),
            pytest.param([*EXCLUDE_22, ("option", False)], {20}, set(), id="the option off"),
            pytest.param([*EXCLUDE_22, ("option", False), ("option", True)], GROUP, set(), id="the option on again"),
            pytest.param([("select", 20), ("sync row", 20)], set(), set(), id="sync the row"),
            pytest.param(
                [("select", 20), ("sync row", 20), EDIT, ("select", 20)], GROUP, set(), id="sync and select again"
            ),
            pytest.param(
                [("select", 20), ("sync row", 20), EDIT, ("clear", 22), ("select", 20)],
                GROUP,
                set(),
                id="clear a member after the sync of the row",
            ),
            pytest.param(
                [*EXCLUDE_22, ("sync row", 20), EDIT, ("select", 20)],
                GROUP,
                set(),
                id="clear a member before the sync of the row",
            ),
            pytest.param([*EXCLUDE_22, ("sync row", 22)], {20, 21}, set(), id="sync the cleared row"),
            pytest.param(
                [("select", 20), ("sync row", 22), ("vlan of", 20), ("select", 20)],
                {20, 21},
                set(),
                id="sync a member and approve the row again",
            ),
            pytest.param([("select", 21), ("sync row", 20), ("select", 21)], {21}, set(), id="sync the row between"),
        ],
    )
    def test_the_same_steps_show_and_write_the_same_rows_also_with_an_unrelated_command_between(
        self, client, group, steps, checked, refused, unrelated
    ):
        for command, value in steps:
            self._step(client, group, command, value)
            if unrelated:
                self._step(client, group, "select", 11)
                self._step(client, group, "clear", 11)

        tab = interface_tab(client, group)
        changed = {int(key) for key, row in tab.rows.items() if row.get("data-evidence-changed") == "true"}
        assert ({int(key) for key in tab.checked}, changed) == (checked, refused)
        filtered = interface_tab(client, group, interfaces_filter_name="po1")
        assert filtered.table["data-draft-hidden"] == str(len((checked | refused) - {20}))
        assert written_port_ids(submit_interfaces(client, group, tab)) == checked


class TestTheHiddenSelection:
    """The page counts and can clear what it does not show; a changed hidden row is named."""

    def test_clear_leaves_no_hidden_row_to_write(self, client, device):
        select_interfaces(client, device, [10, 21], auto_select=True)
        tab = interface_tab(client, device, interfaces_filter_name="eth21")
        assert (list(tab.rows), tab.table["data-draft-hidden"]) == (["21"], "3")

        cleared = post_draft_command(client, tab, "data-clear-url")

        assert cleared["X-Draft-Hidden"] == "0"
        assert written_port_ids(submit_interfaces(client, device, tab, page=_next(tab, cleared))) == {21}

    def test_clear_forgets_a_hidden_row_that_no_shown_row_requires(self, client, device):
        select_interfaces(client, device, [21], auto_select=True)
        tab = interface_tab(client, device, interfaces_filter_name="eth0")
        assert answered(post_draft_command(client, tab, "data-clear-url"))["X-Draft-Hidden"] == "0"

        tab = interface_tab(client, device)

        assert answered(check_rows(client, tab, [22])).json()["checked"] == ["20", "21", "22"]

    def test_clear_does_not_take_a_hidden_row_that_its_own_button_wrote(self, client, device):
        select_interfaces(client, device, [10, 20], auto_select=True)
        sync_interface_row(client, device, 22)
        tab = interface_tab(client, device, interfaces_filter_name="po1")

        cleared = post_draft_command(client, tab, "data-clear-url")

        assert cleared["X-Draft-Hidden"] == "0"
        assert written_port_ids(submit_interfaces(client, device, tab, page=_next(tab, cleared))) == {20}

    def test_clear_does_not_take_a_hidden_row_that_only_now_can_be_synced(self, client, device):
        rule = InterfaceTypeMapping.objects.create(action=InterfaceTypeMapping.ACTION_IGNORE, name_pattern="^eth22$")
        select_interfaces(client, device, [20], auto_select=True)
        rule.delete()
        tab = interface_tab(client, device, interfaces_filter_name="po1")
        assert tab.table["data-draft-hidden"] == "1"

        assert answered(post_draft_command(client, tab, "data-clear-url"))["X-Draft-Hidden"] == "0"

    def test_a_taken_row_that_changed_on_another_page_is_named_and_not_written(self, client, device):
        # Page one shows the aggregate, and the user approves it with its member.
        aggregate = bound_interface(device, "po1", 20, iface_type="lag")
        first_page = interface_tab(client, device)
        page = _next(first_page, set_auto_select(client, first_page, True))
        answered(check_rows(client, first_page, [21], page=page))
        # The aggregate gets another name in NetBox while the user is on another page.
        aggregate.name = "other"
        aggregate.save()
        second_page = interface_tab(client, device, interfaces_filter_name="eth0")
        assert "po1" in second_page.html

        response = answered(check_rows(client, second_page, [10]))

        assert response.json()["hidden_refused"] == ["po1"]
        submitted = submit_interfaces(
            client, device, second_page, page=_next(second_page, response), port_ids=[10, 21, 22]
        )
        assert written_port_ids(submitted) == {10, 21, 22}
        assert any("po1" in text for text in message_texts(submitted))

    def test_a_submit_with_other_hidden_rows_than_the_page_counted_writes_nothing(self, client, device):
        select_interfaces(client, device, [10, 11])
        page = interface_tab(client, device, interfaces_filter_name="eth0")
        # The commands before the submit replace the hidden row 11 by row 22, so the number stays the same.
        answered(check_rows(client, interface_tab(client, device), [11], state="none"))
        answered(check_rows(client, interface_tab(client, device), [22]))
        tab = interface_tab(client, device, interfaces_filter_name="eth0")
        assert (page.table["data-draft-hidden"], tab.table["data-draft-hidden"]) == ("1", "1")

        stated = draft_state(page, revision=tab.table["data-draft-revision"])
        refused = submit_interfaces(client, device, page, page=stated)

        assert refused.status_code == 409 and written_port_ids(refused) == set()
        assert interface_tab(client, device).checked == ["10", "22"]
        tab = interface_tab(client, device, interfaces_filter_name="eth0")
        assert written_port_ids(submit_interfaces(client, device, tab, port_ids=[10, 22])) == {10, 22}

    def test_a_submit_whose_page_shows_a_selected_row_unchecked_writes_nothing(self, client, device):
        tab = select_interfaces(client, device, [10, 11])

        refused = submit_interfaces(client, device, tab, page=draft_state(tab, checked=["10"]))

        assert refused.status_code == 409 and written_port_ids(refused) == set()


class TestTheMemberChoice:
    """A member choice is a draft command, and the row then shows and signs its plan for this member."""

    def test_the_row_shows_and_signs_the_chosen_member(self, client, chassis):
        first, second = chassis
        tab = interface_tab(client, first)
        assert _member_shown(tab.html, 2002) is None

        response = answered(choose_member(client, tab, 2002, second.pk))

        assert response.json()["read"] == ["2002"]
        row = client.get(unescape(tab.rows["2002"]["hx-get"])).content.decode()
        assert _member_shown(row, 2002) == second.pk
        evidence = unescape(open_tags(row, "tr")[0]["data-evidence"])
        assert signed_operation(evidence, INTERFACE_DRAFT.policy).choices.pk == second.pk

    def test_a_choice_on_a_selected_row_takes_its_approval(self, client, chassis):
        first, second = chassis
        tab = select_interfaces(client, first, [2001])
        assert tab.checked == ["2001"]

        response = answered(choose_member(client, tab, 2001, first.pk))

        assert (response.json()["checked"], response.json()["refused"]) == ([], ["2001"])

    def test_a_member_that_is_changed_and_changed_back_needs_a_new_approval(self, client, chassis):
        first, second = chassis
        tab = select_interfaces(client, first, [2001], members={2001: second.pk})
        assert tab.checked == ["2001"]

        answered(choose_member(client, tab, 2001, first.pk))
        response = answered(choose_member(client, interface_tab(client, first), 2001, second.pk))

        assert (response.json()["checked"], response.json()["refused"]) == ([], ["2001"])

    def test_a_choice_that_gives_the_aggregate_an_owner_takes_it_along(self, client, signed_in):
        _vc, (first, second) = make_virtual_chassis_members("iface-draft-vc-lag", 2)
        seed_mapping(first, SERVER_KEY, own=4310)
        bound_interface(second, "Ethernet2/1", 3001)
        ports = [sync_port(3000, "Port-channel1", if_type="ieee8023adLag"), sync_port(3001, "Ethernet2/1")]
        _seed(first, ports, [port_pair(3001, 3000)])
        tab = select_interfaces(client, first, [3001], auto_select=True)
        assert tab.checked == ["3001"]

        response = answered(choose_member(client, tab, 3000, second.pk))

        # The member row would set its link now, so the user approves it again; the aggregate then comes with it.
        assert (response.json()["refused"], response.json()["read"]) == (["3001"], ["3000", "3001"])
        tab = interface_tab(client, first)
        assert answered(check_rows(client, tab, [3001])).json()["checked"] == ["3000", "3001"]

    def test_a_member_that_the_user_cannot_view_answers_404(self, client, chassis):
        first, second = chassis
        viewer = make_user_with_perms("iface-draft-vc-viewer", [])
        grant(viewer, "view", Interface)
        grant(viewer, "view", Device, constraints={"pk": first.pk})
        other = Client()
        other.force_login(viewer)
        tab = interface_tab(other, first)

        assert choose_member(other, tab, 2002, second.pk).status_code == 404
        assert "data-evidence" not in tab.rows["2001"]

    def test_the_dialog_says_why_it_cannot_set_the_member(self, client, chassis):
        first, second = chassis
        tab = select_interfaces(client, first, [2001])
        url = dialog_url(first, "interface_members")
        hidden = make_device("iface-draft-no-member")

        answers = [post_draft_command(client, tab, url, member=str(pk)) for pk in (hidden.pk, 10**9)]
        answers += [post_draft_command(client, interface_tab(client, first), url, member=str(second.pk))]

        # A member that is hidden, gone or of another chassis gives one answer.
        assert [response.status_code for response in answers] == [404, 404, 204]
        assert answers[0].content == answers[1].content
        assert answers[0]["Content-Type"] == "text/plain"
        assert "member" in answers[0].content.decode()
        nothing_selected = interface_tab(client, first)
        answered(check_rows(client, nothing_selected, [2001], state="off"))
        response = post_draft_command(client, interface_tab(client, first), url, member=str(second.pk))
        assert (response.status_code, response["Content-Type"]) == (400, "text/plain")
        assert "No selected interface" in response.content.decode()

    def test_the_dialog_of_a_device_that_left_its_chassis_says_why_it_does_not_open(self, client, chassis):
        first, second = chassis
        tab = select_interfaces(client, first, [2001])
        url = dialog_url(first, "interface_members")
        chassis = first.virtual_chassis
        chassis.master = None
        chassis.save()
        Device.objects.filter(pk=first.pk).update(virtual_chassis=None, vc_position=None)

        answers = [client.get(url), post_draft_command(client, tab, url, member=str(second.pk))]

        assert [(answer.status_code, answer["Content-Type"]) for answer in answers] == [(404, "text/plain")] * 2
        assert all("Virtual Chassis" in answer.content.decode() for answer in answers)

    def test_the_dialog_sets_no_member_of_a_selection_that_its_page_did_not_show(self, client, chassis):
        """A failed save leaves the revision as it is, so the revision does not say what the page showed."""
        first, second = chassis
        tab = select_interfaces(client, first, [2001])
        url = dialog_url(first, "interface_members")
        hidden = interface_tab(client, first, interfaces_filter_name="mgmt")

        answers = [
            post_draft_command(client, tab, url, state=draft_state(tab, checked=["2002"]), member=str(second.pk)),
            post_draft_command(client, hidden, url, state=draft_state(hidden, hidden_rows=""), member=str(second.pk)),
        ]

        # The page takes a conflict without a body as the order to read the tab again.
        assert [(response.status_code, response.content) for response in answers] == [(409, b""), (409, b"")]
        assert interface_tab(client, first).table["data-draft-revision"] == tab.table["data-draft-revision"]
        assert post_draft_command(client, hidden, url, member=str(second.pk)).status_code == 204

    @pytest.mark.parametrize(
        "stated",
        [{"checked": ["2001", "2002"]}, {"hidden_rows": hidden_digest(["2002"])}],
        ids=["a row of the page", "a hidden row"],
    )
    def test_the_dialog_sets_no_member_of_a_part_of_the_selection_that_it_was_opened_for(self, client, chassis, stated):
        first, second = chassis
        tab = select_interfaces(client, first, [2001])

        response = post_draft_command(
            client,
            tab,
            dialog_url(first, "interface_members"),
            state=draft_state(tab, **stated),
            member=str(second.pk),
        )

        assert (response.status_code, response.content) == (409, b"")
        assert interface_tab(client, first).table["data-draft-revision"] == tab.table["data-draft-revision"]

    def test_an_interface_that_was_renamed_after_the_read_asks_for_a_read_and_the_next_save_works(
        self, client, chassis
    ):
        """The rename takes the approval of the row and leaves the revision of the draft as it is."""
        first, second = chassis
        select_interfaces(client, first, [2001, 2002], members={2002: first.pk})
        tab = interface_tab(client, first)
        assert tab.checked == ["2001", "2002"]
        renamed = Interface.objects.get(name="Ethernet2/1")
        renamed.name = "renamed"
        renamed.save()
        url = dialog_url(first, "interface_members")

        response = post_draft_command(client, tab, url, member=str(second.pk))

        assert (response.status_code, response.content) == (409, b"")
        tab = interface_tab(client, first)
        assert tab.checked == ["2002"]
        assert post_draft_command(client, tab, url, member=str(second.pk)).status_code == 204

    def test_the_dialog_sets_no_member_while_a_hidden_row_needs_a_new_approval(self, client, chassis):
        """The page counts the row as selected, and the member cannot go to it."""
        first, second = chassis
        select_interfaces(client, first, [2001, 2002], members={2002: first.pk})
        answered(choose_member(client, interface_tab(client, first), 2002, second.pk))
        tab = interface_tab(client, first, interfaces_filter_name="Ethernet2/1")
        assert (tab.checked, tab.table["data-draft-hidden"]) == (["2001"], "1")
        url = dialog_url(first, "interface_members")

        # A read of the tab changes nothing here, so the answer names the row.
        response = post_draft_command(client, tab, url, member=str(second.pk))
        assert response.status_code == 400 and "mgmt" in response.content.decode()

        answered(check_rows(client, interface_tab(client, first), [2002]))
        tab = interface_tab(client, first, interfaces_filter_name="Ethernet2/1")
        assert post_draft_command(client, tab, url, member=str(second.pk)).status_code == 204

    def test_a_long_list_of_hidden_rows_leaves_the_instruction_in_the_part_that_the_page_shows(self, client, chassis):
        first, second = chassis
        ports = [sync_port(2100 + number, f"TenGigabitEthernet2/0/{number}") for number in range(1, 31)]
        for port in ports:
            bound_interface(second, port["ifName"], port["port_id"])
        _seed(first, [sync_port(2001, "Ethernet2/1"), *ports])
        select_interfaces(client, first, [port["port_id"] for port in ports])
        for interface in Interface.objects.filter(name__startswith="TenGigabitEthernet"):
            interface.name = f"old-{interface.name}"
            interface.save()
        tab = interface_tab(client, first, interfaces_filter_name="Ethernet2/1", interfaces_per_page="1")
        assert tab.table["data-draft-hidden"] == "30"

        response = post_draft_command(client, tab, dialog_url(first, "interface_members"), member=str(second.pk))

        assert response.status_code == 400
        text = response.content.decode()
        # The page shows the first 300 characters.
        assert len(text) <= 300 and "30" in text
        assert 0 < text.count("TenGigabitEthernet") < 30

    def test_a_request_that_the_page_cannot_send_gets_no_exception_text(self, client, chassis):
        first, second = chassis
        tab = select_interfaces(client, first, [2001])

        response = post_draft_command(
            client, tab, dialog_url(first, "interface_members"), tokens="[]", member=str(second.pk)
        )

        assert response.status_code == 400
        assert "tokens" not in response.content.decode()

    def test_the_submit_writes_the_row_to_its_chosen_member(self, client, chassis):
        first, second = chassis

        response = post_interface_sync(client, first, [2002], htmx=True, members={2002: second.pk})

        assert written_port_ids(response) == {2002}
        assert Interface.objects.get(name="mgmt").device_id == second.pk

    def test_bulk_edit_sets_the_member_of_the_selected_rows_of_every_page_and_they_stay_selected(self, client, chassis):
        first, second = chassis
        for port_id in (2002, 2003):
            answered(choose_member(client, interface_tab(client, first), port_id, first.pk))
        select_interfaces(client, first, [2002, 2003])
        tab = interface_tab(client, first, interfaces_filter_name="mgmt")
        assert (tab.checked, tab.table["data-draft-hidden"]) == (["2002"], "1")

        response = post_draft_command(client, tab, dialog_url(first, "interface_members"), member=str(second.pk))

        assert response.status_code == 204
        # The tab read must wait already when the dialog closes: then the focus returns after the read.
        assert list(json.loads(response["HX-Trigger"])) == ["lnms-results-stale", "closeModal"]
        tab = interface_tab(client, first, interfaces_filter_name="mgmt")
        assert (tab.checked, tab.table["data-draft-hidden"]) == (["2002"], "1")
        assert written_port_ids(submit_interfaces(client, first, tab, port_ids=[2002, 2003])) == {2002, 2003}
        assert set(Interface.objects.filter(name__in=("mgmt", "console")).values_list("device_id", flat=True)) == {
            second.pk
        }

    def test_a_row_without_a_member_can_be_picked_and_is_not_approved(self, client, chassis):
        first, _second = chassis
        tab = interface_tab(client, first)
        assert "disabled" not in _box(tab.html, 2002) and "data-evidence" not in tab.rows["2002"]

        response = answered(check_rows(client, tab, [2002]))

        assert (response.json()["checked"], response.json()["refused"]) == (["2002"], [])
        tab = interface_tab(client, first)
        assert tab.checked == ["2002"] and "data-evidence-changed" not in tab.rows["2002"]
        submitted = submit_interfaces(client, first, tab)
        assert written_port_ids(submitted) == set()
        assert any("mgmt" in text for text in message_texts(submitted))
        # The user can give it a member now, so it stays picked.
        assert interface_tab(client, first).checked == ["2002"]

    def test_a_picked_row_on_another_page_is_counted_and_not_named_as_changed(self, client, chassis):
        first, _second = chassis
        tab = interface_tab(client, first)
        answered(check_rows(client, tab, [2002]))
        tab = interface_tab(client, first, interfaces_filter_name="Ethernet2/1")

        response = answered(check_rows(client, tab, [2001]))

        assert (response["X-Draft-Hidden"], response.json()["hidden_refused"]) == ("1", [])
        assert written_port_ids(submit_interfaces(client, first, tab, page=_next(tab, response))) == {2001}

    def test_a_picked_row_that_gets_a_member_by_its_own_select_needs_an_approval(self, client, chassis):
        first, second = chassis
        answered(check_rows(client, interface_tab(client, first), [2002]))

        response = answered(choose_member(client, interface_tab(client, first), 2002, second.pk))

        assert (response.json()["checked"], response.json()["refused"]) == ([], ["2002"])

    def test_bulk_edit_gives_a_member_to_rows_that_have_none_and_approves_them(self, client, chassis):
        first, second = chassis
        answered(check_rows(client, interface_tab(client, first), [2002, 2003]))
        tab = interface_tab(client, first, interfaces_filter_name="mgmt")

        answered(post_draft_command(client, tab, dialog_url(first, "interface_members"), member=str(second.pk)))

        tab = interface_tab(client, first, interfaces_filter_name="mgmt")
        assert (tab.checked, tab.table["data-draft-hidden"]) == (["2002"], "1")
        assert _member_shown(tab.html, 2002) == second.pk
        assert written_port_ids(submit_interfaces(client, first, tab, port_ids=[2002, 2003])) == {2002, 2003}
        assert set(second.interfaces.values_list("name", flat=True)) == {"Ethernet2/1", "mgmt", "console"}

    def test_bulk_edit_leaves_a_selected_row_that_changed_after_its_selection(self, client, chassis):
        first, second = chassis
        select_interfaces(client, first, [2001])
        renamed = Interface.objects.get(name="Ethernet2/1")
        renamed.name = "renamed"
        renamed.save()
        tab = interface_tab(client, first)

        response = post_draft_command(client, tab, dialog_url(first, "interface_members"), member=str(first.pk))

        assert response.status_code == 400
        assert _member_shown(interface_tab(client, first).html, 2001) == second.pk


class TestTheVlanDialog:
    """The dialog renders the VLANs of one row from its plan; the save is a draft command."""

    def _shown(self, client, owner, port_id):
        """Return the scope that the dialog shows for each VID."""
        html = client.get(dialog_url(owner, "interface_vlans", row_key=str(port_id))).content.decode()
        selects = re.findall(r"<select[^>]*>.*?</select>", html, re.S)
        return {
            open_tags(select, "select")[0]["name"]: next(
                a["value"] for a in open_tags(select, "option") if "selected" in a
            )
            for select in selects
        }

    def test_the_button_of_the_row_opens_the_dialog_with_the_scope_of_the_row(self, client, vlan_device):
        owner, (_first, second) = vlan_device
        tab = interface_tab(client, owner)
        (button,) = [a for a in open_tags(_row_html(tab.html, 41), "button") if "vlan-edit-btn" in a["class"]]

        dialog = client.get(unescape(button["hx-get"]))

        assert dialog.status_code == 200 and dialog["Cache-Control"] == "no-store"
        # Two groups hold the VID, so no scope is chosen yet.
        assert self._shown(client, owner, 41) == {"vlan_100": ""}
        answered(choose_vlans(client, tab, owner, 41, {100: scope_choice(second.pk)}))
        assert self._shown(client, owner, 41) == {"vlan_100": scope_choice(second.pk)}

    def test_the_preview_of_a_scope_stores_nothing(self, client, vlan_device):
        owner, (first, _second) = vlan_device
        url = dialog_url(owner, "interface_vlans", row_key="41")

        shown = client.get(f"{url}&vid=100&vlan_100={scope_choice(first.pk)}").content.decode()
        missing = client.get(f"{url}&vid=100&vlan_100={GLOBAL}").content.decode()

        # The group holds VLAN 100 and Global does not.
        assert "mdi-alert" not in shown and "mdi-alert" in missing
        assert self._shown(client, owner, 41) == {"vlan_100": ""}

    def test_a_save_changes_this_row_only_and_takes_its_approval(self, client, vlan_device):
        owner, (_first, second) = vlan_device
        tab = select_interfaces(client, owner, [41, 42])

        response = choose_vlans(client, tab, owner, 41, {100: scope_choice(second.pk)})

        assert response.status_code == 204
        tab = interface_tab(client, owner)
        assert tab.checked == ["42"] and tab.rows["41"]["data-evidence-changed"] == "true"
        assert self._shown(client, owner, 42) == {"vlan_100": ""}

    def test_a_scope_that_is_changed_and_changed_back_needs_a_new_approval(self, client, vlan_device):
        owner, (first, second) = vlan_device
        tab = select_interfaces(client, owner, [41], vlans={41: {100: scope_choice(first.pk)}})
        assert tab.checked == ["41"]

        for group in (second, first):
            answered(choose_vlans(client, interface_tab(client, owner), owner, 41, {100: scope_choice(group.pk)}))

        assert interface_tab(client, owner).checked == []

    def test_a_save_for_every_row_reaches_the_rows_of_other_pages_and_keeps_the_selection(self, client, vlan_device):
        owner, (_first, second) = vlan_device
        select_interfaces(client, owner, [41, 42])
        tab = interface_tab(client, owner, interfaces_filter_name="eth41")

        answered(choose_vlans(client, tab, owner, 41, {100: scope_choice(second.pk)}, everywhere=True))

        tab = interface_tab(client, owner, interfaces_filter_name="eth41")
        assert (tab.checked, tab.table["data-draft-hidden"]) == (["41"], "1")
        assert written_port_ids(submit_interfaces(client, owner, tab, port_ids=[41, 42], exclude_columns=())) == {
            41,
            42,
        }
        assert {i.untagged_vlan.group_id for i in owner.interfaces.all()} == {second.pk}

    def test_a_save_without_a_change_keeps_the_approval(self, client, vlan_device):
        owner, (first, _second) = vlan_device
        tab = select_interfaces(client, owner, [41], vlans={41: {100: scope_choice(first.pk)}})

        answered(choose_vlans(client, tab, owner, 41, {100: scope_choice(first.pk)}))

        assert interface_tab(client, owner).checked == ["41"]

    def test_a_group_that_the_row_does_not_offer_changes_nothing(self, client, vlan_device):
        owner, _groups = vlan_device
        elsewhere = Site.objects.create(name="iface-draft-elsewhere", slug="iface-draft-elsewhere")
        foreign = VLANGroup.objects.create(name="iface-draft-foreign", slug="iface-draft-foreign", scope=elsewhere)
        tab = interface_tab(client, owner)

        url = dialog_url(owner, "interface_vlans", row_key="41")
        preview = client.get(f"{url}&vid=100&vlan_100={scope_choice(foreign.pk)}")
        save = choose_vlans(client, tab, owner, 41, {100: scope_choice(foreign.pk)})

        # The open dialog shows the text of both answers.
        for response in (preview, save):
            assert (response.status_code, response["Content-Type"]) == (400, "text/plain")
            assert "VLAN 100" in response.content.decode()
        assert self._shown(client, owner, 41) == {"vlan_100": ""}

    def test_a_save_after_another_window_changed_the_draft_conflicts(self, client, vlan_device):
        owner, (first, second) = vlan_device
        tab = interface_tab(client, owner)
        answered(choose_vlans(client, tab, owner, 41, {100: scope_choice(first.pk)}))

        assert choose_vlans(client, tab, owner, 41, {100: scope_choice(second.pk)}).status_code == 409
        assert self._shown(client, owner, 41) == {"vlan_100": scope_choice(first.pk)}

    def test_a_chosen_global_scope_is_written_without_a_vlan_of_a_group(self, client, signed_in):
        owner = seed_mapping(make_device("iface-draft-tagged"), SERVER_KEY, own=4460)
        group = VLANGroup.objects.create(name="iface-draft-tagged", slug="iface-draft-tagged", scope=owner.site)
        VLAN.objects.create(vid=150, name="v150", group=group)
        _seed(owner, [sync_port(91, "eth91", **port_vlans("tagged", None, tagged=[150]))])

        response = post_interface_sync(
            client, owner, [91], htmx=True, vlans={91: {150: GLOBAL}}, exclude_columns=("mac_address",)
        )

        assert written_port_ids(response) == {91}
        assert not owner.interfaces.get().tagged_vlans.exists()

    def test_a_group_that_lost_the_vlan_after_the_approval_refuses_the_row(self, client, vlan_device):
        owner, (_first, second) = vlan_device
        tab = select_interfaces(client, owner, [41], vlans={41: {100: scope_choice(second.pk)}})
        VLAN.objects.filter(vid=100, group=second).delete()

        response = submit_interfaces(client, owner, tab, exclude_columns=())

        assert written_port_ids(response) == set() and _names(owner) == set()

    def test_a_trunk_with_every_vlan_is_offered_and_written(self, client, signed_in):
        owner = seed_mapping(make_device("iface-draft-trunk"), SERVER_KEY, own=4470)
        VLAN.objects.bulk_create([VLAN(vid=vid, name=f"v{vid}") for vid in range(1, 4095)])
        _seed(owner, [sync_port(71, "eth71", **port_vlans("tagged", 1, tagged=range(2, 4095)))])

        response = post_interface_sync(client, owner, [71], htmx=True, exclude_columns=("mac_address",))

        assert written_port_ids(response) == {71}
        assert owner.interfaces.get().tagged_vlans.count() == 4093


def _row_vlans(html, port_id):
    """Return the VLANs cell of one row."""
    (cell,) = re.findall(r'<td[^>]*data-col="vlans"[^>]*>(.*?)</td>', _row_html(html, port_id), re.S)
    return cell


class TestTheVlanDialogScope:
    """The dialog reads the VLANs of the row's owner and compares them with an interface that the user may see."""

    def _colour(self, client, owner, port_id, scope, vid=100):
        """Return the colour that the dialog gives the VID of the row in *scope*."""
        url = dialog_url(owner, "interface_vlans", row_key=str(port_id))
        response = client.get(f"{url}&vid={vid}&vlan_{vid}={scope}")
        assert response.status_code == 200
        (colour,) = re.findall(r'<span class="(text-\w+) me-2">', response.content.decode())
        return colour

    @pytest.fixture
    def tagged(self, vlan_device):
        """Return the device, whose bound row 41 has VLAN 100 tagged in the first group, and its two groups."""
        owner, groups = vlan_device
        interface = bound_interface(owner, "eth41", 41)
        interface.mode = "tagged"
        interface.save()
        interface.tagged_vlans.set(groups[0].vlans.all())
        _seed(owner, [sync_port(41, "eth41", **port_vlans("tagged", None, [100]))])
        return owner, groups

    def test_a_tagged_vlan_matches_only_in_the_group_that_the_interface_has(self, client, tagged):
        owner, (own, other) = tagged

        shown = [
            self._colour(client, owner, 41, scope) for scope in (scope_choice(own.pk), scope_choice(other.pk), GLOBAL)
        ]

        assert shown == ["text-success", "text-warning", "text-danger"]

    def test_a_new_check_shows_what_netbox_holds_now(self, client, tagged):
        owner, (own, _other) = tagged
        assert self._colour(client, owner, 41, scope_choice(own.pk)) == "text-success"

        owner.interfaces.get().tagged_vlans.clear()

        assert self._colour(client, owner, 41, scope_choice(own.pk)) == "text-danger"

    def test_a_group_for_every_row_gives_each_row_the_colour_of_its_own_interface(self, client, tagged):
        owner, (own, other) = tagged
        ports = [sync_port(key, f"eth{key}", **port_vlans("tagged", None, [100])) for key in (41, 42, 43)]
        _seed(owner, ports)
        interface = bound_interface(owner, "eth42", 42)
        interface.mode = "tagged"
        interface.save()
        interface.tagged_vlans.set(other.vlans.all())
        tab = interface_tab(client, owner)

        answered(choose_vlans(client, tab, owner, 41, {100: scope_choice(own.pk)}, everywhere=True))

        html = interface_tab(client, owner).html
        shown = {
            key: re.findall(r'<span class="(text-(?:success|warning|danger))', _row_vlans(html, key))
            for key in (41, 42, 43)
        }
        assert shown == {41: ["text-success"], 42: ["text-warning"], 43: ["text-danger"]}

    def test_an_interface_that_the_user_cannot_view_reads_as_absent(self, client, tagged):
        owner, (own, _other) = tagged
        views = [("view", model) for model in (Device, VLANGroup, VLAN)]
        user = make_user_with_perms("iface-draft-hidden-vlans", views)
        client.force_login(grant(user, "view", Interface, constraints={"name": "another"}))

        assert self._colour(client, owner, 41, scope_choice(own.pk)) == "text-danger"

    def test_an_interface_that_the_user_may_only_change_is_compared(self, client, tagged):
        owner, (own, _other) = tagged
        views = [("view", model) for model in (Device, VLANGroup, VLAN)]
        user = make_user_with_perms("iface-draft-change-vlans", views)
        client.force_login(grant(user, "change", Interface))

        assert self._colour(client, owner, 41, scope_choice(own.pk)) == "text-success"

    @pytest.fixture
    def vm(self, signed_in):
        """Return a VM whose site has a VLAN group, the group, and a Device of another site with the pk of the VM."""
        twin = make_device("iface-draft-vm-twin")
        site = Site.objects.create(name="iface-draft-vm-site", slug="iface-draft-vm-site")
        owner = VirtualMachine.objects.create(pk=twin.pk, name="iface-draft-vm-scope", site=site, status="active")
        seed_mapping(owner, SERVER_KEY, own=4480)
        group = VLANGroup.objects.create(name="iface-draft-vm-group", slug="iface-draft-vm-group", scope=site)
        VLAN.objects.create(vid=100, name="v100-vm", group=group)
        VLAN.objects.create(vid=100, name="v100-global")
        _seed(owner, [sync_port(port, f"ens{port}", **port_vlans("access", 100)) for port in (81, 82)])
        return owner, group, twin

    def test_the_dialog_of_a_vm_has_the_scope_of_the_vm(self, client, vm):
        owner, group, _twin = vm
        interface = owner.interfaces.create(name="ens81", mode="access", untagged_vlan=group.vlans.get())

        assert self._colour(client, owner, 81, scope_choice(group.pk)) == "text-success"
        assert interface.untagged_vlan.group == group

    def test_a_scope_for_every_row_of_a_vm_is_written_to_each_row(self, client, vm):
        owner, _group, _twin = vm
        tab = interface_tab(client, owner)

        answered(choose_vlans(client, tab, owner, 81, {100: GLOBAL}, everywhere=True))
        post_interface_sync(client, owner, [81, 82], htmx=True, exclude_columns=("mac_address",))

        assert [interface.untagged_vlan.group for interface in owner.interfaces.all()] == [None, None]

    def test_the_dialog_of_a_vm_needs_a_view_of_the_vm(self, client, vm):
        owner, _group, twin = vm
        url = dialog_url(owner, "interface_vlans", row_key="81")

        # The user may view the device with the same pk.
        user = make_user_with_perms("iface-draft-vm-viewer", [("view", Device)], constraints={"pk": twin.pk})
        client.force_login(user)
        assert client.get(url).status_code == 403
        client.force_login(grant(user, "view", VirtualMachine, constraints={"name": "another"}))
        assert client.get(url).status_code == 404
        client.force_login(grant(user, "view", VirtualMachine, constraints={"pk": owner.pk}))
        assert client.get(url).status_code == 200

    def test_a_scope_for_every_row_reaches_only_the_rows_whose_owner_has_the_group(self, client, signed_in):
        """Row 1 has two groups with the VID, and the member of row 3 is at a site without the chosen one."""
        _vc, (page, member) = make_virtual_chassis_members("iface-draft-owners")
        seed_mapping(page, SERVER_KEY, own=4490)
        member.site = Site.objects.create(name="iface-draft-owners", slug="iface-draft-owners")
        member.save()
        sites = {"owners-1": page.site, "owners-2": page.site, "owners-3": member.site}
        groups = [VLANGroup.objects.create(name=name, slug=name, scope=site) for name, site in sites.items()]
        for group in groups:
            VLAN.objects.create(vid=100, name=group.name, group=group)
        names = {1: "Ethernet1/1", 2: "Ethernet1/2", 3: "Ethernet2/1"}
        _seed(page, [sync_port(port, name, **port_vlans("access", 100)) for port, name in names.items()])

        tab = interface_tab(client, page)
        answered(choose_vlans(client, tab, page, 1, {100: scope_choice(groups[1].pk)}, everywhere=True))
        post_interface_sync(client, page, names, htmx=True, exclude_columns=("mac_address",))

        written = {row.name: row.untagged_vlan.group for row in Interface.objects.filter(name__in=names.values())}
        assert written == {"Ethernet1/1": groups[1], "Ethernet1/2": groups[1], "Ethernet2/1": groups[2]}

    def test_a_snapshot_of_a_hidden_chassis_master_gives_no_dialog(self, client, chassis):
        _first, second = chassis
        user = make_user_with_perms("iface-draft-member-only", [("view", Device)], constraints={"pk": second.pk})
        client.force_login(user)

        for dialog, kwargs in (("interface_vlans", {"row_key": "2001"}), ("interface_relationships", {})):
            assert client.get(dialog_url(second, dialog, **kwargs)).status_code == 404

    def test_a_chassis_without_a_master_refuses_the_row_and_its_dialog(self, client, chassis):
        first, _second = chassis
        first.virtual_chassis.master = None
        first.virtual_chassis.save()

        for route in ("interface_row", "interface_vlans"):
            response = client.get(dialog_url(first, route, row_key="2001"))
            assert (response.status_code, NO_MASTER_MESSAGE in response.content.decode()) == (409, True)


class TestTheSubmit:
    """A bulk submit claims the draft, writes the approved rows, and puts back every row that it did not write."""

    def test_the_written_rows_leave_the_selection(self, client, device):
        response = post_interface_sync(client, device, [11], htmx=True)

        assert answers_in_place(response)
        assert _names(device) == {"eth0", "eth1"}
        tab = interface_tab(client, device)
        assert response["X-Draft-Revision"] == tab.table["data-draft-revision"]
        assert tab.checked == [] and "data-evidence-changed" not in tab.rows["11"]

    def test_a_row_that_changed_after_its_selection_is_named_and_put_back(self, client, device):
        tab = select_interfaces(client, device, [10, 11])
        # The interface that the user approved is gone: the row would now create one.
        Interface.objects.filter(device=device, name="eth0").delete()

        response = submit_interfaces(client, device, tab)

        assert written_port_ids(response) == {11}
        assert any("eth0" in text for text in message_texts(response))
        assert interface_tab(client, device).rows["10"]["data-evidence-changed"] == "true"

    def test_a_submit_that_fails_puts_the_whole_selection_back(self, client, device):
        tab = select_interfaces(client, device, [10, 11])

        def fail_at_the_write(execute, sql, params, many, context):
            if sql.startswith(('INSERT INTO "dcim_interface"', 'UPDATE "dcim_interface"')):
                raise DatabaseError("The write failed.")
            return execute(sql, params, many, context)

        with connection.execute_wrapper(fail_at_the_write), pytest.raises(DatabaseError):
            submit_interfaces(client, device, tab)

        assert interface_tab(client, device).checked == ["10", "11"]

    def test_a_submit_that_fails_before_its_first_write_keeps_the_selection(self, client, device):
        tab = select_interfaces(client, device, [10, 11])

        def fail_at_the_name_rules(execute, sql, params, many, context):
            if "portstacklagpattern" in sql:
                raise DatabaseError("The read failed.")
            return execute(sql, params, many, context)

        with connection.execute_wrapper(fail_at_the_name_rules), pytest.raises(DatabaseError):
            submit_interfaces(client, device, tab)

        assert interface_tab(client, device).checked == ["10", "11"]

    @pytest.mark.parametrize("answer", ["fails", "refuses"])
    def test_a_submit_that_writes_nothing_puts_no_taken_row_back_after_the_option_is_off(self, client, device, answer):
        tab = select_interfaces(client, device, [20], auto_select=True)
        assert tab.checked == ["20", "21", "22"]
        window = Client()
        window.force_login(get_user(client))
        switched = []

        def switch_the_option_off(execute, sql, params, many, context):
            # The first lock of the sync transaction comes after the claim.
            if "FOR UPDATE" in sql and not switched:
                switched.append(True)
                answered(set_auto_select(window, interface_tab(window, device), False))
                if answer == "fails":
                    raise DatabaseError("The lock failed.")
            return execute(sql, params, many, context)

        with connection.execute_wrapper(switch_the_option_off):
            if answer == "fails":
                with pytest.raises(DatabaseError):
                    submit_interfaces(client, device, tab)
            else:
                # The page does not show the rows 21 and 22 as selected.
                page = draft_state(tab, checked=["20"])
                assert submit_interfaces(client, device, tab, page=page).status_code == 409

        assert switched
        after = interface_tab(client, device)
        assert (after.checked, after.table["data-draft-hidden"]) == (["20"], "0")

    def test_a_row_that_a_rule_withdraws_is_taken_again_when_the_rule_is_gone(self, client, device):
        tab = select_interfaces(client, device, [21], auto_select=True)
        rule = InterfaceTypeMapping.objects.create(action=InterfaceTypeMapping.ACTION_IGNORE, name_pattern="^po1$")
        # The approved rows link to the aggregate, which offers nothing now.
        assert written_port_ids(submit_interfaces(client, device, tab)) == set()
        rule.delete()

        response = answered(check_rows(client, interface_tab(client, device), [21]))

        assert (response.json()["checked"], response.json()["refused"]) == (["20", "21", "22"], [])

    def test_a_required_row_of_a_hidden_member_is_named_with_the_reason(self, client, signed_in):
        _vc, (first, second) = make_virtual_chassis_members("iface-draft-hidden-lag", 2)
        seed_mapping(first, SERVER_KEY, own=4320)
        bound_interface(second, "Port-channel1", 3100, iface_type="lag")
        ports = [sync_port(3100, "Port-channel1", if_type="ieee8023adLag"), sync_port(3101, "Ethernet1/1")]
        _seed(first, ports, [port_pair(3101, 3100)])
        writes = [(action, Interface) for action in ("view", "add", "change")]
        client.force_login(
            grant(make_user_with_perms("iface-draft-half", writes), "view", Device, constraints={"pk": first.pk})
        )

        response = post_interface_sync(client, first, [3101], htmx=True, auto_select=True)

        assert written_port_ids(response) == {3101}
        (text,) = [text for text in message_texts(response) if "Port-channel1" in text]
        assert TARGET_UNAVAILABLE_REASON in text and "None" not in text

    def test_a_selected_row_without_a_member_that_a_written_row_requires_is_named_once(self, client, chassis):
        first, _second = chassis
        _seed(
            first,
            [sync_port(3100, "uplinks", if_type="ieee8023adLag"), sync_port(3101, "eth3101")],
            [port_pair(3101, 3100)],
        )
        bound_interface(first, "eth3101", 3101)

        response = post_interface_sync(client, first, [3101, 3100], htmx=True, auto_select=True)

        assert written_port_ids(response) == {3101}
        # Once for the row, and once for the link of the written row that waits for it.
        assert " ".join(message_texts(response)).count("select the Virtual Chassis member that owns it") == 2

    def test_a_hidden_interface_with_the_reported_name_changes_nothing_that_the_page_signs(self, client, device):
        Interface.objects.filter(device=device, name="eth0").update(name="old0")
        user = make_user_with_perms("iface-draft-blind", [("view", Device)])
        for action in ("view", "add", "change"):
            user = grant(user, action, Interface, constraints={"description": ""})
        client.force_login(user)
        tab = select_interfaces(client, device, [10])
        before = _operation(tab, 10)

        Interface.objects.create(device=device, name="eth0", type="other", description="hidden")

        tab = interface_tab(client, device)
        assert _operation(tab, 10) == before and tab.checked == ["10"]
        assert written_port_ids(submit_interfaces(client, device, tab)) == {10}
        assert _names(device) == {"old0", "eth0"}

    def test_a_submit_of_another_revision_writes_nothing(self, client, device):
        tab = select_interfaces(client, device, [11])
        answered(check_rows(client, tab, [10]))

        response = submit_interfaces(client, device, tab)

        assert written_port_ids(response) == set()
        assert sorted(interface_tab(client, device).checked) == ["10", "11"]

    def test_a_written_row_keeps_its_choice(self, client, vlan_device):
        owner, (_first, second) = vlan_device
        chosen = {41: {100: scope_choice(second.pk)}}

        post_interface_sync(client, owner, [41], htmx=True, vlans=chosen, exclude_columns=())

        assert _operation(interface_tab(client, owner), 41).effects.vlans is not None
        assert TestTheVlanDialog()._shown(client, owner, 41) == {"vlan_100": scope_choice(second.pk)}

    def test_a_hidden_taken_parent_gets_the_vlan_of_its_stored_choice(self, client, signed_in):
        owner = seed_mapping(make_device("iface-draft-parent"), SERVER_KEY, own=4480)
        groups = [VLANGroup.objects.create(name=n, slug=n, scope=owner.site) for n in ("draft-pa", "draft-pb")]
        vlans = [VLAN.objects.create(vid=100, name=f"v-{group.slug}", group=group) for group in groups]
        parent = bound_interface(owner, "eth0", 1, iface_type="1000base-t")
        ports = [
            sync_port(1, "eth0", **port_vlans("access", 100)),
            sync_port(2, "eth0.100", if_type="l2vlan"),
        ]
        _seed(owner, ports, [port_pair(2, 1)])
        select_interfaces(client, owner, [2], auto_select=True, vlans={1: {100: scope_choice(groups[1].pk)}})
        tab = interface_tab(client, owner, interfaces_filter_name="eth0.100")
        assert (list(tab.rows), tab.table["data-draft-hidden"]) == (["2"], "1")

        response = submit_interfaces(client, owner, tab, exclude_columns=(), port_ids=[1, 2])

        assert written_port_ids(response) == {1, 2}
        parent.refresh_from_db()
        assert parent.untagged_vlan_id == vlans[1].pk

    def test_a_port_without_vlans_keeps_an_untagged_vlan_that_the_user_cannot_view(self, client, signed_in):
        owner = seed_mapping(make_device("iface-draft-hidden-vlan"), SERVER_KEY, own=4490)
        kept = VLAN.objects.create(vid=500, name="hidden")
        VLAN.objects.create(vid=100, name="shown")
        interface = bound_interface(owner, "eth0", 1)
        Interface.objects.filter(pk=interface.pk).update(mode="access", untagged_vlan=kept)
        _seed(owner, [sync_port(1, "eth0")])
        user = make_user_with_perms("iface-draft-vlan-viewer", [])
        for action, model in (("view", Device), ("view", Interface), ("add", Interface), ("change", Interface)):
            grant(user, action, model)
        grant(user, "view", VLAN, constraints={"vid": 100})
        grant(user, "view", VLANGroup)
        client.force_login(user)

        response = post_interface_sync(client, owner, [1], htmx=True, exclude_columns=())

        assert written_port_ids(response) == {1}
        interface.refresh_from_db()
        assert interface.untagged_vlan_id == kept.pk

    @pytest.mark.parametrize(
        "bound, taken, expected",
        [
            pytest.param(True, False, {1: "eth1", 2: "eth2"}, id="rename"),
            pytest.param(True, True, {1: "eth1", 2: "eth2"}, id="taken"),
            pytest.param(False, False, {1: "eth1"}, id="create"),
        ],
    )
    def test_a_name_that_another_row_of_the_submit_frees_is_not_given_away_unseen(
        self, client, signed_in, bound, taken, expected
    ):
        """Port 1 moves from eth0 to eth1; port 2 reports eth0, which the tab shows as in use."""
        owner = seed_mapping(make_device("iface-draft-swap"), SERVER_KEY, own=4471)
        bound_interface(owner, "eth0", 1)
        if bound:
            bound_interface(owner, "eth2", 2)
        ports = [sync_port(1, "eth1"), sync_port(2, "eth0", if_type="ieee8023adLag" if taken else "ethernetCsmacd")]
        _seed(owner, ports, [port_pair(1, 2)] if taken else ())
        tab = select_interfaces(client, owner, [1] if taken else [1, 2], auto_select=taken)
        assert tab.checked == (["1", "2"] if bound else ["1"])

        submit_interfaces(client, owner, tab)

        assert {read_mapping(i).own_id(SERVER_KEY): i.name for i in owner.interfaces.all()} == expected

    def test_a_member_whose_aggregate_is_missing_and_not_selected_is_written_without_the_link(self, client, device):
        response = post_interface_sync(client, device, [21], htmx=True)

        assert written_port_ids(response) == {21}
        assert device.interfaces.get(name="eth21").lag is None

    def test_a_virtual_machine_tab_selects_and_syncs(self, client, signed_in):
        vm = seed_mapping(make_vm("iface-draft-vm"), SERVER_KEY, own=4500)
        _seed(vm, [sync_port(51, "ens3"), sync_port(52, "ens4")])

        response = post_interface_sync(client, vm, [52], htmx=True)

        assert answers_in_place(response) and _names(vm) == {"ens4"}


class TestTheRowAction:
    """The Sync button of a row writes only this row."""

    def test_it_writes_the_shown_row_and_keeps_the_selection(self, client, device):
        select_interfaces(client, device, [10, 21], auto_select=True)

        response = sync_interface_row(client, device, 11)

        assert answers_in_place(response) and written_port_ids(response) == {11}
        tab = interface_tab(client, device)
        assert sorted(tab.checked) == ["10", "20", "21", "22"]
        assert response["X-Draft-Revision"] == tab.table["data-draft-revision"]

    def test_it_takes_no_related_row(self, client, device):
        set_auto_select(client, interface_tab(client, device), True)

        assert written_port_ids(sync_interface_row(client, device, 21)) == {21}

    def test_it_takes_its_row_out_of_the_selection(self, client, device):
        select_interfaces(client, device, [10, 11])

        sync_interface_row(client, device, 11)

        assert interface_tab(client, device).checked == ["10"]

    def test_a_row_that_changed_after_the_page_showed_it_is_not_written(self, client, device):
        tab = interface_tab(client, device)
        bound_interface(device, "eth1", 11)

        page = {**draft_state(tab), "evidence": tab.rows["11"]["data-evidence"]}
        response = submit_interfaces(client, device, tab, page=page, sync_one="11")

        assert written_port_ids(response) == set() and message_texts(response)

    @pytest.mark.parametrize("row_key", ["None", "", "0", "010", "x"])
    def test_a_value_that_names_no_row_writes_nothing(self, client, device, row_key):
        tab = interface_tab(client, device)

        response = submit_interfaces(client, device, tab, page=row_action_fields(tab, "10"), sync_one=row_key)

        assert answers_in_place(response) and written_port_ids(response) == set()

    def test_the_token_of_another_row_writes_nothing(self, client, device):
        tab = interface_tab(client, device)

        page = {**draft_state(tab), "evidence": tab.rows["10"]["data-evidence"]}
        response = submit_interfaces(client, device, tab, page=page, sync_one="11")

        assert written_port_ids(response) == set()


def test_a_rebind_reads_the_member_that_the_draft_holds(client, chassis):
    first, second = chassis
    holder = bound_interface(second, "mgmt", 61)
    answered(choose_member(client, interface_tab(client, first), 2002, second.pk))
    url = reverse(
        "plugins:netbox_librenms_plugin:rebind_interface_port", kwargs={"object_type": "device", "object_id": first.pk}
    )
    fields = {"server_key": SERVER_KEY, "rebind_one": "2002", "rebind_expected_port_2002": "61"}

    response = client.post(f"{url}?interface_name_field=ifName", fields, HTTP_HX_REQUEST="true")

    assert answers_in_place(response)
    holder.refresh_from_db()
    assert read_mapping(holder).own_id(SERVER_KEY) == 2002


@pytest.mark.parametrize(
    "dialog", ["interface_relationships", "netbox_only_interfaces", "interface_type_help", "interface_members"]
)
def test_each_dialog_of_the_tab_renders_on_demand(client, chassis, dialog):
    first, _second = chassis
    kwargs = {} if dialog == "interface_type_help" else {"object_type": "device", "pk": first.pk}

    response = client.get(
        reverse(f"plugins:netbox_librenms_plugin:{dialog}", kwargs=kwargs), {"server_key": SERVER_KEY}
    )

    assert response.status_code == 200
    assert "modal-title" in response.content.decode()
    assert "modal-title" not in interface_tab(client, first).html


@pytest.mark.parametrize("state", [SyncTabState.INVALIDATED, SyncTabState.REFRESH_FAILED])
@pytest.mark.parametrize("dialog", ["interface_relationships", "netbox_only_interfaces"])
def test_a_withheld_snapshot_gives_no_dialog(client, device, dialog, state, django_capture_on_commit_callbacks):
    """The payload can outlive its state, for example when the cleanup after a sync of another tab fails."""
    coordinator = SyncCacheConsistency(device)
    snapshot = source_cache.read(device, Resource.INTERFACES, SERVER_KEY)
    assert client.get(dialog_url(device, dialog)).status_code == 200
    if state is SyncTabState.INVALIDATED:
        with django_capture_on_commit_callbacks(execute=True):
            coordinator.schedule_mutation(SyncTab.VLANS, SERVER_KEY, actor_id=1)
    else:
        coordinator.mark_refresh_failure(SyncTab.INTERFACES, SERVER_KEY, actor_id=1)
    assert source_cache.store(device, Resource.INTERFACES, snapshot)
    assert coordinator.status(SERVER_KEY)[SyncTab.INTERFACES.value]["state"] == state.value
    assert source_cache.read(device, Resource.INTERFACES, SERVER_KEY) is not None

    assert client.get(dialog_url(device, dialog)).status_code == 404


@pytest.mark.parametrize(
    ("dialog", "kwargs", "query"),
    [
        ("interface_vlans", {"row_key": "2001"}, ""),
        ("interface_vlans", {"row_key": "2001"}, "&vid=100&vlan_100=global"),
        ("interface_members", {}, ""),
        ("interface_relationships", {}, ""),
        ("netbox_only_interfaces", {}, ""),
        ("interface_row", {"row_key": "2001"}, ""),
    ],
    ids=["VLANs", "a VLAN preview", "members", "relationships", "NetBox only", "one row"],
)
def test_a_read_of_a_dialog_or_a_row_keeps_the_draft_of_another_window(client, chassis, dialog, kwargs, query):
    """The other window changed the name field, so its draft has another scope than this read."""
    owner, _second = chassis
    interface_tab(client, owner)
    tab = interface_tab(client, owner, interface_name_field="ifDescr")
    answered(choose_member(client, tab, 2001, owner.pk))
    tab = interface_tab(client, owner, interface_name_field="ifDescr")

    response = client.get(f"{dialog_url(owner, dialog, **kwargs)}{query}")

    assert response.status_code == 200
    kept = interface_tab(client, owner, interface_name_field="ifDescr")
    assert [kept.table[name] for name in ("data-draft-id", "data-draft-revision")] == [
        tab.table[name] for name in ("data-draft-id", "data-draft-revision")
    ]
