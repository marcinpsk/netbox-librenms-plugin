"""The VLAN scope of a row: what the dialog writes, what a page change keeps, and what the form submits."""

import json
from html import escape

import pytest
from playwright.sync_api import expect

from test_sync_cache_browser import SELECTION_PAGE_URL, _add_page_scripts, _selection_form_pairs

GROUPS = [
    {"id": "global", "name": "Global", "scope": ""},
    {"id": "group:1", "name": "Group A", "scope": ""},
    {"id": "group:7", "name": "Group G", "scope": ""},
]
NAMES = {group["id"]: group["name"] for group in GROUPS}


def _row(port_id, scope, groups=GROUPS, vid=501):
    """Return a VM row with one VID as the table renders it: without a scope, the VID is ambiguous and submits nothing."""
    state = "resolved" if scope else "ambiguous"
    css = "text-success" if scope else "text-warning"
    vlans = [{"vid": vid, "type": "T", "scope": scope, "group_name": NAMES.get(scope, ""), "css": css, "state": state}]
    return f"""<tr data-port-id="{port_id}">
      <td data-col="selection"><input type="checkbox" name="select" value="{port_id}"></td>
      <td data-col="vlans"><span title="VLAN {vid}(T) &rarr; {NAMES.get(scope, "Ambiguous")}"><span class="{css}">{vid}(T)</span></span
        ><button type="button" class="vlan-edit-btn" data-interface="eth{port_id}" data-row-key="{port_id}"
          data-object-type="virtualmachine" data-device-id="1" data-vlans='{escape(json.dumps(vlans))}' data-vlan-groups='{escape(json.dumps(groups))}'
          >Edit</button><input type="hidden" name="vlan_group_{port_id}_{vid}" value="{scope}" class="vlan-group-hidden"
          data-vid="{vid}"{"" if scope else " disabled"}></td></tr>"""


def _answer(page, path, answer, status=200):
    """Give *answer* to each request to the plugin endpoint *path* from now on."""
    body = json.dumps(answer)
    page.route(
        f"**/plugins/librenms_plugin/{path}/",
        lambda route: route.fulfill(status=status, content_type="application/json", body=body),
    )


def _open(page, *rows):
    """Serve one page of the interfaces table with *rows*, as ``(port ID, automatic scope[, offered groups[, VID]])``."""
    page.set_default_timeout(5000)
    html = f"""<!doctype html><html><body>
      <form id="sync-form" method="post" action="{SELECTION_PAGE_URL}/submit">
        <input type="hidden" name="csrfmiddlewaretoken" value="test-token">
        <table id="librenms-interface-table"><tbody>{"".join(_row(*row) for row in rows)}</tbody></table>
        <button type="submit" id="do-sync">Sync</button>
      </form>
      <div id="vlanDetailModal"><div class="modal-body"><span id="vlanModalInterfaceName"></span>
        <table><tbody id="vlanDetailTableBody"></tbody></table>
        <input type="checkbox" id="applyVlanGroupToAll"><button type="button" id="saveVlanGroups">Save</button></div></div>
      </body></html>"""
    page.route(f"{SELECTION_PAGE_URL}**", lambda route: route.fulfill(status=200, content_type="text/html", body=html))
    _answer(page, "verify-vlan-group", {"status": "success", "css_class": "text-danger", "state": "missing"})
    _answer(page, "save-vlan-group-overrides", {"status": "success"})
    page.goto(SELECTION_PAGE_URL)
    _add_page_scripts(page)
    page.evaluate("initializeCheckboxes(); initializeVlanGroupSelects(); initializeVlanModalSave()")


def _check(page, port_id):
    page.locator(f"input[name=select][value='{port_id}']").check()


def _choose(page, port_id, scope=None, *, save=True, apply_to_all=False):
    """Open the dialog of a row, choose *scope* when it has one, and save."""
    page.locator(f"tr[data-port-id='{port_id}'] .vlan-edit-btn").click()
    if scope is not None:
        with page.expect_response("**/verify-vlan-group/"):
            page.locator("#vlanDetailTableBody select").select_option(scope)
        expect(page.locator("#saveVlanGroups")).to_be_enabled()
    if apply_to_all:
        page.locator("#applyVlanGroupToAll").check()
    if save:
        page.locator("#saveVlanGroups").click()


def _submitted(page):
    """Submit the form and return the VLAN scopes that it posts."""
    with page.expect_request(f"{SELECTION_PAGE_URL}/submit") as request:
        page.click("#do-sync")
    return {
        name: value for name, value in _selection_form_pairs(request.value.post_data) if name.startswith("vlan_group_")
    }


def _tooltip(page, port_id):
    return page.locator(f"tr[data-port-id='{port_id}'] [data-col=vlans] > span").get_attribute("title")


def _colour(page, port_id):
    return page.locator(f"tr[data-port-id='{port_id}'] [data-col=vlans] > span > span").get_attribute("class")


def _apply_to_all(page, port_id, scope):
    """Save the dialog of a row for all rows, and wait until the row submits the scope."""
    _choose(page, port_id, scope, apply_to_all=True)
    expect(page.locator(f"[name=vlan_group_{port_id}_501]")).to_have_value(scope)


@pytest.mark.parametrize("dialog", ["not opened", "saved without a change", "applied to all rows"])
def test_an_automatic_scope_of_an_earlier_page_does_not_replace_the_rendered_one(page, dialog):
    """The row shows Group G, so it submits Group G: the user never chose Global for this row alone."""
    _open(page, ("10", "global"), ("11", "group:1"))
    _check(page, "10")
    if dialog == "saved without a change":
        _choose(page, "10")
    elif dialog == "applied to all rows":
        _choose(page, "11", "global", apply_to_all=True)
        page.wait_for_function("document.querySelector('[name=vlan_group_11_501]').value === 'global'")
    _open(page, ("20", "global"))
    _open(page, ("10", "group:7"))

    assert page.locator("input[value='10']").is_checked()
    assert "Group G" in _tooltip(page, "10")
    assert _submitted(page) == {"vlan_group_10_501": "group:7"}


def test_an_ambiguous_row_stays_without_a_scope_after_a_page_change(page):
    _open(page, ("10", "group:1"))
    _check(page, "10")
    _open(page, ("10", ""))

    assert page.locator("input[value='10']").is_checked()
    assert page.locator("[name=vlan_group_10_501]").is_disabled()
    assert _submitted(page) == {}


@pytest.mark.parametrize("checked", ["before", "after"])
def test_a_scope_that_the_user_chose_for_one_row_is_submitted_from_another_page(page, checked):
    _open(page, ("10", ""))
    if checked == "before":
        _check(page, "10")
    _choose(page, "10", "group:1")
    if checked == "after":
        _check(page, "10")
    _open(page, ("20", "global"))

    assert _submitted(page) == {"vlan_group_10_501": "group:1", "vlan_group_20_501": "global"}


def test_a_scope_that_the_user_chose_for_one_row_shows_on_its_page_again_without_a_state(page):
    """The page renders the state of another scope, so the row claims none for the chosen one."""
    _open(page, ("10", ""))
    _check(page, "10")
    _choose(page, "10", "group:1")
    _open(page, ("20", "global"))
    checks = []
    page.on("request", lambda request: checks.append(request.url) if "verify-vlan-group" in request.url else None)
    _open(page, ("10", "group:7"))

    vid = page.locator("tr[data-port-id='10'] [data-col=vlans] > span > span")
    assert vid.get_attribute("class") == "text-muted"
    assert vid.locator("i").count() == 0
    tooltip = _tooltip(page, "10")
    assert "Group A" in tooltip and "not checked" in tooltip
    assert _submitted(page) == {"vlan_group_10_501": "group:1"}
    assert checks == []


def test_a_chosen_scope_that_the_page_renders_too_keeps_the_rendered_state(page):
    """The VLAN was missing when the user chose the scope, and the page now shows that NetBox has it."""
    _open(page, ("10", ""))
    _check(page, "10")
    _choose(page, "10", "group:1")
    _open(page, ("10", "group:1"))

    assert "Not in NetBox" not in _tooltip(page, "10")
    assert page.locator("tr[data-port-id='10'] [data-col=vlans] > span > span").get_attribute("class") == "text-success"

    # The scope is still a choice of the user, so it replaces another automatic scope.
    _open(page, ("10", "group:7"))
    assert _submitted(page) == {"vlan_group_10_501": "group:1"}


def test_a_chosen_scope_that_the_row_does_not_offer_any_more_is_not_restored(page):
    _open(page, ("10", "group:7"))
    _check(page, "10")
    _choose(page, "10", "group:1")
    _open(page, ("10", "group:7", [GROUPS[0], GROUPS[2]]))

    assert "Group G" in _tooltip(page, "10")
    assert _submitted(page) == {"vlan_group_10_501": "group:7"}


def test_a_scope_applied_to_all_rows_skips_a_row_that_does_not_offer_it(page):
    """The row of another chassis member can have other groups in its scope."""
    _open(page, ("10", "global"), ("11", "group:7", [GROUPS[0], GROUPS[2]]))
    _choose(page, "10", "group:1", apply_to_all=True)
    page.wait_for_function("document.querySelector('[name=vlan_group_10_501]').value === 'group:1'")

    assert "Group G" in _tooltip(page, "11")
    assert _submitted(page) == {"vlan_group_10_501": "group:1", "vlan_group_11_501": "group:7"}


def test_the_dialog_changes_the_row_only_on_save(page):
    """A dialog that is closed without Save leaves the scope that the row shows and submits."""
    _open(page, ("10", "group:7"))
    _check(page, "10")
    button = page.locator(".vlan-edit-btn")
    before = button.get_attribute("data-vlans")
    _choose(page, "10", "group:1", save=False)

    assert button.get_attribute("data-vlans") == before
    page.evaluate("openVlanDetailModal(document.querySelector('.vlan-edit-btn'))")
    assert page.locator("#vlanDetailTableBody select").input_value() == "group:7"
    assert page.locator("#vlanDetailTableBody i").count() == 0
    assert _submitted(page) == {"vlan_group_10_501": "group:7"}


def test_a_scope_applied_to_all_rows_replaces_the_choice_for_a_row_of_another_page(page):
    """The page of the row then shows the scope that the server renders, not the earlier choice."""
    _open(page, ("10", "global"))
    _check(page, "10")
    _choose(page, "10", "group:7")
    _open(page, ("60", ""))
    _apply_to_all(page, "60", "group:1")
    _open(page, ("10", "group:1"))

    assert "Group A" in _tooltip(page, "10")
    assert _submitted(page) == {"vlan_group_10_501": "group:1"}


@pytest.mark.parametrize("scope", ["", "global"])
def test_a_selected_row_of_another_page_submits_the_scope_that_was_applied_to_all_rows(page, scope):
    _open(page, ("10", scope))
    _check(page, "10")
    _open(page, ("60", ""))
    _apply_to_all(page, "60", "group:1")

    assert _submitted(page) == {"vlan_group_10_501": "group:1", "vlan_group_60_501": "group:1"}


@pytest.mark.parametrize(
    ("row", "submitted"),
    [
        (("10", "group:7", [GROUPS[0], GROUPS[2]]), {"vlan_group_10_501": "group:7"}),
        (("10", "", [GROUPS[0], GROUPS[2]]), {}),
        (("10", "global", GROUPS, 502), {"vlan_group_10_502": "global"}),
    ],
    ids=["scope not offered", "ambiguous and not offered", "another VID"],
)
def test_a_scope_applied_to_all_rows_skips_a_selected_row_of_another_page_where_it_does_not_apply(page, row, submitted):
    _open(page, row)
    _check(page, "10")
    _open(page, ("60", ""))
    _apply_to_all(page, "60", "group:1")

    assert _submitted(page) == {**submitted, "vlan_group_60_501": "group:1"}


def test_a_scope_that_the_server_did_not_save_for_all_rows_changes_no_row(page):
    _open(page, ("10", "global"))
    _check(page, "10")
    _open(page, ("60", "global"))
    _answer(page, "save-vlan-group-overrides", {"message": "no data"}, status=400)
    with page.expect_response("**/save-vlan-group-overrides/"):
        _choose(page, "60", "group:1", apply_to_all=True)
    expect(page.locator(".vlan-override-error")).to_be_visible()

    assert _submitted(page) == {"vlan_group_10_501": "global", "vlan_group_60_501": "global"}


def test_the_dialog_names_the_type_of_the_object_in_each_request(page):
    """A VM and a Device can have the same primary key."""
    _open(page, ("10", "global"))
    with (
        page.expect_request("**/verify-vlan-group/") as verify,
        page.expect_request("**/save-vlan-group-overrides/") as save,
    ):
        _choose(page, "10", "group:1", apply_to_all=True)

    for request in (verify.value, save.value):
        body = request.post_data_json
        assert (body["object_type"], body["device_id"]) == ("virtualmachine", "1")


@pytest.mark.parametrize("earlier_answer", [False, True], ids=["no answer", "answer for another scope"])
def test_a_scope_whose_check_failed_is_saved_without_a_state(page, earlier_answer):
    """The state and the colour of another scope say nothing about the saved one."""
    _open(page, ("10", "global"))
    _choose(page, "10", "group:7" if earlier_answer else None, save=False)
    _answer(page, "verify-vlan-group", {"message": "no answer"}, status=500)
    with page.expect_response("**/verify-vlan-group/"):
        page.locator("#vlanDetailTableBody select").select_option("group:1")
    expect(page.locator("#saveVlanGroups")).to_be_enabled()

    assert page.locator("#vlanDetailTableBody td:first-child > span").get_attribute("class") == "text-muted"
    assert page.locator("#vlanDetailTableBody i").count() == 0
    page.locator("#saveVlanGroups").click()
    assert _colour(page, "10") == "text-muted"
    assert "Group A" in _tooltip(page, "10") and "not checked" in _tooltip(page, "10")


def test_a_scope_that_stays_as_it_was_keeps_its_state(page):
    """The user looks at another scope and goes back, and no check has an answer."""
    _open(page, ("10", "group:7"))
    _answer(page, "verify-vlan-group", {"message": "no answer"}, status=500)
    _choose(page, "10", "group:1", save=False)
    with page.expect_response("**/verify-vlan-group/"):
        page.locator("#vlanDetailTableBody select").select_option("group:7")
    expect(page.locator("#saveVlanGroups")).to_be_enabled()
    page.locator("#saveVlanGroups").click()

    assert _colour(page, "10") == "text-success"
    assert "Group G" in _tooltip(page, "10") and "not checked" not in _tooltip(page, "10")


def test_a_saved_scope_that_is_applied_to_all_rows_later_gives_its_state_too(page):
    """The dialog opens with the scope of the first save, so no check runs, and the other row leaves the ambiguous state."""
    _open(page, ("10", ""), ("11", ""), ("12", "group:1"))
    _answer(page, "verify-vlan-group", {"status": "success", "css_class": "text-danger", "state": "resolved"})
    _choose(page, "10", "group:1")
    _choose(page, "10", apply_to_all=True)
    expect(page.locator("[name=vlan_group_11_501]")).to_have_value("group:1")

    for port_id in ("10", "11"):
        assert "Group A" in _tooltip(page, port_id) and "Ambiguous" not in _tooltip(page, port_id)
    assert _colour(page, "12") == "text-success", "row 12 had the scope before, so its own state stays"
    assert _submitted(page) == {f"vlan_group_{port_id}_501": "group:1" for port_id in ("10", "11", "12")}


def test_a_new_check_of_the_scope_that_the_row_has_gives_its_colour(page):
    """Another operation changed the interface after the page was rendered, and the user checks the same scope again."""
    _open(page, ("10", "group:7"))
    _answer(page, "verify-vlan-group", {"status": "success", "css_class": "text-danger", "state": "resolved"})
    _choose(page, "10", "group:1", save=False)
    with page.expect_response("**/verify-vlan-group/"):
        page.locator("#vlanDetailTableBody select").select_option("group:7")
    expect(page.locator("#saveVlanGroups")).to_be_enabled()
    page.locator("#saveVlanGroups").click()

    assert _colour(page, "10") == "text-danger"
    assert "Group G" in _tooltip(page, "10")


@pytest.mark.parametrize(("chosen", "own_colour"), [(None, "text-success"), ("group:1", "text-danger")])
def test_a_scope_applied_to_all_rows_gives_no_other_row_the_colour_of_the_row_of_the_dialog(page, chosen, own_colour):
    """The colour compares the VLAN with one interface, and no check compares it with the others."""
    scope = chosen or "global"
    _open(page, ("10", "global"), ("11", "group:7"), ("12", scope))
    _answer(page, "verify-vlan-group", {"status": "success", "css_class": "text-danger", "state": "resolved"})
    _choose(page, "10", chosen, apply_to_all=True)
    expect(page.locator("[name=vlan_group_11_501]")).to_have_value(scope)

    assert _colour(page, "10") == own_colour
    assert _colour(page, "11") == "text-muted" and "not checked" in _tooltip(page, "11")
    assert _colour(page, "12") == "text-success", "row 12 had the scope before, so its own colour stays"
