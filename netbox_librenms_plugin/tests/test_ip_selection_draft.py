"""
The IP tab's selection draft, end to end: the draft commands, the row read, and the bulk submit that claims the draft.

Each test refreshes the real tab from a loopback LibreNMS, then drives the real endpoints with a signed-in
client: the tab render, the selection and choice commands, the row read and the sync POST. NetBox rows are real.
"""

import json
import re
from html import unescape

import pytest
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse
from ipam.models import VRF, IPAddress
from netaddr import IPNetwork

from netbox_librenms_plugin.models import IPAddressMapping
from netbox_librenms_plugin.selection_draft import Assignment, Intent
from netbox_librenms_plugin.sync_rows import IP_DRAFT, signed_operation
from netbox_librenms_plugin.tests._html_helpers import open_tags
from netbox_librenms_plugin.tests.conftest import (
    make_device,
    make_interface,
    make_ip,
    make_superuser,
    transactional_db_with_all_apps,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.test_ip_address_sync_safety import _ip_row, _seed_ip_rows, _serve_librenms_ip_rows
from netbox_librenms_plugin.tests import test_ip_row_vrf_create
from netbox_librenms_plugin.views.sync.ip_addresses import SELECTION_CHANGED
from netbox_librenms_plugin.tests.view_test_helpers import (
    grant,
    ip_tab,
    make_user_with_perms,
    draft_state,
    select_ip_rows,
    submit_ip_selection,
    acknowledged,
    answers_in_place,
    switch_set_primary_ip,
)

pytestmark = pytest.mark.django_db

# A fixture: a tab refreshed from a recording whose rows offer Create VRF.
seeded = test_ip_row_vrf_create.seeded
RD_ROWS = test_ip_row_vrf_create.RD_ROWS

SERVER_KEY = "default"
HTMX = {"HTTP_HX_REQUEST": "true"}
CREATE_ROW = "198.18.60.10/24"
NO_INTERFACE_ROW = "198.18.60.11/24"
MANAGEMENT_ROW = "198.18.60.12/24"


def _refreshed(client, live_librenms, name, rows, *, management_ip="198.18.0.254"):
    """Serve *rows* from the loopback LibreNMS and refresh the device's IP tab as a user does it."""
    _serve_librenms_ip_rows(live_librenms.server, rows, device_name=name, management_ip=management_ip)
    device = seed_mapping(make_device(name), SERVER_KEY, own=42)
    for row in rows:
        if row["interface"].startswith("eth"):
            make_interface(device, row["interface"], iface_type="1000base-t")
    response = client.post(
        reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[device.pk]),
        {"server_key": SERVER_KEY, "interface_name_field": "ifName"},
        **HTMX,
    )
    assert response.status_code == 200
    return device


@pytest.fixture
def tab(client, live_librenms):
    """Return a device whose tab has a row to create on eth10, a row without a NetBox interface and the management row."""
    client.force_login(make_superuser("ip-draft-user"))
    rows = [
        _ip_row("198.18.60.10", 7610, "eth10"),
        _ip_row("198.18.60.11", 7611, "lo-missing"),
        _ip_row("198.18.60.12", 7612, "eth12"),
    ]
    return _refreshed(client, live_librenms, "ip-draft-device", rows, management_ip="198.18.60.12")


def _checked(tab_state, row_key):
    (box,) = [
        attrs for attrs in open_tags(_row_html(tab_state.html, row_key), "input") if attrs.get("name") == "select"
    ]
    return "checked" in box


def _row_html(html, row_key):
    for match in re.finditer(r"<tr\b[^>]*>.*?</tr>", html, re.S):
        if f'data-row-key="{row_key}"' in unescape(match.group(0)):
            return match.group(0)
    raise AssertionError(f"no row {row_key}")


def _command(client, url, **fields):
    return client.post(url, fields)


def _select(client, state, rows, revision=None):
    assignments = {row: {"state": "on", "token": state.rows[row]["data-evidence"]} for row in rows}
    return _command(
        client,
        state.table["data-selection-url"],
        **draft_state(state, revision=revision),
        assignments=json.dumps(assignments),
    )


def _choose(client, state, row, value, revision=None):
    return _command(
        client,
        state.table["data-choice-url"],
        **draft_state(state, revision=revision),
        row=row,
        value=value,
    )


def _row_read(client, row_url):
    return client.get(unescape(row_url))


def _normalized_row(html):
    """Return the row markup with its whitespace collapsed and its token replaced by the operation that it signs."""

    def payload(match):
        return f'data-evidence="{signed_operation(unescape(match.group(1)), IP_DRAFT.policy)!r}"'

    return re.sub(r"\s+", " ", re.sub(r'data-evidence="([^"]+)"', payload, html)).strip()


def _messages(response):
    return [str(message) for message in get_messages(response.wsgi_request)]


def test_the_tab_says_beside_its_button_that_a_sync_needs_javascript(client, tab):
    before_the_button = ip_tab(client, tab).html.split('form="ipaddress-sync-form"')[0]

    (line,) = re.findall(r"<noscript>(.+?)</noscript>", before_the_button, re.S)
    assert "<button" not in line and re.sub(r"<[^>]+>|\s", "", line)


class TestTheRowRead:
    """The row read answers the row exactly as the tab renders it, for the same draft."""

    def test_a_row_read_is_the_row_of_the_tab_render(self, client, tab):
        blue = VRF.objects.create(name="draft-blue")
        state = ip_tab(client, tab)
        revision = int(_select(client, state, [MANAGEMENT_ROW])["X-Draft-Revision"])
        _choose(client, state, CREATE_ROW, str(blue.pk), revision=revision)
        state = ip_tab(client, tab)

        for row_key, attrs in state.rows.items():
            response = _row_read(client, attrs["hx-get"])

            assert response.status_code == 200
            assert response["Cache-Control"] == "no-store"
            assert _normalized_row(response.content.decode()) == _normalized_row(_row_html(state.html, row_key))

    def test_a_row_read_names_the_row_to_read_it_again(self, client, tab):
        attrs = ip_tab(client, tab).rows[CREATE_ROW]

        (row,) = open_tags(_row_read(client, attrs["hx-get"]).content.decode(), "tr")

        assert (row["hx-get"], row["hx-trigger"], row["hx-swap"]) == (attrs["hx-get"], "librenms:row-read", "outerHTML")

    def test_an_unknown_row_or_a_hidden_subject_answers_404(self, client, tab):
        url = ip_tab(client, tab).rows[CREATE_ROW]["hx-get"]
        assert _row_read(client, url.replace("198.18.60.10", "198.18.60.99")).status_code == 404

        outsider = Client()
        outsider.force_login(make_user_with_perms("ip-draft-outsider", []))
        assert _row_read(outsider, url).status_code in (403, 404)


class TestTheSelectionCommand:
    """A selection is an absolute state with the row's evidence, applied only to the draft revision the page shows."""

    def test_a_selected_row_renders_checked_on_the_next_render(self, client, tab):
        state = ip_tab(client, tab)

        response = _select(client, state, [CREATE_ROW])

        assert response.status_code == 204
        assert int(response["X-Draft-Revision"]) == int(state.table["data-draft-revision"]) + 1
        after = ip_tab(client, tab)
        assert _checked(after, CREATE_ROW)
        assert not _checked(after, NO_INTERFACE_ROW)
        assert after.table["data-draft-revision"] == response["X-Draft-Revision"]

    def test_a_command_of_an_older_revision_conflicts_and_changes_nothing(self, client, tab):
        state = ip_tab(client, tab)
        assert _select(client, state, [CREATE_ROW]).status_code == 204

        response = _select(client, state, [NO_INTERFACE_ROW])

        assert response.status_code == 409
        after = ip_tab(client, tab)
        assert _checked(after, CREATE_ROW) and not _checked(after, NO_INTERFACE_ROW)

    def test_a_token_of_another_row_or_no_token_is_refused(self, client, tab):
        state = ip_tab(client, tab)
        other_token = state.rows[NO_INTERFACE_ROW]["data-evidence"]
        url, revision = state.table["data-selection-url"], state.table["data-draft-revision"]

        for value in ({"state": "on", "token": other_token}, {"state": "on"}, {"state": "maybe"}, "on"):
            response = _command(client, url, **draft_state(state), assignments=json.dumps({CREATE_ROW: value}))
            assert response.status_code == 400, value
        assert ip_tab(client, tab).table["data-draft-revision"] == revision

    def test_the_unload_beacon_posts_a_form_with_the_csrf_token(self, tab):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(make_superuser("ip-draft-user"))
        page = browser.get(reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[tab.pk]))
        state = ip_tab(browser, tab)
        assignments = json.dumps({CREATE_ROW: {"state": "on", "token": state.rows[CREATE_ROW]["data-evidence"]}})
        fields = {
            **draft_state(state),
            "assignments": assignments,
        }

        assert browser.post(unescape(state.table["data-selection-url"]), fields).status_code == 403
        fields["csrfmiddlewaretoken"] = page.cookies["csrftoken"].value
        assert browser.post(unescape(state.table["data-selection-url"]), fields).status_code == 204
        assert _checked(ip_tab(browser, tab), CREATE_ROW)


class TestTheVrfChoice:
    """A VRF choice is a command; the row read then shows the row in that VRF."""

    def test_a_choice_names_the_row_and_its_read_shows_the_vrf(self, client, tab):
        blue = VRF.objects.create(name="choice-blue")
        state = ip_tab(client, tab)

        response = _choose(client, state, CREATE_ROW, str(blue.pk))

        assert response.status_code == 204
        assert json.loads(response["HX-Trigger"]) == {"lnms-row-stale": {"key": CREATE_ROW}}
        row = _row_read(client, state.rows[CREATE_ROW]["hx-get"]).content.decode()
        assert re.search(rf'<option value="{blue.pk}"\s+selected>', row)

    def test_a_choice_on_a_selected_row_asks_to_select_it_again(self, client, tab):
        blue = VRF.objects.create(name="choice-reselect")
        state = ip_tab(client, tab)
        revision = int(_select(client, state, [CREATE_ROW])["X-Draft-Revision"])

        _choose(client, state, CREATE_ROW, str(blue.pk), revision=revision)

        after = ip_tab(client, tab)
        assert after.rows[CREATE_ROW]["data-evidence-changed"] == "true"
        assert not _checked(after, CREATE_ROW)
        assert _select(client, after, [CREATE_ROW]).status_code == 204
        again = ip_tab(client, tab)
        assert _checked(again, CREATE_ROW) and "data-evidence-changed" not in again.rows[CREATE_ROW]

    def test_choosing_the_vrf_the_row_shows_stores_no_choice(self, client, tab):
        blue = VRF.objects.create(name="choice-back")
        state = ip_tab(client, tab)
        revision = int(_choose(client, state, CREATE_ROW, str(blue.pk))["X-Draft-Revision"])
        _choose(client, state, CREATE_ROW, "", revision=revision)
        # Once VRF blue holds the address, the row shows blue without a choice.
        IPAddress.objects.create(address=CREATE_ROW, vrf=blue)

        row = _row_read(client, state.rows[CREATE_ROW]["hx-get"]).content.decode()

        assert re.search(rf'<option value="{blue.pk}"\s+selected>', row)

    @pytest.mark.parametrize("value", ["abc", "1.5", "true"])
    def test_a_malformed_vrf_answers_400(self, client, tab, value):
        assert _choose(client, ip_tab(client, tab), CREATE_ROW, value).status_code == 400

    def test_a_hidden_and_a_missing_vrf_give_the_same_404(self, client, tab):
        hidden = VRF.objects.create(name="choice-hidden")
        viewer = Client()
        user = make_user_with_perms("ip-draft-vrf-viewer", [("view", type(tab)), ("view", IPAddress)])
        viewer.force_login(grant(user, "view", VRF, constraints={"name": "nothing"}))
        state = ip_tab(viewer, tab)

        assert _choose(viewer, state, CREATE_ROW, str(hidden.pk)).status_code == 404
        assert _choose(viewer, state, CREATE_ROW, str(hidden.pk + 1000)).status_code == 404
        assert _choose(viewer, state, "198.18.60.99/24", "").status_code == 404


class TestTheBulkSubmit:
    """The bulk submit claims the draft, writes the approved rows and puts back every row it did not write."""

    def test_the_submit_writes_the_claimed_rows_and_puts_back_the_refused(self, client, tab):
        blue = VRF.objects.create(name="submit-blue")

        response = submit_ip_selection(
            client, tab, [CREATE_ROW, NO_INTERFACE_ROW], vrfs={CREATE_ROW: str(blue.pk)}, headers=HTMX
        )

        assert response.status_code == 200
        assert response["HX-Reswap"] == "none"
        assert "lnms-results-stale" in json.loads(response["HX-Trigger"])
        assert IPAddress.objects.get(address=CREATE_ROW).vrf == blue
        assert not IPAddress.objects.filter(address=NO_INTERFACE_ROW).exists()
        after = ip_tab(client, tab)
        assert not _checked(after, CREATE_ROW)
        assert _checked(after, NO_INTERFACE_ROW)
        # The page's draft writer goes on from the revision that the claim and the restore left.
        assert response["X-Draft-Revision"] == after.table["data-draft-revision"]

    def test_a_row_that_changed_after_its_selection_is_refused_and_put_back(self, client, tab):
        draft = select_ip_rows(client, tab, [CREATE_ROW])
        # The address appears in NetBox, so the row the user approved is no longer the row to sync.
        IPAddress.objects.create(address=CREATE_ROW)

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:sync_device_ip_addresses", args=["device", tab.pk]),
            {"server_key": SERVER_KEY, **draft},
            **HTMX,
        )

        assert IPAddress.objects.get(address=CREATE_ROW).assigned_object is None
        assert any("198.18.60.10" in text and "changed" in text for text in _messages(response))
        assert ip_tab(client, tab).rows[CREATE_ROW]["data-evidence-changed"] == "true"

    def test_a_selection_without_evidence_is_refused(self, client, tab):

        state = ip_tab(client, tab)
        request = client.get(unescape(state.rows[CREATE_ROW]["hx-get"])).wsgi_request
        from netbox_librenms_plugin import source_cache
        from netbox_librenms_plugin.acquisition.registry import Resource

        snapshot = source_cache.read(tab, Resource.IP_ADDRESSES, SERVER_KEY)
        draft = IP_DRAFT.open(request, tab, SERVER_KEY, snapshot)
        revision = draft.assign(draft.draft_id, draft.revision, {CREATE_ROW: Assignment(Intent.ON)})

        client.post(
            reverse("plugins:netbox_librenms_plugin:sync_device_ip_addresses", args=["device", tab.pk]),
            {"server_key": SERVER_KEY, **draft_state(state, revision=revision, checked=[CREATE_ROW])},
            **HTMX,
        )

        assert not IPAddress.objects.filter(address=CREATE_ROW).exists()

    def test_a_submit_of_an_older_revision_writes_nothing_and_keeps_the_draft(self, client, tab):
        draft = select_ip_rows(client, tab, [CREATE_ROW])
        # Another window of the user clears a row after this page acknowledged its revision.
        select_ip_rows(client, tab, [NO_INTERFACE_ROW])

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:sync_device_ip_addresses", args=["device", tab.pk]),
            {"server_key": SERVER_KEY, **draft},
            **HTMX,
        )

        assert response.status_code == 200
        assert not IPAddress.objects.filter(address=CREATE_ROW).exists()
        after = ip_tab(client, tab)
        assert _checked(after, CREATE_ROW) and _checked(after, NO_INTERFACE_ROW)

    def test_a_second_submit_of_one_revision_writes_nothing(self, client, tab):
        draft = select_ip_rows(client, tab, [CREATE_ROW])
        url = reverse("plugins:netbox_librenms_plugin:sync_device_ip_addresses", args=["device", tab.pk])
        client.post(url, {"server_key": SERVER_KEY, **draft}, **HTMX)
        IPAddress.objects.filter(address=CREATE_ROW).delete()

        client.post(url, {"server_key": SERVER_KEY, **draft}, **HTMX)

        assert not IPAddress.objects.filter(address=CREATE_ROW).exists()

    def test_the_submit_ignores_posted_checkboxes(self, client, tab):
        draft = select_ip_rows(client, tab, [])

        client.post(
            reverse("plugins:netbox_librenms_plugin:sync_device_ip_addresses", args=["device", tab.pk]),
            {"server_key": SERVER_KEY, "select": CREATE_ROW, **draft},
            **HTMX,
        )

        assert not IPAddress.objects.filter(address=CREATE_ROW).exists()


def _row_action(client, owner, state, row_key):
    """Post the row's own sync button as the page that rendered *state* does: its draft, revision and the row's evidence."""
    return client.post(
        reverse("plugins:netbox_librenms_plugin:sync_device_ip_addresses", args=["device", owner.pk]),
        {
            "server_key": SERVER_KEY,
            "sync_one": row_key,
            **draft_state(state),
            "evidence": state.rows[row_key]["data-evidence"],
        },
        **HTMX,
    )


class TestTheRowAction:
    """A row's own button syncs the row that the page shows, in its VRF, and leaves the draft as it is."""

    def test_sync_one_takes_the_vrf_that_the_page_shows_and_keeps_the_selection(self, client, tab):
        blue = VRF.objects.create(name="sync-one-blue")
        select_ip_rows(client, tab, [NO_INTERFACE_ROW], vrfs={CREATE_ROW: str(blue.pk)})

        response = _row_action(client, tab, ip_tab(client, tab), CREATE_ROW)

        assert answers_in_place(response)
        assert IPAddress.objects.get(address=CREATE_ROW).vrf == blue
        assert _checked(ip_tab(client, tab), NO_INTERFACE_ROW)

    def test_a_row_action_takes_its_row_out_of_the_draft_and_names_the_revision(self, client, tab):
        select_ip_rows(client, tab, [CREATE_ROW, NO_INTERFACE_ROW])
        shown = ip_tab(client, tab)

        response = _row_action(client, tab, shown, CREATE_ROW)

        assert IPAddress.objects.filter(address=CREATE_ROW).exists()
        after = ip_tab(client, tab)
        assert "data-evidence-changed" not in after.rows[CREATE_ROW]
        assert _checked(after, NO_INTERFACE_ROW)
        assert response["X-Draft-Revision"] == after.table["data-draft-revision"]
        assert after.table["data-draft-revision"] != shown.table["data-draft-revision"]

    def test_a_row_action_of_a_page_that_shows_another_vrf_writes_nothing(self, client, tab):
        blue = VRF.objects.create(name="sync-one-other-window")
        shown = ip_tab(client, tab)
        # Another window of the user chooses blue after this page showed the row in Global.
        select_ip_rows(client, tab, [], vrfs={CREATE_ROW: str(blue.pk)})

        response = _row_action(client, tab, shown, CREATE_ROW)

        assert answers_in_place(response)
        assert not IPAddress.objects.filter(address=CREATE_ROW).exists()
        after = ip_tab(client, tab)
        assert re.search(rf'<option value="{blue.pk}"\s+selected>', _row_html(after.html, CREATE_ROW))
        assert after.table["data-draft-revision"] == str(int(shown.table["data-draft-revision"]) + 1)

    def test_a_row_action_whose_evidence_is_not_the_current_one_writes_nothing(self, client, tab):
        shown = ip_tab(client, tab)
        # Another interface of the same name takes the place of the one the page showed.
        tab.interfaces.get(name="eth10").delete()
        make_interface(tab, "eth10", iface_type="1000base-t")

        _row_action(client, tab, shown, CREATE_ROW)

        assert not IPAddress.objects.filter(address=CREATE_ROW).exists()


class TestSetPrimaryIp:
    """Set Primary IP selects the management row on the server: once in a new draft, and on each switch change."""

    def _enable(self, client):
        client.post(
            reverse("plugins:netbox_librenms_plugin:save_user_pref"),
            json.dumps({"key": "set_primary_ip", "value": True}),
            content_type="application/json",
        )

    def test_a_new_draft_selects_the_management_row_once(self, client, tab):
        self._enable(client)

        state = ip_tab(client, tab)
        assert _checked(state, MANAGEMENT_ROW)
        cleared = {MANAGEMENT_ROW: {"state": "none", "token": None}}
        _command(
            client,
            state.table["data-selection-url"],
            **draft_state(state),
            assignments=json.dumps(cleared),
        )

        assert not _checked(ip_tab(client, tab), MANAGEMENT_ROW)

    def test_a_refresh_of_a_draft_that_only_the_page_seeded_gives_no_notice(self, client, tab):
        self._enable(client)
        assert _checked(ip_tab(client, tab), MANAGEMENT_ROW)

        _seed_ip_rows(tab, [_ip_row("198.18.60.10", 7610, "eth10")])

        assert "data-selection-cleared" not in ip_tab(client, tab).html

    def test_a_choice_on_another_row_does_not_make_the_seeded_row_a_row_of_the_user(self, client, tab):
        self._enable(client)
        vrf = VRF.objects.create(name="ip-draft-seeded-vrf")
        response = _choose(client, ip_tab(client, tab), CREATE_ROW, str(vrf.pk))
        assert response.status_code == 204
        assert _checked(ip_tab(client, tab), MANAGEMENT_ROW)

        _seed_ip_rows(tab, [_ip_row("198.18.60.10", 7610, "eth10")])

        assert "data-selection-cleared" not in ip_tab(client, tab).html

    def test_the_switch_selects_and_clears_the_management_row(self, client, tab):
        state = ip_tab(client, tab)
        assert not _checked(state, MANAGEMENT_ROW)

        on = switch_set_primary_ip(client, state, "on")
        assert on.status_code == 204
        assert json.loads(on["HX-Trigger"]) == {"lnms-results-stale": None}
        after = ip_tab(client, tab)
        assert _checked(after, MANAGEMENT_ROW)

        off = switch_set_primary_ip(client, after, "off")
        assert off.status_code == 204
        assert not _checked(ip_tab(client, tab), MANAGEMENT_ROW)

    def test_the_switch_approves_the_management_address_that_the_page_showed(self, client, tab):
        interface = tab.interfaces.get(name="eth12")
        shown = IPAddress.objects.create(address=IPNetwork(MANAGEMENT_ROW), assigned_object=interface)
        state = ip_tab(client, tab)
        # Another operation replaces the address that the page shows, on the same interface.
        shown.delete()
        replacement = IPAddress.objects.create(address=MANAGEMENT_ROW, assigned_object=interface)

        switched = switch_set_primary_ip(client, state, "on")
        assert switched.status_code == 204
        # The page submits before its read of the tab after the switch.
        draft = acknowledged(state, switched, [MANAGEMENT_ROW])
        response = _submit(client, tab, draft, **{"set-primary-ip-toggle": "on"})

        tab.refresh_from_db()
        assert tab.primary_ip4_id is None
        assert any("198.18.60.12" in text and "changed" in text for text in _messages(response))
        assert IPAddress.objects.get(pk=replacement.pk).assigned_object == interface

    def test_the_switch_leaves_a_management_row_without_shown_evidence_unapproved(self, client, tab):
        state = ip_tab(client, tab)

        switched = switch_set_primary_ip(client, state, "on", evidence="{}")

        assert switched.status_code == 204
        after = ip_tab(client, tab)
        assert not _checked(after, MANAGEMENT_ROW)
        assert after.rows[MANAGEMENT_ROW]["data-evidence-changed"] == "true"
        draft = draft_state(after)
        _submit(client, tab, draft, **{"set-primary-ip-toggle": "on"})
        tab.refresh_from_db()
        assert tab.primary_ip4_id is None
        assert not IPAddress.objects.filter(address=MANAGEMENT_ROW).exists()

    def test_the_switch_refuses_evidence_of_another_row(self, client, tab):
        state = ip_tab(client, tab)
        foreign = json.dumps({MANAGEMENT_ROW: state.rows[CREATE_ROW]["data-evidence"]})

        switched = switch_set_primary_ip(client, state, "on", evidence=foreign)

        assert switched.status_code == 400


def test_a_data_refresh_clears_the_selection_and_says_so(client, live_librenms, tab):
    select_ip_rows(client, tab, [CREATE_ROW])

    refreshed = client.post(
        reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[tab.pk]),
        {"server_key": SERVER_KEY, "interface_name_field": "ifName"},
        **HTMX,
    )

    assert "data-selection-cleared" in refreshed.content.decode()
    # The page reads the tab again after its own refresh, and an answer can be lost: a read keeps the notice.
    after = ip_tab(client, tab)
    assert not _checked(after, CREATE_ROW)
    assert "data-selection-cleared" in after.html

    assert _select(client, after, [CREATE_ROW]).status_code == 204
    assert "data-selection-cleared" not in ip_tab(client, tab).html


def test_a_page_of_another_tab_keeps_the_cleared_notice_of_the_ip_tab(client, tab):
    select_ip_rows(client, tab, [CREATE_ROW])
    _seed_ip_rows(tab, [_ip_row("198.18.60.10", 7610, "eth10")])
    page = reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[tab.pk])

    other, shown = [
        client.get(page, {"tab": name, "server_key": SERVER_KEY}).content.decode()
        for name in ("interfaces", "ipaddresses")
    ]

    # The other page renders the pane of the IP tab too.
    assert 'id="librenms-ipaddress-table"' in other
    assert "data-selection-cleared" in shown


def test_a_selected_row_that_offers_nothing_now_is_marked_and_leaves_the_selection_with_a_submit(client, tab):
    blue = VRF.objects.create(name="withdrawn-blue")
    draft = select_ip_rows(client, tab, [CREATE_ROW, NO_INTERFACE_ROW], vrfs={CREATE_ROW: str(blue.pk)})
    # The writer refuses an address that an IP mapping ignores.
    IPAddressMapping.objects.create(prefix="198.18.60.10/32", vrf=blue)
    shown = ip_tab(client, tab)
    assert "data-evidence" not in shown.rows[CREATE_ROW]
    assert not _checked(shown, CREATE_ROW)
    assert shown.rows[CREATE_ROW]["data-evidence-changed"] == "true"

    response = _submit(client, tab, {**draft, "checked": json.dumps([NO_INTERFACE_ROW])})

    assert any(CREATE_ROW.partition("/")[0] in text for text in _messages(response))
    after = ip_tab(client, tab)
    assert "data-evidence-changed" not in after.rows[CREATE_ROW]
    assert f'value="{blue.pk}" selected' in _row_html(after.html, CREATE_ROW)
    # The other row wrote nothing, because its interface is missing, so it stays selected.
    assert after.checked == [NO_INTERFACE_ROW]


def test_a_filter_keeps_the_draft_and_another_name_field_has_its_own(client, tab):
    draft = ip_tab(client, tab, interface_name_field="ifName").table["data-draft-id"]

    assert (
        ip_tab(client, tab, interface_name_field="ifName", ipaddresses_q="198.18.60.1").table["data-draft-id"] == draft
    )
    assert ip_tab(client, tab, interface_name_field="ifDescr").table["data-draft-id"] != draft


def test_a_row_read_keeps_the_draft_of_another_name_field(client, tab):
    """Another window changed the name field, so the row of this one has no draft."""
    row_url = ip_tab(client, tab, interface_name_field="ifName").rows[CREATE_ROW]["hx-get"]
    select_ip_rows(client, tab, [CREATE_ROW], interface_name_field="ifDescr")
    before = ip_tab(client, tab, interface_name_field="ifDescr")

    response = _row_read(client, row_url)

    assert response.status_code == 200
    after = ip_tab(client, tab, interface_name_field="ifDescr")
    assert [after.table[name] for name in ("data-draft-id", "data-draft-revision")] == [
        before.table[name] for name in ("data-draft-id", "data-draft-revision")
    ]
    assert _checked(after, CREATE_ROW)


def test_a_return_to_an_earlier_name_field_does_not_bring_back_its_selection(client, tab):
    select_ip_rows(client, tab, [CREATE_ROW], interface_name_field="ifName")
    first = ip_tab(client, tab, interface_name_field="ifName")
    stale = draft_state(first)
    ip_tab(client, tab, interface_name_field="ifDescr")

    # Back on ifName, with a filter that does not show the row selected before.
    back = ip_tab(client, tab, interface_name_field="ifName", ipaddresses_q=MANAGEMENT_ROW.partition("/")[0])
    assert CREATE_ROW not in back.rows
    assert back.table["data-draft-id"] != stale["draft_id"]
    draft = draft_state(back)
    # A submit of the page from before the change conflicts, and the page's own submit has no rows.
    _submit(client, tab, stale, interface_name_field="ifName")
    _submit(client, tab, draft, interface_name_field="ifName")

    assert not IPAddress.objects.filter(address=CREATE_ROW).exists()
    assert not _checked(ip_tab(client, tab, interface_name_field="ifName"), CREATE_ROW)


def _notice_count(tab_state):
    """Return the count of the hidden-selection notice, or None while the page does not show the notice."""
    (notice,) = [attrs for attrs in open_tags(tab_state.html, "div") if "data-hidden-selection" in attrs]
    if "d-none" in notice["class"].split():
        return None
    return int(tab_state.table["data-draft-hidden"])


def _clear_hidden(client, state, **fields):
    """Post Clear as the page of *state* does."""
    return _command(client, state.table["data-clear-url"], **{**draft_state(state), **fields})


OTHER_FILTER = {"ipaddresses_q": MANAGEMENT_ROW.partition("/")[0]}


class TestTheHiddenSelection:
    """The page counts the selected rows that it does not show, and Clear empties what a submit would take of them."""

    def test_the_page_counts_the_selected_rows_that_it_does_not_show(self, client, tab):
        select_ip_rows(client, tab, [CREATE_ROW, NO_INTERFACE_ROW])

        # The filter shows only the management row, so both selected rows are on no shown page.
        assert _notice_count(ip_tab(client, tab, **OTHER_FILTER)) == 2
        assert _notice_count(ip_tab(client, tab)) is None

    def test_each_command_answers_with_the_count_for_the_rows_that_the_page_shows(self, client, tab):
        blue = VRF.objects.create(name="hidden-count-blue")
        select_ip_rows(client, tab, [CREATE_ROW, NO_INTERFACE_ROW])
        state = ip_tab(client, tab, **OTHER_FILTER)

        selected = _select(client, state, [MANAGEMENT_ROW])
        chosen = _choose(client, state, MANAGEMENT_ROW, str(blue.pk), revision=selected["X-Draft-Revision"])

        assert (selected["X-Draft-Hidden"], chosen["X-Draft-Hidden"]) == ("2", "2")
        everything = ip_tab(client, tab)
        assert _select(client, everything, [CREATE_ROW])["X-Draft-Hidden"] == "0"

    def test_set_primary_ip_counts_the_management_row_that_the_page_does_not_show(self, client, tab):
        state = ip_tab(client, tab, ipaddresses_q=CREATE_ROW.partition("/")[0])

        switched = switch_set_primary_ip(client, state, "on")

        assert switched["X-Draft-Hidden"] == "1"

    def test_clear_drops_the_hidden_selection_and_keeps_the_shown_one_and_every_choice(self, client, tab):
        blue = VRF.objects.create(name="hidden-clear-blue")
        select_ip_rows(client, tab, [CREATE_ROW, MANAGEMENT_ROW], vrfs={CREATE_ROW: str(blue.pk)})

        cleared = _clear_hidden(client, ip_tab(client, tab, **OTHER_FILTER))

        assert (cleared.status_code, cleared["X-Draft-Hidden"]) == (204, "0")
        after = ip_tab(client, tab)
        assert after.checked == [MANAGEMENT_ROW]
        assert after.table["data-draft-revision"] == cleared["X-Draft-Revision"]
        assert re.search(rf'<option value="{blue.pk}"\s+selected>', _row_html(after.html, CREATE_ROW))

    def test_a_submit_after_clear_writes_no_row_that_the_page_does_not_show(self, client, tab):
        select_ip_rows(client, tab, [CREATE_ROW, MANAGEMENT_ROW])
        state = ip_tab(client, tab, **OTHER_FILTER)
        cleared = _clear_hidden(client, state)

        _submit(client, tab, acknowledged(state, cleared))

        assert IPAddress.objects.filter(address=MANAGEMENT_ROW).exists()
        assert not IPAddress.objects.filter(address=CREATE_ROW).exists()

    def test_a_selected_row_that_changed_is_counted_and_cleared_too(self, client, tab):
        select_ip_rows(client, tab, [CREATE_ROW, NO_INTERFACE_ROW])
        # NetBox now holds the address, so the row's evidence is not the one that the user approved.
        make_ip(CREATE_ROW)
        filtered = ip_tab(client, tab, **OTHER_FILTER)

        assert _notice_count(filtered) == 2
        assert _clear_hidden(client, filtered)["X-Draft-Hidden"] == "0"
        assert "data-evidence-changed" not in ip_tab(client, tab).rows[CREATE_ROW]

    def test_a_selected_row_that_left_the_snapshot_is_counted_and_cleared(self, client, tab):
        from django.contrib.auth import get_user_model

        from netbox_librenms_plugin import source_cache
        from netbox_librenms_plugin.acquisition.registry import Resource
        from netbox_librenms_plugin.tests.view_test_helpers import make_request

        ip_tab(client, tab)
        gone = "198.18.60.99/24"
        user = get_user_model().objects.get(username="ip-draft-user")
        request = make_request("get", {"server_key": SERVER_KEY}, user=user)
        stored = IP_DRAFT.find(request, tab, SERVER_KEY, source_cache.read(tab, Resource.IP_ADDRESSES, SERVER_KEY))
        # An approval of a row that the current snapshot does not have, as an evidence token of an older one gives.
        stored.assign(
            stored.draft_id, stored.revision, {gone: Assignment(Intent.ON, "ip_address:token-of-an-older-snapshot")}
        )
        state = ip_tab(client, tab)

        assert _notice_count(state) == 1
        assert _clear_hidden(client, state)["X-Draft-Hidden"] == "0"
        assert gone not in _stored_draft_record(user, tab)["entries"]

    def test_an_invalid_filter_hides_every_selected_row_and_keeps_the_draft_on_the_page(self, client, tab):
        select_ip_rows(client, tab, [CREATE_ROW, NO_INTERFACE_ROW])

        # The search is longer than a filter takes, so the tab shows no row.
        state = ip_tab(client, tab, ipaddresses_q="x" * 300)

        assert "data-filter-invalid" in state.html
        assert not state.rows
        assert _notice_count(state) == 2
        assert _clear_hidden(client, state)["X-Draft-Hidden"] == "0"
        assert ip_tab(client, tab).checked == []

    def test_a_command_states_the_rows_that_the_page_shows(self, client, tab):
        state = ip_tab(client, tab)

        for shown in ("", "{}", "[1]", '["198.18.60.10"]'):
            assert _clear_hidden(client, state, shown=shown).status_code == 400, shown
        assert ip_tab(client, tab).table["data-draft-revision"] == state.table["data-draft-revision"]


class TestTheDisclosureOfASubmit:
    """A submit states what the page disclosed; the server writes nothing when its selection is not covered."""

    def _refused(self, client, owner, draft, **fields):
        response = _submit(client, owner, {**draft, **fields})
        assert response.status_code == 409, response.content
        assert response.content
        assert not IPAddress.objects.exists()

    def test_a_hidden_row_that_the_page_did_not_count_refuses_the_submit(self, client, tab):
        draft = select_ip_rows(client, tab, [CREATE_ROW, NO_INTERFACE_ROW])
        shown = json.dumps([MANAGEMENT_ROW])

        self._refused(client, tab, draft, shown=shown, checked="[]")

        # The claim was put back, so the user finds the selection and can submit it.
        after = ip_tab(client, tab)
        assert set(after.checked) == {CREATE_ROW, NO_INTERFACE_ROW}
        assert _submit(client, tab, draft_state(after)).status_code == 200
        assert IPAddress.objects.filter(address=CREATE_ROW).exists()

    def test_a_shown_row_that_the_page_did_not_show_as_selected_refuses_the_submit(self, client, tab):
        draft = select_ip_rows(client, tab, [CREATE_ROW, MANAGEMENT_ROW])

        self._refused(client, tab, draft, checked=json.dumps([CREATE_ROW]))

        assert set(ip_tab(client, tab).checked) == {CREATE_ROW, MANAGEMENT_ROW}

    def test_a_changed_row_that_the_page_shows_unchecked_refuses_nothing(self, client, tab):
        select_ip_rows(client, tab, [CREATE_ROW, NO_INTERFACE_ROW, MANAGEMENT_ROW])
        make_ip(CREATE_ROW)
        state = ip_tab(client, tab)
        assert CREATE_ROW not in state.checked

        response = _submit(client, tab, draft_state(state))

        assert response.status_code == 200
        assert IPAddress.objects.get(address=MANAGEMENT_ROW).assigned_object.name == "eth12"
        assert IPAddress.objects.get(address=CREATE_ROW).assigned_object is None

    @pytest.mark.parametrize("malformed", [{"shown": ""}, {"checked": "{}"}, {"hidden_rows": None}])
    def test_a_submit_without_a_disclosure_writes_nothing_and_keeps_the_draft(self, client, tab, malformed):
        draft = select_ip_rows(client, tab, [CREATE_ROW])

        fields = {name: value for name, value in {**draft, **malformed}.items() if value is not None}
        response = _submit(client, tab, fields)

        assert response.status_code == 400
        assert not IPAddress.objects.exists()
        after = ip_tab(client, tab)
        assert after.checked == [CREATE_ROW]
        assert after.table["data-draft-revision"] == draft["expected_revision"]


class TestAWrittenRowKeepsItsChoice:
    """A written row leaves the selection and keeps the VRF that the user chose for it."""

    @staticmethod
    def _shown_vrf(client, owner):
        """Return the VRF that the written row shows once no NetBox address suggests one, and assert it is not selected."""
        IPAddress.objects.filter(address=CREATE_ROW).delete()
        after = ip_tab(client, owner)
        assert CREATE_ROW not in after.checked
        assert "data-evidence-changed" not in after.rows[CREATE_ROW]
        (chosen,) = re.findall(r'<option value="(\d*)"\s+selected>', _row_html(after.html, CREATE_ROW))
        return chosen

    def test_after_a_bulk_submit(self, client, tab):
        blue = VRF.objects.create(name="kept-blue")

        response = submit_ip_selection(client, tab, [CREATE_ROW], vrfs={CREATE_ROW: str(blue.pk)}, headers=HTMX)

        assert IPAddress.objects.get(address=CREATE_ROW).vrf == blue
        assert response["X-Draft-Revision"] == ip_tab(client, tab).table["data-draft-revision"]
        assert self._shown_vrf(client, tab) == str(blue.pk)

    def test_after_the_sync_button_of_the_row(self, client, tab):
        blue = VRF.objects.create(name="kept-one-blue")
        select_ip_rows(client, tab, [CREATE_ROW], vrfs={CREATE_ROW: str(blue.pk)})

        _row_action(client, tab, ip_tab(client, tab), CREATE_ROW)

        assert IPAddress.objects.get(address=CREATE_ROW).vrf == blue
        assert self._shown_vrf(client, tab) == str(blue.pk)


def test_a_row_read_is_the_row_of_a_page_without_a_server_key(client, seeded):
    """The page query of the sync page names no server; the row read names it, and both render one Create VRF action."""
    owner = seeded("row-read-without-server-key")
    client.force_login(make_superuser("ip-draft-user"))
    page = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[owner.pk]), {"tab": "ipaddresses"}
    )
    html = page.content.decode()
    row_html = _row_html(html, RD_ROWS[0])
    assert 'name="create_vrf"' in row_html
    (row,) = open_tags(row_html, "tr")

    response = _row_read(client, row["hx-get"])

    assert response.status_code == 200
    assert _normalized_row(response.content.decode()) == _normalized_row(row_html)


def _stored_draft_record(user, owner):
    """Return the stored IP draft record of *user* on *owner*, or None, read straight from the cache."""
    from django.core.cache import cache

    from netbox_librenms_plugin.selection_draft import draft_key

    return cache.get(draft_key(user, owner, "ipaddresses", "ipaddresses", SERVER_KEY))


def test_a_clear_of_rows_that_the_draft_does_not_hold_stores_nothing(client, tab):
    from django.contrib.auth import get_user_model

    select_ip_rows(client, tab, [CREATE_ROW])
    state = ip_tab(client, tab)
    revision = int(state.table["data-draft-revision"])
    unknown = [f"203.0.113.{host}/24" for host in range(1, 4)]
    assignments = {
        key: {"state": state, "token": None} for key, state in zip(unknown, ["none", "off", "off"], strict=True)
    }

    cleared = _command(
        client,
        state.table["data-selection-url"],
        **draft_state(state, revision=revision),
        assignments=json.dumps({**assignments, CREATE_ROW: {"state": "none", "token": None}}),
    )
    noop = _command(
        client,
        state.table["data-selection-url"],
        **draft_state(state, revision=revision + 1),
        assignments=json.dumps(assignments),
    )

    assert (cleared.status_code, cleared["X-Draft-Revision"]) == (204, str(revision + 1))
    # No row of the batch is in the draft, so the draft stores none of them; the batch still takes a revision,
    # which the page's writer expects of every write.
    assert (noop.status_code, noop["X-Draft-Revision"]) == (204, str(revision + 2))
    record = _stored_draft_record(get_user_model().objects.get(username="ip-draft-user"), tab)
    assert record["entries"] == {}
    assert not set(unknown) & set(record["fences"])


def test_a_command_starts_no_draft(client, tab):
    from django.contrib.auth import get_user_model

    state = ip_tab(client, tab)
    other_user = get_user_model().objects.create_user(username="ip-draft-no-draft", is_superuser=True)
    other = Client()
    other.force_login(other_user)
    assignments = json.dumps({CREATE_ROW: {"state": "none", "token": None}})

    response = _command(
        other,
        state.table["data-selection-url"],
        **{**draft_state(state, revision=0), "draft_id": "no-draft"},
        assignments=assignments,
    )

    assert response.status_code == 409
    assert _stored_draft_record(other_user, tab) is None


def test_a_presentation_of_an_older_snapshot_keeps_the_newer_draft(client, tab):
    from netbox_librenms_plugin import source_cache
    from netbox_librenms_plugin.acquisition.registry import Resource
    from netbox_librenms_plugin.tests.view_test_helpers import make_request

    older = source_cache.read(tab, Resource.IP_ADDRESSES, SERVER_KEY)
    refreshed = client.post(
        reverse("plugins:netbox_librenms_plugin:device_ipaddress_sync", args=[tab.pk]),
        {"server_key": SERVER_KEY, "interface_name_field": "ifName"},
        **HTMX,
    )
    assert refreshed.status_code == 200
    assert source_cache.read(tab, Resource.IP_ADDRESSES, SERVER_KEY).snapshot_id != older.snapshot_id
    select_ip_rows(client, tab, [CREATE_ROW])
    user = refreshed.wsgi_request.user

    # A page READ that read the snapshot before the refresh opens its draft after it.
    IP_DRAFT.open(make_request("get", {"server_key": SERVER_KEY}, user=user), tab, SERVER_KEY, older)

    assert _checked(ip_tab(client, tab), CREATE_ROW)


def test_a_new_address_in_the_chosen_vrf_asks_to_select_the_row_again(client, tab):
    blue = VRF.objects.create(name="evidence-blue")
    interface = tab.interfaces.get(name="eth10")
    IPAddress.objects.create(address=CREATE_ROW)
    chosen = IPAddress.objects.create(address=IPNetwork(CREATE_ROW), vrf=blue, assigned_object=interface)
    draft = select_ip_rows(client, tab, [CREATE_ROW], vrfs={CREATE_ROW: str(blue.pk)})
    # Another address takes the place of the one the row showed in blue, on the same interface.
    chosen.delete()
    replacement = IPAddress.objects.create(address=CREATE_ROW, vrf=blue, assigned_object=interface)

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:sync_device_ip_addresses", args=["device", tab.pk]),
        {"server_key": SERVER_KEY, **draft},
        **HTMX,
    )

    assert any("198.18.60.10" in text and "changed" in text for text in _messages(response))
    assert ip_tab(client, tab).rows[CREATE_ROW]["data-evidence-changed"] == "true"
    assert IPAddress.objects.get(pk=replacement.pk).assigned_object == interface


@pytest.fixture
def before_the_writer(monkeypatch):
    """Run a callback at the start of each writer attempt: after the evidence check, before the writer reads NetBox."""
    from netbox_librenms_plugin.views.sync.ip_addresses import SyncIPAddressesView

    real_attempt = SyncIPAddressesView._process_ip_sync
    callbacks = []

    def attempt(self, *args, **kwargs):
        while callbacks:
            callbacks.pop(0)()
        return real_attempt(self, *args, **kwargs)

    monkeypatch.setattr(SyncIPAddressesView, "_process_ip_sync", attempt)
    return callbacks


def _submit(client, owner, draft, **fields):
    return client.post(
        reverse("plugins:netbox_librenms_plugin:sync_device_ip_addresses", args=["device", owner.pk]),
        {"server_key": SERVER_KEY, **draft, **fields},
        **HTMX,
    )


def test_an_approval_of_one_interface_name_creates_no_interface_of_another(client):
    from dcim.models import Interface

    from netbox_librenms_plugin.tests.test_ip_address_sync_safety import _seed_ip_rows

    client.force_login(make_superuser("ip-draft-name-field-user"))
    device = seed_mapping(make_device("ip-draft-name-field"), SERVER_KEY, own=62)
    row = "198.18.62.10/24"
    _seed_ip_rows(device, [_ip_row("198.18.62.10", 7620, "missing-a", ifDescr="Missing A description")])
    token = ip_tab(client, device, interface_name_field="ifName").rows[row]["data-evidence"]
    descr = ip_tab(client, device, interface_name_field="ifDescr")

    # A page of the ifDescr presentation posts the token that the ifName presentation showed.
    selected = _command(
        client,
        descr.table["data-selection-url"],
        **draft_state(descr),
        assignments=json.dumps({row: {"state": "on", "token": token}}),
    )
    draft = acknowledged(descr, selected, [row])
    _submit(client, device, draft, interface_name_field="ifDescr", **{"create-missing-interfaces-toggle": "on"})

    assert not Interface.objects.filter(device=device).exists()
    assert not IPAddress.objects.filter(address=row).exists()


def test_a_write_that_fails_says_nothing_of_the_refused_rows(client, tab, before_the_writer):
    """The whole claim goes back, so a text about a row that left the selection would be false."""
    draft = select_ip_rows(client, tab, [CREATE_ROW, NO_INTERFACE_ROW])
    IPAddressMapping.objects.create(prefix="198.18.60.10/32")

    def broken():
        raise RuntimeError("the database is gone")

    before_the_writer.append(broken)
    client.raise_request_exception = False
    response = _submit(client, tab, {**draft, "checked": json.dumps([NO_INTERFACE_ROW])})

    assert response.status_code == 500
    assert _messages(response) == []
    after = ip_tab(client, tab)
    assert (after.checked, after.rows[CREATE_ROW]["data-evidence-changed"]) == ([NO_INTERFACE_ROW], "true")


def test_an_approval_that_expired_in_the_draft_syncs_nothing(client, tab, monkeypatch):
    import time

    from django.core import signing

    from netbox_librenms_plugin import confirmation_intent

    draft = select_ip_rows(client, tab, [CREATE_ROW])

    class _Later:
        """The clock that django.core.signing reads, after the approval's age passed."""

        @staticmethod
        def time():
            return time.time() + confirmation_intent.MAX_AGE_SECONDS + 1

    monkeypatch.setattr(signing, "time", _Later)
    # The tab shows what the submit does: the row is not selected, and it says that the user must select it again.
    shown = ip_tab(client, tab)
    assert not _checked(shown, CREATE_ROW)
    assert shown.rows[CREATE_ROW]["data-evidence-changed"] == "true"
    response = _submit(client, tab, draft)

    assert not IPAddress.objects.filter(address=CREATE_ROW).exists()
    assert any(CREATE_ROW.partition("/")[0] in text for text in _messages(response))
    assert not _checked(ip_tab(client, tab), CREATE_ROW)


def test_an_expired_approval_still_counts_for_the_management_ambiguity(client, monkeypatch):
    import time

    from django.core import signing

    from netbox_librenms_plugin import confirmation_intent
    from netbox_librenms_plugin.tests.source_snapshot_helpers import ip_address_row, seed_ip_snapshot

    offset = {"seconds": 0}

    class _Clock:
        """The clock that django.core.signing reads, moved forward by the test."""

        @staticmethod
        def time():
            return time.time() + offset["seconds"]

    monkeypatch.setattr(signing, "time", _Clock)
    client.force_login(make_superuser("ip-draft-mgmt-expiry-user"))
    device = seed_mapping(make_device("ip-draft-mgmt-expiry"), SERVER_KEY, own=72)
    for name, port_id in (("eth72a", 7201), ("eth72b", 7202)):
        seed_mapping(make_interface(device, name, iface_type="1000base-t"), SERVER_KEY, own=port_id)
    # One management address on two ports: two rows, and the user selects both.
    seed_ip_snapshot(
        device,
        [ip_address_row("198.18.72.10", 7201), ip_address_row("198.18.72.10", 7202)],
        [{"port_id": 7201, "ifName": "eth72a"}, {"port_id": 7202, "ifName": "eth72b"}],
        device={"ip": "198.18.72.10"},
    )
    first, second = "198.18.72.10/24@7201", "198.18.72.10/24@7202"
    early = ip_tab(client, device).rows[first]["data-evidence"]
    offset["seconds"] = 100
    state = ip_tab(client, device)
    selected = _command(
        client,
        state.table["data-selection-url"],
        **draft_state(state),
        assignments=json.dumps(
            {
                first: {"state": "on", "token": early},
                second: {"state": "on", "token": state.rows[second]["data-evidence"]},
            }
        ),
    )
    assert selected.status_code == 204, selected.content
    # The first approval expires; the second one is still valid.
    offset["seconds"] = confirmation_intent.MAX_AGE_SECONDS + 50

    _submit(
        client,
        device,
        acknowledged(state, selected, [first, second]),
        **{"set-primary-ip-toggle": "on"},
    )

    # The second approval wrote its address, so only the ambiguity rule withholds the primary IP.
    assert IPAddress.objects.get(address="198.18.72.10/24").assigned_object.name == "eth72b"
    device.refresh_from_db()
    assert device.primary_ip4 is None


def test_an_approval_of_one_port_creates_no_interface_of_another(client):
    from dcim.models import Interface

    from netbox_librenms_plugin.tests.test_ip_address_sync_safety import _seed_ip_rows

    client.force_login(make_superuser("ip-draft-port-user"))
    device = seed_mapping(make_device("ip-draft-port"), SERVER_KEY, own=63)
    row = "198.18.63.10/24"
    _seed_ip_rows(device, [_ip_row("198.18.63.10", 7630, "missing-b")])
    token = ip_tab(client, device).rows[row]["data-evidence"]
    # A refresh finds the address on another port with the same name.
    _seed_ip_rows(device, [_ip_row("198.18.63.10", 7631, "missing-b")])
    refreshed = ip_tab(client, device)

    selected = _command(
        client,
        refreshed.table["data-selection-url"],
        **draft_state(refreshed),
        assignments=json.dumps({row: {"state": "on", "token": token}}),
    )
    draft = acknowledged(refreshed, selected, [row])
    _submit(client, device, draft, **{"create-missing-interfaces-toggle": "on"})

    assert not Interface.objects.filter(device=device).exists()
    assert not IPAddress.objects.filter(address=row).exists()


def test_the_selection_command_takes_no_token_of_another_user_or_age(client, tab, monkeypatch):
    import time

    from django.contrib.auth import get_user_model
    from django.core import signing

    from netbox_librenms_plugin import confirmation_intent

    own = ip_tab(client, tab)
    fresh = own.rows[CREATE_ROW]["data-evidence"]

    class _Earlier:
        """The clock that django.core.signing reads, before the approval's age."""

        @staticmethod
        def time():
            return time.time() - confirmation_intent.MAX_AGE_SECONDS - 1

    with monkeypatch.context() as clock:
        clock.setattr(signing, "time", _Earlier)
        expired = ip_tab(client, tab).rows[CREATE_ROW]["data-evidence"]
    other = Client()
    other.force_login(get_user_model().objects.create_user(username="ip-draft-other-actor", is_superuser=True))
    foreign = ip_tab(other, tab).rows[CREATE_ROW]["data-evidence"]
    state = ip_tab(client, tab)

    for token in (expired, foreign):
        response = _command(
            client,
            state.table["data-selection-url"],
            **draft_state(state),
            assignments=json.dumps({CREATE_ROW: {"state": "on", "token": token}}),
        )
        assert response.status_code == 400
    assert ip_tab(client, tab).table["data-draft-revision"] == state.table["data-draft-revision"]
    assert fresh != expired


def _post_token_into(client, state, row, token):
    """Post *token* for *row* into the draft of the tab *state*, and return the draft that a submit names."""
    selected = _command(
        client,
        state.table["data-selection-url"],
        **draft_state(state),
        assignments=json.dumps({row: {"state": "on", "token": token}}),
    )
    assert selected.status_code == 204, selected.content
    return acknowledged(state, selected, [row])


def test_an_approval_of_one_chassis_member_creates_no_interface_on_another(client):
    from dcim.models import Interface

    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members
    from netbox_librenms_plugin.tests.test_ip_address_sync_safety import _seed_ip_rows

    client.force_login(make_superuser("ip-draft-member-user"))
    _vc, (page, second) = make_virtual_chassis_members("ip-draft-member")
    seed_mapping(page, SERVER_KEY, own=64)
    row = "198.18.64.10/24"
    # The name names no member; the description names member 1.
    _seed_ip_rows(page, [_ip_row("198.18.64.10", 7640, "uplink", ifDescr="Ethernet1/1", ifType="ethernetCsmacd")])
    token = ip_tab(client, page).rows[row]["data-evidence"]
    assert signed_operation(token, IP_DRAFT.policy).assumptions.owner == page.pk
    # A refresh: the description now names member 2.
    _seed_ip_rows(page, [_ip_row("198.18.64.10", 7640, "uplink", ifDescr="Ethernet2/1", ifType="ethernetCsmacd")])

    draft = _post_token_into(client, ip_tab(client, page), row, token)
    response = _submit(client, page, draft, **{"create-missing-interfaces-toggle": "on"})

    assert not Interface.objects.filter(device__in=[page, second]).exists()
    assert not IPAddress.objects.filter(address=row).exists()
    assert any("assumptions.owner" in text for text in _messages(response))


@pytest.mark.parametrize("page_name_bound", [False, True])
def test_a_row_whose_name_two_members_have_takes_the_interface_of_the_member_it_names(client, page_name_bound):
    """The page signs the unbound interface that the sync takes, so the sync does not refuse it as a new one."""
    from dcim.models import Interface

    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members
    from netbox_librenms_plugin.tests.test_ip_address_sync_safety import _seed_ip_rows

    client.force_login(make_superuser(f"ip-draft-taken-{page_name_bound}-user"))
    _vc, (page, second, third) = make_virtual_chassis_members(f"ip-draft-taken-{page_name_bound}", count=3)
    seed_mapping(page, SERVER_KEY, own=68)
    row = "198.18.68.10/24"
    target = make_interface(second, "Ethernet2/1", iface_type="1000base-t")
    if page_name_bound:
        seed_mapping(make_interface(page, "Ethernet2/1", iface_type="1000base-t"), SERVER_KEY, own=9999)
    else:
        make_interface(third, "Ethernet2/1", iface_type="1000base-t")
    _seed_ip_rows(page, [_ip_row("198.18.68.10", 7680, "Ethernet2/1", ifType="ethernetCsmacd")])

    draft = select_ip_rows(client, page, [row])
    response = _submit(client, page, draft, **{"create-missing-interfaces-toggle": "on"})

    assert IPAddress.objects.filter(address=row).exists(), _messages(response)
    assert IPAddress.objects.get(address=row).assigned_object == target
    assert Interface.objects.filter(device__in=[page, second, third]).count() == 2


def test_an_interface_of_the_member_that_comes_after_the_check_is_not_taken(client):
    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members
    from netbox_librenms_plugin.tests.test_ip_address_sync_safety import _seed_ip_rows

    client.force_login(make_superuser("ip-draft-taken-late-user"))
    _vc, (page, second, third) = make_virtual_chassis_members("ip-draft-taken-late", count=3)
    seed_mapping(page, SERVER_KEY, own=68)
    row = "198.18.68.20/24"
    # Two members that the name does not mean have it, so the page shows that the sync creates it on member 2.
    for member in (page, third):
        seed_mapping(make_interface(member, "Ethernet2/1", iface_type="1000base-t"), SERVER_KEY, own=9000 + member.pk)
    _seed_ip_rows(page, [_ip_row("198.18.68.20", 7681, "Ethernet2/1", ifType="ethernetCsmacd")])
    draft = select_ip_rows(client, page, [row])
    make_interface(second, "Ethernet2/1", iface_type="1000base-t")

    response = _submit(client, page, draft, **{"create-missing-interfaces-toggle": "on"})

    assert not IPAddress.objects.filter(address=row).exists()
    assert any("assumptions.taken_interface" in text for text in _messages(response))


def test_a_row_shows_the_port_of_its_port_id_in_any_text_form(client):
    from dcim.models import Interface

    from netbox_librenms_plugin.tests.source_snapshot_helpers import ip_address_row, seed_ip_snapshot

    client.force_login(make_superuser("ip-draft-port-forms-user"))
    device = seed_mapping(make_device("ip-draft-port-forms"), SERVER_KEY, own=65)
    seed_ip_snapshot(
        device,
        [ip_address_row("198.18.65.10", "007"), ip_address_row("198.18.65.20", 7)],
        [{"port_id": 7, "ifName": "eth65", "ifDescr": "eth65", "ifType": "ethernetCsmacd", "ifSpeed": 1000000000}],
    )

    state = ip_tab(client, device)

    # "007" is port 7, so both rows show and sign the name of port 7, which a created interface takes.
    for row in ("198.18.65.10/24", "198.18.65.20/24"):
        assert signed_operation(state.rows[row]["data-evidence"], IP_DRAFT.policy).assumptions.interface_name == "eth65"
    draft = _post_token_into(client, state, "198.18.65.10/24", state.rows["198.18.65.10/24"]["data-evidence"])
    response = _submit(client, device, draft, **{"create-missing-interfaces-toggle": "on"})
    created = Interface.objects.filter(device=device).first()
    assert created is not None, _messages(response)
    assert created.name == "eth65"
    assert IPAddress.objects.get(address="198.18.65.10/24").assigned_object == created


@pytest.mark.parametrize(
    "repeat",
    [
        # An existing interface on the port: a lost VRF identity would write the address in Global.
        "bound-port-vrf",
        # Another row's port repeats: the writer's name check would miss that port's name.
        "other-port-name",
    ],
)
def test_a_snapshot_that_repeats_a_port_id_offers_no_row(client, repeat):
    from dcim.models import Interface

    from netbox_librenms_plugin.tests.source_snapshot_helpers import ip_address_row, seed_ip_snapshot

    client.force_login(make_superuser(f"ip-draft-port-repeat-{repeat}-user"))
    device = seed_mapping(make_device(f"ip-draft-port-repeat-{repeat}"), SERVER_KEY, own=66)
    if repeat == "bound-port-vrf":
        seed_mapping(make_interface(device, "eth0", iface_type="1000base-t"), SERVER_KEY, own=7)
    typed = {"ifName": "eth0", "ifType": "ethernetCsmacd", "ifSpeed": 1000000000}
    rows = [ip_address_row("198.18.66.10", 7), ip_address_row("198.18.66.20", 8)]
    seed_ip_snapshot(device, rows, [{"port_id": 7, **typed}, {"port_id": 8, **typed}])
    state = ip_tab(client, device)
    tokens = {row: state.rows[row]["data-evidence"] for row in ("198.18.66.10/24", "198.18.66.20/24")}
    repeated = {"bound-port-vrf": "007", "other-port-name": "008"}[repeat]
    seed_ip_snapshot(device, rows, [{"port_id": 7, **typed}, {"port_id": 8, **typed}, {"port_id": repeated, **typed}])

    refreshed = ip_tab(client, device)

    assert not any(attrs.get("data-evidence") for attrs in refreshed.rows.values())
    draft = _post_token_into(client, refreshed, "198.18.66.10/24", tokens["198.18.66.10/24"])
    _submit(client, device, draft, **{"create-missing-interfaces-toggle": "on"})
    assert not IPAddress.objects.filter(address__net_host="198.18.66.10").exists()
    assert Interface.objects.filter(device=device).count() == (1 if repeat == "bound-port-vrf" else 0)


def test_create_vrf_creates_nothing_from_a_snapshot_that_repeats_a_port_id(client):
    from django.urls import reverse
    from ipam.models import VRF

    from netbox_librenms_plugin.tests.source_snapshot_helpers import ip_address_row, seed_ip_snapshot

    client.force_login(make_superuser("ip-draft-vrf-repeat-user"))
    device = seed_mapping(make_device("ip-draft-vrf-repeat"), SERVER_KEY, own=69)
    port = {"port_id": 7, "ifName": "eth69", "ifDescr": "eth69", "ifType": "ethernetCsmacd"}
    # The two records of port 7 name two VRFs that NetBox lacks.
    seed_ip_snapshot(
        device,
        [ip_address_row("198.18.69.10", 7)],
        [{**port, "ifVrf": 9}, {**port, "port_id": "007", "ifVrf": 10}],
        vrfs=[{"vrf_id": 9, "vrf_name": "Repeat Blue"}, {"vrf_id": 10, "vrf_name": "Repeat Red"}],
    )

    client.post(
        reverse("plugins:netbox_librenms_plugin:create_ip_row_vrf", kwargs={"object_type": "device", "pk": device.pk}),
        {"server_key": SERVER_KEY, "create_vrf": "198.18.69.10/24"},
    )

    assert not VRF.objects.filter(name__in=["Repeat Blue", "Repeat Red"]).exists()


def test_the_writer_refuses_a_member_that_changed_after_the_check(client, before_the_writer):
    from dcim.models import Device, Interface

    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members
    from netbox_librenms_plugin.tests.test_ip_address_sync_safety import _seed_ip_rows

    client.force_login(make_superuser("ip-draft-member-late-user"))
    _vc, (page, second) = make_virtual_chassis_members("ip-draft-member-late")
    seed_mapping(page, SERVER_KEY, own=67)
    row = "198.18.67.10/24"
    # The description names position 1, which is member 1 when the user selects the row.
    _seed_ip_rows(page, [_ip_row("198.18.67.10", 7670, "uplink", ifDescr="Ethernet1/1", ifType="ethernetCsmacd")])
    draft = select_ip_rows(client, page, [row])

    def swap_the_positions():
        # After the evidence check: the members swap positions, so position 1 is member 2.
        Device.objects.filter(pk=page.pk).update(vc_position=3)
        Device.objects.filter(pk=second.pk).update(vc_position=1)
        Device.objects.filter(pk=page.pk).update(vc_position=2)

    before_the_writer.append(swap_the_positions)
    response = _submit(client, page, draft, **{"create-missing-interfaces-toggle": "on"})

    assert not Interface.objects.filter(device__in=[page, second]).exists()
    assert not IPAddress.objects.filter(address=row).exists()
    assert any("assumptions.owner" in text for text in _messages(response))


class TestTheWriterChecksTheApprovedRow:
    """The writer compares the evidence the user approved with what it is about to write, after its locks."""

    def test_a_port_bound_to_another_interface_after_the_check_writes_nothing(self, client, tab, before_the_writer):
        from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping

        draft = select_ip_rows(client, tab, [CREATE_ROW])
        other = make_interface(tab, "eth10b", iface_type="1000base-t")
        before_the_writer.append(lambda: seed_mapping(other, SERVER_KEY, own=7610))

        response = _submit(client, tab, draft)

        assert not IPAddress.objects.filter(address=CREATE_ROW).exists()
        assert any("198.18.60.10" in text and "changed" in text for text in _messages(response))
        assert _checked(ip_tab(client, tab), CREATE_ROW) is False

    def test_a_management_address_replaced_after_the_check_does_not_become_primary(
        self, client, tab, before_the_writer
    ):
        interface = tab.interfaces.get(name="eth12")
        approved = IPAddress.objects.create(address=IPNetwork(MANAGEMENT_ROW), assigned_object=interface)
        draft = select_ip_rows(client, tab, [MANAGEMENT_ROW])
        replacement = {}

        def replace():
            approved.delete()
            replacement["ip"] = IPAddress.objects.create(address=MANAGEMENT_ROW, assigned_object=interface)

        before_the_writer.append(replace)

        response = _submit(client, tab, draft, **{"set-primary-ip-toggle": "on"})

        tab.refresh_from_db()
        assert tab.primary_ip4_id is None
        assert any("198.18.60.12" in text and "changed" in text for text in _messages(response))
        assert IPAddress.objects.get(pk=replacement["ip"].pk).assigned_object == interface


@transactional_db_with_all_apps()
def test_an_interface_that_another_sync_binds_before_the_create_is_not_taken_for_an_approved_missing_one(
    client, settings, monkeypatch
):
    from dcim.models import Interface
    from psycopg.types.json import Jsonb

    from netbox_librenms_plugin.server_mappings import read_mapping
    from netbox_librenms_plugin.tests.conftest import configure_default_librenms_server
    from netbox_librenms_plugin.tests.interface_sync_post_helpers import sync_port
    from netbox_librenms_plugin.tests.lock_conflict_helpers import commit_row_change, second_connection
    from netbox_librenms_plugin.tests.source_snapshot_helpers import ip_address_row, seed_ip_snapshot
    from netbox_librenms_plugin.views.sync.ip_addresses import SyncIPAddressesView

    configure_default_librenms_server(settings)
    device = seed_mapping(make_device("ip-draft-reuse"), SERVER_KEY, own=42)
    other = make_interface(device, "eth3/9", iface_type="1000base-t")
    seed_ip_snapshot(device, [ip_address_row("198.18.23.10", 7023)], [sync_port(7023, "eth3/1", alias="uplink")])
    client.force_login(make_superuser("ip-draft-reuse-user"))
    real_create = SyncIPAddressesView._create_interface_for_ip

    with second_connection() as connection:

        def bind_then_create(self, *args, **kwargs):
            # Another interface sync binds the port after the writer found no interface, before the owner lock.
            bound = Interface.objects.get(pk=other.pk)
            seed_mapping(bound, SERVER_KEY, own=7023, save=False)
            commit_row_change(connection, Interface, other.pk, {"custom_field_data": Jsonb(bound.custom_field_data)})
            return real_create(self, *args, **kwargs)

        monkeypatch.setattr(SyncIPAddressesView, "_create_interface_for_ip", bind_then_create)
        response = submit_ip_selection(
            client, device, ["198.18.23.10/24"], **{"create-missing-interfaces-toggle": "on"}
        )

    assert not IPAddress.objects.filter(address="198.18.23.10/24").exists()
    assert any("198.18.23.10" in text and "changed" in text for text in _messages(response))
    other.refresh_from_db()
    # The helper's update of the reused interface rolled back with the row.
    assert (other.name, other.description) == ("eth3/9", "")
    assert read_mapping(other).own_id(SERVER_KEY) == 7023
    assert not Interface.objects.filter(device=device, name="eth3/1").exists()


@transactional_db_with_all_apps()
def test_a_failing_commit_callback_keeps_the_written_row_and_puts_back_the_other_claimed_rows(
    client, settings, before_the_writer
):
    from django.db import transaction

    from netbox_librenms_plugin.tests.conftest import configure_default_librenms_server
    from netbox_librenms_plugin.tests.interface_sync_post_helpers import bound_interface, sync_port
    from netbox_librenms_plugin.tests.source_snapshot_helpers import ip_address_row, seed_ip_snapshot
    from netbox_librenms_plugin.tests.view_test_helpers import read_ip_row
    from netbox_librenms_plugin.transactions import CommittedFollowUpError
    from django.contrib.auth import get_user_model
    from django.core.cache import cache

    from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab, SyncTabState

    configure_default_librenms_server(settings)
    device = seed_mapping(make_device("ip-draft-follow-up"), SERVER_KEY, own=42)
    bound_interface(device, "eth5/1", 7051)
    bound_interface(device, "eth5/3", 7053)
    seed_ip_snapshot(
        device,
        [ip_address_row(f"198.18.25.{host}", 7050 + host) for host in (1, 2, 3)],
        [sync_port(7050 + host, f"eth5/{host}") for host in (1, 2, 3)],
    )
    blue = VRF.objects.create(name="follow-up-blue")
    client.force_login(make_superuser("ip-draft-follow-up-user"))
    # 25.1 writes, 25.2 has no interface, and 25.3 holds only a VRF choice.
    draft = select_ip_rows(client, device, ["198.18.25.1/24", "198.18.25.2/24"], vrfs={"198.18.25.3/24": str(blue.pk)})

    def fail():
        raise RuntimeError("A commit callback failed.")

    before_the_writer.append(lambda: transaction.on_commit(fail))
    consistency = SyncCacheConsistency(device)

    with pytest.raises(CommittedFollowUpError):
        _submit(client, device, draft)

    assert IPAddress.objects.filter(address="198.18.25.1/24").exists()
    # The write committed, so the tab publishes its change for the other pages of the device.
    state = cache.get(consistency.state_key(SyncTab.IP_ADDRESSES, SERVER_KEY))
    assert (state["state"], state["source_tab"]) == (SyncTabState.LOCALLY_CHANGED, SyncTab.IP_ADDRESSES)
    after = ip_tab(client, device)
    assert not _checked(after, "198.18.25.1/24")
    assert _checked(after, "198.18.25.2/24")
    assert read_ip_row(client, device, "198.18.25.3/24").shown_vrf == str(blue.pk)
    # The written row is consumed: the draft holds only the rows that were not written.
    user = get_user_model().objects.get(username="ip-draft-follow-up-user")
    assert set(_stored_draft_record(user, device)["entries"]) == {"198.18.25.2/24", "198.18.25.3/24"}


def test_a_submit_answer_names_no_revision_when_another_window_changed_the_draft_meanwhile(
    client, tab, before_the_writer
):
    from netbox_librenms_plugin import source_cache
    from netbox_librenms_plugin.acquisition.registry import Resource
    from netbox_librenms_plugin.tests.view_test_helpers import make_request

    draft = select_ip_rows(client, tab, [CREATE_ROW, NO_INTERFACE_ROW])
    token = ip_tab(client, tab).rows[MANAGEMENT_ROW]["data-evidence"]
    user = client.get(reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[tab.pk])).wsgi_request.user

    def other_window_selects():
        request = make_request("get", {"server_key": SERVER_KEY}, user=user)
        snapshot = source_cache.read(tab, Resource.IP_ADDRESSES, SERVER_KEY)
        stored = IP_DRAFT.find(request, tab, SERVER_KEY, snapshot)
        stored.assign(stored.draft_id, stored.revision, {MANAGEMENT_ROW: Assignment(Intent.ON, token)})

    before_the_writer.append(other_window_selects)

    response = _submit(client, tab, draft)

    # The restore puts back the refused row, but the page did not see the other window's change.
    assert "X-Draft-Revision" not in response
    after = ip_tab(client, tab)
    assert _checked(after, NO_INTERFACE_ROW) and _checked(after, MANAGEMENT_ROW)


def test_a_failure_after_the_claim_and_before_the_writer_puts_the_selection_back(client, tab):
    from django.db import DatabaseError, connection

    draft = select_ip_rows(client, tab, [CREATE_ROW, NO_INTERFACE_ROW])
    state = {"claimed": False}

    def fail_after_the_claim(execute, sql, params, many, context):
        if "pg_advisory_xact_lock" in sql:
            state["claimed"] = True
        elif state["claimed"] and '"ipam_vrf"' in sql:
            raise DatabaseError("The reassessment after the claim failed.")
        return execute(sql, params, many, context)

    with connection.execute_wrapper(fail_after_the_claim), pytest.raises(DatabaseError):
        _submit(client, tab, draft)

    after = ip_tab(client, tab)
    assert _checked(after, CREATE_ROW) and _checked(after, NO_INTERFACE_ROW)


class TestTheConfirmation:
    """The dialog writes its signed rows and takes them out of the draft, and leaves the other rows of the draft."""

    @pytest.fixture
    def conflicts(self, client, tab):
        """Submit two rows whose addresses are on another interface, so that both ask for a confirmation."""
        other = make_interface(tab, "eth99", iface_type="1000base-t")
        for address in (CREATE_ROW, MANAGEMENT_ROW):
            make_ip(address, assigned_object=other)
        draft = select_ip_rows(client, tab, [CREATE_ROW, MANAGEMENT_ROW])
        return _submit(client, tab, draft)

    @staticmethod
    def _confirm(client, owner, response, **fields):
        state = ip_tab(client, owner)
        return client.post(
            reverse("plugins:netbox_librenms_plugin:sync_device_ip_addresses", args=["device", owner.pk]),
            {
                "server_key": SERVER_KEY,
                "conflict_intent": [conflict["intent"] for conflict in response.context["conflicts"]],
                **draft_state(state),
                **fields,
            },
            **HTMX,
        )

    def test_a_confirmed_row_leaves_the_draft_and_the_other_row_stays(self, client, tab, conflicts):
        response = self._confirm(client, tab, conflicts, force_selected="1", force_conflict=CREATE_ROW)

        assert IPAddress.objects.get(address=CREATE_ROW).assigned_object.name == "eth10"
        after = ip_tab(client, tab)
        assert "data-evidence-changed" not in after.rows[CREATE_ROW]
        assert _checked(after, MANAGEMENT_ROW)
        assert response["X-Draft-Revision"] == after.table["data-draft-revision"]

    def test_a_confirmation_after_a_change_of_another_window_names_no_revision(self, client, tab, conflicts):
        shown = ip_tab(client, tab)
        assert _select(client, shown, [NO_INTERFACE_ROW]).status_code == 204

        response = self._confirm(
            client, tab, conflicts, force_all="1", expected_revision=shown.table["data-draft-revision"]
        )

        assert "X-Draft-Revision" not in response
        after = ip_tab(client, tab)
        assert _checked(after, NO_INTERFACE_ROW)
        assert not any("data-evidence-changed" in attrs for attrs in after.rows.values())

    def test_a_confirmation_with_no_change_checked_writes_nothing_and_says_so(self, client, tab, conflicts):
        before = ip_tab(client, tab)

        response = self._confirm(client, tab, conflicts, force_selected="1")

        assert IPAddress.objects.get(address=CREATE_ROW).assigned_object.name == "eth99"
        # The dialog stays open, and the draft did not change.
        assert "closeModal" not in response.get("HX-Trigger", "")
        assert _messages(response) and SELECTION_CHANGED not in _messages(response)
        after = ip_tab(client, tab)
        assert after.table["data-draft-revision"] == before.table["data-draft-revision"]
        assert _checked(after, CREATE_ROW) and _checked(after, MANAGEMENT_ROW)
