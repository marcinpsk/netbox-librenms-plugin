"""
The VLANs tab on the user's selection draft: the scope choice, the row read, and the submits that read the draft.

Each test seeds a VLAN snapshot and drives the real endpoints with a signed-in client; the NetBox VLANs, the
VLAN groups and the object permissions are real.
"""

import json
import re
from html import unescape
from pathlib import Path

import pytest
from dcim.models import Device, Site
from django.urls import reverse
from ipam.models import VLAN, VLANGroup

from netbox_librenms_plugin.assessment.vlans import GLOBAL, scope_choice
from netbox_librenms_plugin.sync_rows import signed_operation
from netbox_librenms_plugin.tests._html_helpers import open_tags
from netbox_librenms_plugin.tests.conftest import (
    configure_default_librenms_server,
    make_device,
    make_superuser,
    make_vm,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.view_test_helpers import (
    answers_in_place,
    draft_state,
    draft_tab,
    grant,
    make_user_with_perms,
    row_action_fields,
    select_rows,
)
from netbox_librenms_plugin.tests.vlan_intent_helpers import message_texts, seed_vlans, sync, sync_url
from netbox_librenms_plugin.views.base.vlan_table_view import VLAN_DRAFT

pytestmark = pytest.mark.django_db

SERVER_KEY = "default"
SOURCE = [{"vlan_vlan": 300, "vlan_name": "Users"}, {"vlan_vlan": 310, "vlan_name": "Voice"}]


def _tab(client, device, **query):
    return draft_tab(client, device, "vlans", **query)


def _post(client, device, fields):
    """Post a submit of the tab as htmx does."""
    data = {"server_key": SERVER_KEY, "action": "create_vlans", **fields}
    return client.post(sync_url(device), data, HTTP_HX_REQUEST="true")


def _choose(client, tab, row, value, **state):
    """Post one scope choice as the page of *tab* does."""
    return client.post(tab.table["data-choice-url"], {**draft_state(tab, **state), "row": row, "value": value})


def _read(client, tab, row_key):
    """Read one row as the row read of the page of *tab* does."""
    return client.get(unescape(tab.rows[row_key]["hx-get"]))


def _row_html(html, row_key):
    for match in re.finditer(r"<tr\b[^>]*>.*?</tr>", html, re.S):
        if f'data-row-key="{row_key}"' in match.group(0):
            return match.group(0)
    raise AssertionError(f"no row {row_key}")


def _shown_scope(row_html):
    """Return the value of the option that the group select of the row shows."""
    (chosen,) = [attrs["value"] for attrs in open_tags(row_html, "option") if "selected" in attrs]
    return chosen


def _operation(tab, row_key):
    """Return the operation that the evidence of a shown row signs."""
    return signed_operation(tab.rows[row_key]["data-evidence"], VLAN_DRAFT.policy)


def _normalized_row(html):
    """Return the row markup with each token replaced by the operation that it signs; a token is new per render."""

    def payload(match):
        return f'data-evidence="{signed_operation(unescape(match.group(1)), VLAN_DRAFT.policy)!r}"'

    return re.sub(r"\s+", " ", re.sub(r'data-evidence="([^"]+)"', payload, html)).strip()


def _controls(html):
    """Return the attributes of each element of the row that a script reads, without the texts for the user."""
    texts = {"class", "title", "style"}
    return {
        tag: [{name: value for name, value in attrs.items() if name not in texts} for attrs in open_tags(html, tag)]
        for tag in ("tr", "td", "input", "noscript", "select", "option", "button")
    }


def _portable_row(html, groups):
    """Return the row markup with a fixed token, row read URL and group values, one line per row."""
    html = re.sub(r'data-evidence="[^"]+"', 'data-evidence="token"', html)
    html = re.sub(r'hx-get="[^"]+"', 'hx-get="/vlan-row/"', html)
    for index, group in enumerate(groups, start=1):
        html = html.replace(f'value="{scope_choice(group.pk)}"', f'value="group-{index}"')
    return re.sub(r"\s+", " ", html).strip()


@pytest.fixture
def device(client, settings):
    """
    Return a device whose VLAN 300 exists as "Users" in group A and nowhere else, and whose VLAN 310 is new.

    Group B is a second device group. The client is signed in as a superuser.
    """
    configure_default_librenms_server(settings)
    client.force_login(make_superuser("vlan-draft-user"))
    owner = seed_mapping(make_device("vlan-draft"), SERVER_KEY, own=4700)
    group_a = VLANGroup.objects.create(name="vlan-draft-a", slug="vlan-draft-a", scope=owner.site)
    group_b = VLANGroup.objects.create(name="vlan-draft-b", slug="vlan-draft-b", scope=owner.site)
    VLAN.objects.create(vid=300, name="Users", group=group_a)
    seed_vlans(owner, SOURCE)
    owner.groups = (group_a, group_b)
    return owner


class TestTheTab:
    """The tab renders every row from the user's draft, with the evidence of its scope and its proposed name."""

    def test_each_row_signs_its_scope_and_name(self, client, device):
        group_a, _group_b = device.groups
        shown = _tab(client, device)

        assert _operation(shown, "300").choices.group == group_a.pk
        assert _operation(shown, "310").choices.group is None
        assert _operation(shown, "310").effects.name == "Voice"

    def test_a_selected_row_renders_checked_on_the_next_render(self, client, device):
        select_rows(client, device, "vlans", ["310"])

        assert _tab(client, device).checked == ["310"]

    def test_a_row_read_is_the_row_of_the_tab_render(self, client, device):
        _group_a, group_b = device.groups
        select_rows(client, device, "vlans", ["300"], choices={"310": scope_choice(group_b.pk)})
        shown = _tab(client, device)

        for row_key in shown.rows:
            response = _read(client, shown, row_key)

            assert response.status_code == 200
            assert _normalized_row(response.content.decode()) == _normalized_row(_row_html(shown.html, row_key))

    def test_a_row_read_keeps_the_draft_of_another_name_field(self, client, device):
        """Another window changed the name field, so the row of this one has no draft."""
        shown = _tab(client, device, interface_name_field="ifName")
        other = _tab(client, device, interface_name_field="ifDescr")
        _choose(client, other, "300", scope_choice(device.groups[1].pk))
        before = _tab(client, device, interface_name_field="ifDescr")

        response = _read(client, shown, "300")

        assert response.status_code == 200
        after = _tab(client, device, interface_name_field="ifDescr")
        assert [after.table[name] for name in ("data-draft-id", "data-draft-revision")] == [
            before.table[name] for name in ("data-draft-id", "data-draft-revision")
        ]
        assert _shown_scope(_row_html(after.html, "300")) == scope_choice(device.groups[1].pk)

    def test_a_row_of_several_groups_offers_no_selection_until_the_user_chooses_a_scope(self, client, device):
        _group_a, group_b = device.groups
        VLAN.objects.create(vid=300, name="Users", group=group_b)
        shown = _tab(client, device)
        assert "data-evidence" not in shown.rows["300"]
        assert _shown_scope(_row_html(shown.html, "300")) == ""
        (box,) = [
            attrs for attrs in open_tags(_row_html(shown.html, "300"), "input") if attrs.get("type") == "checkbox"
        ][:1]
        assert "disabled" in box

        assert _choose(client, shown, "300", scope_choice(group_b.pk)).status_code == 204

        assert _operation(_tab(client, device), "300").choices.group == group_b.pk

    def test_the_group_select_is_required_only_on_a_row_with_a_scope(self, client, device):
        """A required select has no clear button; on a row without a scope it would stop the submit of the form."""
        _group_a, group_b = device.groups
        VLAN.objects.create(vid=300, name="Users", group=group_b)
        shown = _tab(client, device)

        required = {
            row_key: "required" in open_tags(_row_html(shown.html, row_key), "select")[0] for row_key in shown.rows
        }

        assert required == {"300": False, "310": True}

    def test_the_rows_of_the_browser_tests_are_the_rows_of_the_tab(self, client, device):
        """tests/browser/vlan_rows.html holds two rows with a scope around one without; no Django runs there."""
        VLAN.objects.create(vid=300, name="Users", group=device.groups[1])
        seed_vlans(device, [{"vlan_vlan": 290, "vlan_name": "Guests"}, *SOURCE])
        shown = _tab(client, device)

        rows = "\n".join(_portable_row(_row_html(shown.html, key), device.groups) for key in ("290", "300", "310"))

        assert _controls((Path(__file__).parent / "browser" / "vlan_rows.html").read_text()) == _controls(rows)

    @pytest.mark.parametrize(
        ("name", "method", "kwargs"),
        [
            ("vlan_selection", "post", {}),
            ("vlan_selection_clear", "post", {}),
            ("vlan_selection_choice", "post", {}),
            ("vlan_row", "get", {"row_key": "300"}),
        ],
    )
    def test_only_a_device_has_the_draft_views(self, client, device, name, method, kwargs):
        machine = seed_mapping(make_vm("vlan-draft-vm"), SERVER_KEY, own=4701)
        url = reverse(
            f"plugins:netbox_librenms_plugin:{name}",
            kwargs={"object_type": "virtualmachine", "pk": machine.pk, **kwargs},
        )
        fields = {
            **draft_state(_tab(client, device)),
            "row": "300",
            "value": GLOBAL,
            "assignments": json.dumps({"300": {"state": "none"}}),
        }

        def status():
            query = fields if method == "post" else None
            return getattr(client, method)(f"{url}?server_key={SERVER_KEY}", query).status_code

        assert status() == 404
        # A VM holds no VLAN snapshot, so only the missing permission tells the row read of a VM from the refusal.
        client.force_login(make_user_with_perms("vlan-draft-device-reader", [("view", Device)]))
        assert status() == 404

    @pytest.mark.parametrize("value", ["None", "", "0", "0300", "4095"])
    def test_a_command_refuses_a_row_key_that_is_no_canonical_vid(self, client, device, value):
        shown = _tab(client, device)
        fields = {**draft_state(shown), "assignments": json.dumps({value: {"state": "none"}})}

        assert client.post(shown.table["data-selection-url"], fields).status_code == 400


class TestTheHiddenSelection:
    """The page states the number of selected rows that it does not show, because the submit writes them too."""

    def test_the_selected_rows_that_the_page_does_not_show_are_counted(self, client, device):
        select_rows(client, device, "vlans", ["300", "310"])

        assert _tab(client, device, vlans_q="Voice").table["data-draft-hidden"] == "1"
        assert _tab(client, device).table["data-draft-hidden"] == "0"

    def test_an_invalid_filter_shows_no_row_and_keeps_the_draft_on_the_page(self, client, device):
        select_rows(client, device, "vlans", ["300", "310"])

        # The search is longer than a filter takes, so the tab shows no row.
        shown = _tab(client, device, vlans_q="x" * 300)

        assert "data-filter-invalid" in shown.html
        assert shown.rows == {}
        assert shown.table["data-draft-hidden"] == "2"
        # The page keeps the draft that Clear and the submit name.
        assert client.post(shown.table["data-clear-url"], draft_state(shown)).status_code == 204
        assert _tab(client, device).checked == []

    def test_clear_takes_only_the_rows_that_the_page_does_not_show_and_keeps_their_scopes(self, client, device):
        _group_a, group_b = device.groups
        select_rows(client, device, "vlans", ["300", "310"], choices={"300": scope_choice(group_b.pk)})
        shown = _tab(client, device, vlans_q="Voice")

        response = client.post(shown.table["data-clear-url"], draft_state(shown))

        assert response["X-Draft-Hidden"] == "0"
        after = _tab(client, device)
        assert after.checked == ["310"]
        assert _shown_scope(_row_html(after.html, "300")) == scope_choice(group_b.pk)

    def test_a_submit_of_a_page_that_did_not_state_a_hidden_row_writes_nothing(self, client, device):
        select_rows(client, device, "vlans", ["300", "310"])
        shown = _tab(client, device, vlans_q="Voice")

        response = _post(
            client, device, draft_state(shown, hidden_rows=draft_state(_tab(client, device))["hidden_rows"])
        )

        assert response.status_code == 409
        assert not VLAN.objects.filter(vid=310).exists()
        assert _tab(client, device).checked == ["300", "310"]


class TestTheScopeChoice:
    """A scope choice is a draft command; the row read shows the row compared in that scope."""

    def test_a_choice_names_the_row_and_its_read_compares_the_vlan_in_that_group(self, client, device):
        _group_a, group_b = device.groups
        shown = _tab(client, device)
        assert 'name="sync_one"' not in _row_html(shown.html, "300")

        response = _choose(client, shown, "300", scope_choice(group_b.pk))

        assert response.status_code == 204
        assert json.loads(response["HX-Trigger"]) == {"lnms-row-stale": {"key": "300"}}
        row = _read(client, shown, "300").content.decode()
        assert _shown_scope(row) == scope_choice(group_b.pk)
        # Group B has no VLAN 300, so the row now offers to create one.
        assert 'name="sync_one" value="300"' in row

    def test_a_row_read_answers_a_row_that_its_choice_moves_out_of_the_filter(self, client, device):
        _group_a, group_b = device.groups
        shown = _tab(client, device, vlans_sync_state="matching")
        assert list(shown.rows) == ["300"]

        _choose(client, shown, "300", scope_choice(group_b.pk))
        response = _read(client, shown, "300")

        assert response.status_code == 200
        assert _shown_scope(response.content.decode()) == scope_choice(group_b.pk)

    def test_a_choice_on_a_selected_row_asks_to_select_it_again(self, client, device):
        _group_a, group_b = device.groups
        select_rows(client, device, "vlans", ["310"])

        _choose(client, _tab(client, device), "310", scope_choice(group_b.pk))

        after = _tab(client, device)
        assert after.checked == []
        assert after.rows["310"]["data-evidence-changed"] == "true"

    def test_choosing_the_scope_the_row_shows_stores_no_choice(self, client, device):
        group_a, group_b = device.groups
        assert _choose(client, _tab(client, device), "300", scope_choice(group_a.pk)).status_code == 204

        # The row still follows the automatic rule, so a VLAN that moves takes the row with it.
        VLAN.objects.filter(vid=300).update(group=group_b)

        assert _operation(_tab(client, device), "300").choices.group == group_b.pk

    def test_a_chosen_scope_stays_when_the_automatic_scope_moves(self, client, device):
        group_a, group_b = device.groups
        VLAN.objects.create(vid=300, name="Users")
        assert _choose(client, _tab(client, device), "300", GLOBAL).status_code == 204

        VLAN.objects.filter(vid=300, group=group_a).update(group=group_b)

        assert _operation(_tab(client, device), "300").choices.group is None

    def test_a_group_outside_the_scope_of_the_device_answers_404_and_stores_nothing(self, client, device):
        elsewhere = Site.objects.create(name="vlan-draft-elsewhere", slug="vlan-draft-elsewhere")
        foreign = VLANGroup.objects.create(name="vlan-draft-foreign", slug="vlan-draft-foreign", scope=elsewhere)
        shown = _tab(client, device)

        response = _choose(client, shown, "310", scope_choice(foreign.pk))

        assert response.status_code == 404
        # Also not when the group comes into the scope of the device later.
        foreign.scope = device.site
        foreign.save()
        after = _tab(client, device)
        assert after.table["data-draft-revision"] == shown.table["data-draft-revision"]
        assert _operation(after, "310").choices.group is None

    @pytest.mark.parametrize("value", [None, "", "7", "group:", "group:0", "group:x", "Global"])
    def test_a_value_that_is_no_scope_choice_is_refused(self, client, device, value):
        shown = _tab(client, device)

        response = client.post(
            shown.table["data-choice-url"],
            {**draft_state(shown), "row": "310", **({} if value is None else {"value": value})},
        )

        assert response.status_code == 400

    @pytest.mark.parametrize(
        ("row", "status"),
        [
            (None, 400),
            ("", 400),
            (" ", 400),
            ("abc", 400),
            ("0", 400),
            ("5000", 400),
            ("501.0", 400),
            ("0300", 400),
            (" 300 ", 400),
            ("999", 404),
        ],
    )
    def test_a_choice_for_no_current_row_is_refused(self, client, device, row, status):
        shown = _tab(client, device)
        fields = {} if row is None else {"row": row}

        response = client.post(shown.table["data-choice-url"], {**draft_state(shown), "value": GLOBAL, **fields})

        assert response.status_code == status
        assert _tab(client, device).table["data-draft-revision"] == shown.table["data-draft-revision"]


class TestTheSubmit:
    """A bulk submit claims the draft, writes the approved rows and puts back every row that it did not write."""

    def test_the_submit_creates_the_vlan_in_the_chosen_group_and_unchecks_the_row(self, client, device):
        _group_a, group_b = device.groups
        state = select_rows(client, device, "vlans", ["310"], choices={"310": scope_choice(group_b.pk)})

        response = _post(client, device, state)

        assert answers_in_place(response)
        assert list(VLAN.objects.filter(vid=310).values_list("group_id", "name")) == [(group_b.pk, "Voice")]
        after = _tab(client, device)
        assert response["X-Draft-Revision"] == after.table["data-draft-revision"]
        assert after.checked == []
        assert "data-evidence-changed" not in after.rows["310"]

    def test_a_row_that_changed_after_its_selection_is_named_and_put_back(self, client, device):
        _group_a, group_b = device.groups
        state = select_rows(client, device, "vlans", ["310"], choices={"310": scope_choice(group_b.pk)})
        # Another user creates the VLAN in the group that the row writes to.
        VLAN.objects.create(vid=310, name="Phones", group=group_b)

        response = _post(client, device, state)

        assert list(VLAN.objects.filter(vid=310).values_list("name", flat=True)) == ["Phones"]
        assert any("310" in text for text in message_texts(response))
        assert _tab(client, device).rows["310"]["data-evidence-changed"] == "true"

    def test_a_submit_of_an_older_revision_writes_nothing(self, client, device):
        state = select_rows(client, device, "vlans", ["310"])
        select_rows(client, device, "vlans", ["300"])

        response = _post(client, device, state)

        assert answers_in_place(response)
        assert "X-Draft-Revision" not in response
        assert not VLAN.objects.filter(vid=310).exists()
        assert _tab(client, device).checked == ["300", "310"]

    def test_a_rename_disclosure_keeps_the_row_selected_and_names_the_revision(self, client, device):
        VLAN.objects.filter(vid=300).update(name="Staff")

        response = _post(client, device, select_rows(client, device, "vlans", ["300", "310"]))

        assert [conflict["vid"] for conflict in response.context["conflicts"]] == [300]
        assert json.loads(response["HX-Trigger"]) == {"lnms-results-stale": None}
        assert VLAN.objects.filter(vid=310, name="Voice").exists()
        assert not VLAN.objects.filter(vid=300, name="Users").exists()
        after = _tab(client, device)
        assert response["X-Draft-Revision"] == after.table["data-draft-revision"]
        assert after.checked == ["300"]

    def test_a_row_whose_group_the_user_can_no_longer_view_leaves_the_selection(self, client, device):
        from users.models import ObjectPermission

        _group_a, group_b = device.groups
        user = make_user_with_perms("vlan-draft-group-grant", [("view", Device), ("add", VLAN), ("change", VLAN)])
        grant(user, "view", VLAN)
        grant(user, "view", VLANGroup, name="vlan-draft-group-view")
        client.force_login(user)
        state = select_rows(client, device, "vlans", ["310"], choices={"310": scope_choice(group_b.pk)})
        ObjectPermission.objects.filter(name="vlan-draft-group-view").delete()
        shown = _tab(client, device)
        assert (shown.checked, shown.rows["310"]["data-evidence-changed"]) == ([], "true")

        response = _post(client, device, state)

        assert not VLAN.objects.filter(vid=310).exists()
        assert any("310" in text for text in message_texts(response))
        # The row keeps the choice, but the user must select a scope that shows before the row offers anything.
        after = _tab(client, device)
        assert "data-evidence" not in after.rows["310"]
        assert _shown_scope(_row_html(after.html, "310")) == ""
        # The user cannot unselect such a row, so the submit did.
        assert "data-evidence-changed" not in after.rows["310"]
        assert after.table["data-draft-hidden"] == "0"
        grant(user, "view", VLANGroup, name="vlan-draft-group-view-again")
        assert _shown_scope(_row_html(_tab(client, device).html, "310")) == scope_choice(group_b.pk)

    def test_a_row_that_waits_for_a_changed_row_is_refused_with_its_own_reason(self, client, device):
        group_a, _group_b = device.groups
        # The rename of VLAN 300 frees the name that VLAN 310 takes, so the two rows are one group of changes.
        VLAN.objects.filter(vid=300).update(name="Voice")
        state = select_rows(client, device, "vlans", ["300", "310"], choices={"310": scope_choice(group_a.pk)})
        VLAN.objects.filter(vid=300).update(name="Phones")

        response = _post(client, device, state)

        changed, waits = sorted(text for text in message_texts(response) if "not synced" in text)
        assert (changed.startswith("VLAN 300: "), "target" in changed) == (True, True)
        assert waits.startswith("VLAN 310: ") and "VLAN 300" in waits
        assert "target" not in waits
        assert not VLAN.objects.filter(vid=310).exists()
        after = _tab(client, device)
        assert (after.checked, after.rows["300"]["data-evidence-changed"]) == (["310"], "true")

    def test_an_exchange_of_two_names_is_not_told_as_a_change(self, client, device):
        group_a, _group_b = device.groups
        VLAN.objects.filter(vid=300).update(name="Voice")
        VLAN.objects.create(vid=310, name="Users", group=group_a)

        response = _post(client, device, select_rows(client, device, "vlans", ["300", "310"]))

        (refusal,) = [text for text in message_texts(response) if "VLAN 300" in text]
        assert "VLAN 310" in refusal and "schedule.cycle" in refusal
        assert _tab(client, device).checked == ["300", "310"]

    def test_the_cleared_notice_stays_until_the_first_selection(self, client, device):
        select_rows(client, device, "vlans", ["310"])
        seed_vlans(device, SOURCE)
        page = reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk])

        # The page of another tab renders the pane of the VLANs tab too.
        other = client.get(page, {"tab": "ipaddresses", "server_key": SERVER_KEY}).content.decode()
        assert 'id="librenms-vlan-table"' in other
        assert ["data-selection-cleared" in _tab(client, device).html for _read in range(2)] == [True, True]

        select_rows(client, device, "vlans", ["310"])
        assert "data-selection-cleared" not in _tab(client, device).html

    def test_a_refresh_after_a_sync_of_every_selected_row_gives_no_cleared_notice(self, client, device):
        _group_a, group_b = device.groups
        state = select_rows(client, device, "vlans", ["310"], choices={"310": scope_choice(group_b.pk)})
        _post(client, device, state)
        assert VLAN.objects.filter(vid=310, group=group_b).exists()

        seed_vlans(device, SOURCE)

        assert "data-selection-cleared" not in _tab(client, device).html

    def test_the_rows_that_are_refused_for_one_reason_share_one_message(self, client, device):
        rows = [{"vlan_vlan": vid, "vlan_name": f"Net {vid}"} for vid in (320, 321, 322)]
        seed_vlans(device, [*SOURCE, *rows])
        state = select_rows(client, device, "vlans", ["300", "320", "321", "322"])
        for vid in (320, 321, 322):
            VLAN.objects.create(vid=vid, name=f"Other {vid}")

        response = _post(client, device, state)

        (refusal,) = [text for text in message_texts(response) if "VLAN 32" in text]
        assert all(f"VLAN {vid}" in refusal for vid in (320, 321, 322))

    def test_a_write_that_fails_says_nothing_of_the_refused_rows(self, client, device, monkeypatch):
        """The whole claim goes back, so a text about a row that left the selection would be false."""
        _group_a, group_b = device.groups
        seed_vlans(device, [*SOURCE, {"vlan_vlan": 320, "vlan_name": "Guests"}])
        state = select_rows(client, device, "vlans", ["310", "320"], choices={"310": scope_choice(group_b.pk)})
        group_b.delete()

        def broken(*_args, **_kwargs):
            raise RuntimeError("the database is gone")

        client.raise_request_exception = False
        with monkeypatch.context() as patch:
            patch.setattr(VLAN, "save", broken)
            response = _post(client, device, state)

        assert response.status_code == 500
        assert message_texts(response) == []
        after = _tab(client, device)
        assert (after.checked, after.rows["310"]["data-evidence-changed"]) == (["320"], "true")

    def test_one_submit_settles_a_written_a_refused_a_withdrawn_and_a_hidden_row(self, client, device):
        _group_a, group_b = device.groups
        VLAN.objects.filter(vid=300).update(name="Desk users")
        names = {290: "Desk guests", 300: "Desk users", 310: "Desk voice", 320: "Storage"}
        seed_vlans(device, [{"vlan_vlan": vid, "vlan_name": name} for vid, name in names.items()])
        choice = scope_choice(group_b.pk)
        select_rows(client, device, "vlans", ["290", "300", "310", "320"], choices={"310": choice})
        VLAN.objects.filter(vid=300).update(name="Changed")
        VLAN.objects.create(vid=320, name="Changed too")
        group_b.delete()
        shown = _tab(client, device, vlans_q="Desk")
        assert (shown.checked, shown.table["data-draft-hidden"]) == (["290"], "1")

        response = _post(client, device, draft_state(shown))

        assert VLAN.objects.filter(vid=290, name="Desk guests").exists()
        assert sorted(VLAN.objects.filter(vid__in=(300, 310, 320)).values_list("vid", "name")) == [
            (300, "Changed"),
            (320, "Changed too"),
        ]
        after = _tab(client, device, vlans_q="Desk")
        assert response["X-Draft-Revision"] == after.table["data-draft-revision"]
        # The hidden row was refused, so it stays selected; the withdrawn row and the written row do not.
        assert after.table["data-draft-hidden"] == "1"
        assert after.checked == []
        marked = [key for key, attrs in after.rows.items() if "data-evidence-changed" in attrs]
        assert marked == ["300"]


class TestTheRowAction:
    """``sync_one`` writes only the row as its page shows it."""

    def test_sync_one_writes_and_releases_its_row_and_keeps_the_other_selection(self, client, device):
        select_rows(client, device, "vlans", ["300", "310"])
        shown = _tab(client, device)
        VLAN.objects.filter(vid=300).update(description="read before the write")

        response = _post(client, device, {"sync_one": "310", **row_action_fields(shown, "310")})

        assert VLAN.objects.filter(vid=310, name="Voice").exists()
        after = _tab(client, device)
        assert after.checked == ["300"]
        assert "data-evidence-changed" not in after.rows["310"]
        assert response["X-Draft-Revision"] == after.table["data-draft-revision"]

    def test_a_row_action_of_another_revision_writes_nothing(self, client, device):
        fields = row_action_fields(_tab(client, device), "310")
        select_rows(client, device, "vlans", ["300"])

        response = _post(client, device, {"sync_one": "310", **fields})

        assert answers_in_place(response)
        assert message_texts(response)
        assert not VLAN.objects.filter(vid=310).exists()

    def test_a_row_action_with_the_evidence_of_another_row_writes_nothing(self, client, device):
        response = _post(client, device, {"sync_one": "300", **row_action_fields(_tab(client, device), "310")})

        assert message_texts(response)
        assert not VLAN.objects.filter(vid=310).exists()


class TestTheDraftAfterAWrite:
    """The draft keeps the scope choices across a write, and a failure leaves exactly the rows that it did not write."""

    def test_a_written_row_keeps_its_scope(self, client, device):
        state = select_rows(client, device, "vlans", ["300"], choices={"300": GLOBAL})

        _post(client, device, state)

        assert VLAN.objects.filter(vid=300, group__isnull=True, name="Users").exists()
        after = _tab(client, device)
        assert after.checked == []
        assert "data-evidence-changed" not in after.rows["300"]
        # The row still shows the global VLAN that the sync wrote, not the VLAN of group A.
        assert _shown_scope(_row_html(after.html, "300")) == GLOBAL

    def test_a_confirmed_rename_unchecks_the_row_keeps_its_scope_and_names_the_revision(self, client, device):
        VLAN.objects.create(vid=300, name="Staff")
        disclosure = _post(client, device, select_rows(client, device, "vlans", ["300"], choices={"300": GLOBAL}))
        tokens = [conflict["token"] for conflict in disclosure.context["conflicts"]]

        response = sync(client, device, tokens, confirm=True, **draft_state(_tab(client, device)))

        assert answers_in_place(response)
        assert "closeModal" in json.loads(response["HX-Trigger"])
        assert VLAN.objects.filter(vid=300, group__isnull=True, name="Users").exists()
        after = _tab(client, device)
        assert response["X-Draft-Revision"] == after.table["data-draft-revision"]
        assert after.checked == []
        assert "data-evidence-changed" not in after.rows["300"]
        assert _shown_scope(_row_html(after.html, "300")) == GLOBAL

    def test_a_confirmation_that_checks_no_change_keeps_the_dialog_open(self, client, device):
        VLAN.objects.filter(vid=300).update(name="Staff")
        _post(client, device, select_rows(client, device, "vlans", ["300"]))

        response = sync(client, device, [], confirm=True)

        assert response["HX-Reswap"] == "none"
        assert "HX-Trigger" not in response
        assert message_texts(response)

    def test_a_failure_before_the_commit_puts_the_selection_back(self, client, device, monkeypatch):
        state = select_rows(client, device, "vlans", ["310"])

        def broken(*_args, **_kwargs):
            raise RuntimeError("the database is gone")

        monkeypatch.setattr(VLAN, "save", broken)
        with pytest.raises(RuntimeError):
            _post(client, device, state)

        assert _tab(client, device).checked == ["310"]


@pytest.mark.django_db(transaction=True)
def test_a_failure_after_the_commit_keeps_the_written_row_out_of_the_selection(client, device):
    """A commit callback that fails leaves the VLAN written, so its approval is spent."""
    from django.db import transaction
    from django.db.models.signals import post_save

    state = select_rows(client, device, "vlans", ["300", "310"], choices={"310": scope_choice(device.groups[1].pk)})

    def fail_after_commit(sender, **kwargs):
        def fail():
            raise RuntimeError("the callback failed")

        transaction.on_commit(fail)

    post_save.connect(fail_after_commit, sender=VLAN, weak=False, dispatch_uid="vlan-draft-post-commit")
    try:
        with pytest.raises(RuntimeError):
            _post(client, device, state)
    finally:
        post_save.disconnect(sender=VLAN, dispatch_uid="vlan-draft-post-commit")

    assert VLAN.objects.filter(vid=310, name="Voice").exists()
    after = _tab(client, device)
    assert after.checked == []
    assert "data-evidence-changed" not in after.rows["310"]
    assert _shown_scope(_row_html(after.html, "310")) == scope_choice(device.groups[1].pk)


def test_a_stale_group_of_a_dialog_gets_one_message_for_all_its_rows(client, device):
    """The two changes are confirmed together, and only VLAN 300 changed, so no text says that VLAN 310 did."""
    group_a, _group_b = device.groups
    VLAN.objects.filter(vid=300).update(name="Voice")
    chosen = {"310": scope_choice(group_a.pk)}
    select_rows(client, device, "vlans", [], choices=chosen)
    shown = _tab(client, device)
    tokens = [shown.rows[key]["data-evidence"] for key in ("300", "310")]
    VLAN.objects.filter(vid=300).update(name="Phones")

    response = sync(client, device, tokens, confirm=True)

    (refusal,) = [text for text in message_texts(response) if "VLAN 3" in text]
    assert "VLAN 300" in refusal and "VLAN 310" in refusal and "target" in refusal
    assert not VLAN.objects.filter(vid=310).exists()
