"""
Browser checks of the Interfaces tab on the selection draft: the rows that a row requires, and the dialogs.

The test server answers what the test tells it to, so each check pins what the page sends and what it does with an
answer. The rules that decide an answer are tested against the real views.
"""

import json
from html import escape
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from test_sync_cache_browser import TEMPLATE_DIR, _navigation_loader, _serve_page_scripts, _sync_document
from test_sync_draft_writer_browser import _form_fields
from test_sync_options_browser import SAVE_PREF_PATH, _menu_markup

PAGE_URL = "https://plugin.example.com/dcim/devices/1/librenms-sync/"
API = "https://plugin.example.com/plugins/librenms_plugin/device/1/"
# The aggregate 20 requires its members 21 and 22; the member 21 requires the aggregate.
REQUIRES = {"20": ["21", "22"], "21": ["20"], "22": ["20"], "30": []}


def _dialog(template, **context):
    """Render a real dialog template of the tab."""
    from django.conf import settings
    from django.template import Context, Engine

    if not settings.configured:
        settings.configure(USE_I18N=False, USE_TZ=True)
    engine = Engine(dirs=[str(TEMPLATE_DIR.parent)])
    return engine.get_template(f"netbox_librenms_plugin/htmx/{template}").render(
        Context({"csrf_token": "csrf-test", **context}, use_l10n=False, use_tz=False)
    )


class _TabServer:
    """Serve the tab, its rows and its dialogs, and record each request in the order of arrival."""

    def __init__(self, page):
        self.page = page
        self.draft = "draft-1"
        self.revision = 5
        self.checked = set()
        self.hidden = 0
        self.hidden_rows = ""
        self.auto_select = True
        # Whether the tab shows a draft table, and the prefix of the evidence that its rows show.
        self.table = True
        self.evidence = "token"
        self.renders = 0
        # The requests as (kind, fields), the kinds whose answer waits, and the waiting answers.
        self.requests = []
        self.hold = set()
        self.held = []
        # The state of the next selection answer that the test sets, and the answer of the next dialog save.
        self.answer = {}
        self.refusal = None
        # The rows that wait for a member, and the answer of the next preview of a VLAN scope.
        self.unassigned = set()
        self.preview = {
            "status": 200,
            "content_type": "text/html",
            "body": '<span class="text-success">Untagged</span>',
        }
        self.errors = []
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        _serve_page_scripts(page)
        page.route(f"{PAGE_URL}**", lambda route: self._take("page", route))
        page.route(f"**{SAVE_PREF_PATH}", lambda route: route.fulfill(status=200, body='{"status": "ok"}'))
        page.route(f"{API}**", lambda route: self._take(urlsplit(route.request.url).path.split("/")[5], route))

    def _take(self, kind, route):
        request = route.request
        if request.method == "POST":
            kind = {"vlans": "save", "members": "members_save"}.get(kind, kind)
        self.page_url = request.url
        self.requests.append((kind, _form_fields(request) if request.method == "POST" else {}))
        answer = getattr(self, f"_{kind}")()
        if kind in self.hold:
            self.held.append((kind, route, answer))
        else:
            route.fulfill(**answer)

    def _page(self):
        return {"status": 200, "content_type": "text/html", "body": _sync_document(self.body())}

    def _selection(self):
        self.revision += 1
        posted = {key: value["state"] for key, value in json.loads(self.requests[-1][1]["assignments"]).items()}
        self.checked = self.answer.get("checked", {key for key, state in posted.items() if state == "on"})
        state = {"checked": sorted(self.checked), "refused": [], "read": [], "hidden_refused": [], **self.answer}
        state["checked"] = sorted(self.checked)
        headers = {
            "X-Draft-Revision": str(self.revision),
            "X-Draft-Hidden": str(self.hidden),
            "X-Draft-Hidden-Rows": "",
        }
        return {"status": 200, "content_type": "application/json", "body": json.dumps(state), "headers": headers}

    def _choice(self):
        self.revision += 1
        state = {"checked": [], "refused": [], "read": ["21"], "hidden_refused": []}
        headers = {"X-Draft-Revision": str(self.revision), "X-Draft-Hidden": "0", "X-Draft-Hidden-Rows": ""}
        return {"status": 200, "content_type": "application/json", "body": json.dumps(state), "headers": headers}

    def _option(self):
        self.revision += 1
        headers = {"X-Draft-Revision": str(self.revision), "X-Draft-Hidden": "0", "X-Draft-Hidden-Rows": ""}
        return {"status": 204, "body": "", "headers": headers}

    def _sync(self):
        return {"status": 200, "body": "", "headers": {"HX-Reswap": "none"}}

    def _lag(self):
        return {"status": 200, "content_type": "application/json", "body": json.dumps({"status": "success"})}

    def _row(self):
        return {"status": 200, "content_type": "text/html", "body": self.row("21")}

    def _vlans(self):
        if "vid=" in self.page_url:
            return self.preview
        lines = [{"vid": 100, "scope": "", "uses": [{"type": "U", "css_class": "text-warning", "note": ""}]}]
        scopes = [("global", "Global"), ("group:7", "Campus")]
        body = _dialog("interface_vlans.html", label="eth21", lines=lines, scopes=scopes, save_url=f"{API}vlans/")
        return {"status": 200, "content_type": "text/html", "body": body}

    def _move(self):
        return {"status": 204, "body": ""}

    def _refresh(self):
        return {"status": 200, "content_type": "text/html", "body": self.tab()}

    def _members(self):
        body = _dialog("interface_members.html", members=[{"pk": 2, "name": "member-2"}], save_url=f"{API}members/")
        return {"status": 200, "content_type": "text/html", "body": body}

    def _members_save(self):
        return self._save()

    def _save(self):
        if self.refusal:
            return self.refusal
        sent = self.requests[-1][1]
        if (sent["draft_id"], sent["expected_revision"]) != (self.draft, str(self.revision)):
            return _refused_save(409)
        self.revision += 1
        headers = {
            "X-Draft-Revision": str(self.revision),
            "X-Draft-Hidden": "0",
            "X-Draft-Hidden-Rows": "",
            # The order of the real answer (test_interface_selection_draft.py).
            "HX-Trigger": json.dumps({"lnms-results-stale": None, "closeModal": None}),
        }
        return {"status": 204, "body": "", "headers": headers}

    def row(self, key):
        self.renders += 1
        checked = " checked" if key in self.checked else ""
        evidence = "" if key in self.unassigned else f'data-evidence="{self.evidence}-{key}"'
        return f"""<tr data-row-key="{key}" {evidence} data-requires="{" ".join(REQUIRES[key])}"
            data-rendered="{self.renders}" hx-get="{API}row/" hx-trigger="librenms:row-read" hx-target="this"
            hx-swap="outerHTML" hx-sync="this:replace">
            <td><input type="checkbox" name="select" value="{key}"{checked}></td>
            <td><select data-draft-choice="member"><option value="1" selected>1</option><option value="2">2</option></select>
                <button type="button" class="lag-sync-btn" data-port-id="{key}" data-lag-port-id="20"
                        data-sync-url="{API}lag/">LAG</button>
                <button type="submit" name="sync_one" value="{key}">Sync</button>
                <button type="submit" name="rebind_one" value="{key}">Rebind</button></td>
            <td><button type="button" class="vlan-edit" data-draft-dialog hx-get="{API}vlans/"
                        hx-trigger="click" hx-target="#htmx-modal-content" hx-swap="innerHTML"
                        hx-sync="#htmx-modal-content:replace">VLANs</button></td></tr>"""

    def tab(self):
        """Return the content of the tab: the draft table and its controls, or an action that needs no draft."""
        if not self.table:
            self.renders += 1
            return f"""<button type="button" id="move" data-draft-command="action" hx-post="{API}move/" hx-swap="none"
                data-rendered="{self.renders}">Move</button>"""
        return f"""<button type="button" id="refresh" data-draft-command="refresh" hx-post="{API}refresh/"
                        hx-target="#interfaces">Refresh</button>
                <button type="submit" form="interface-sync-form" id="sync-selected">
                  <span class="spinner spinner-border d-none"></span>Sync Selected Interfaces</button>
                <button type="button" id="bulk-vc-member-button" data-draft-dialog hx-get="{API}members/"
                        hx-target="#htmx-modal-content" hx-sync="#htmx-modal-content:replace" disabled>Bulk Edit VC Member</button>
                <div class="{"" if self.hidden else "d-none"}" data-hidden-selection>
                  <span data-hidden-one>1</span><span data-hidden-many><b data-hidden-count>{self.hidden}</b></span>
                  <span data-hidden-refused class="d-none"><b data-hidden-refused-names></b></span>
                  <button type="button" data-clear-hidden>Clear</button></div>
                <form method="post" id="interface-sync-form" data-draft-command="draft" hx-post="{API}sync/" hx-target="#htmx-modal-content">
                <input type="hidden" name="csrfmiddlewaretoken" value="csrf-test">
                <table id="librenms-interface-table" data-draft-id="{self.draft}" data-draft-revision="{self.revision}"
                       data-draft-hidden="{self.hidden}" data-draft-hidden-rows="{self.hidden_rows}" data-draft-requires="true"
                       data-selection-url="{escape(API)}selection/" data-option-url="{escape(API)}option/"
                       data-choice-url="{escape(API)}choice/">
                  <tbody>{"".join(self.row(key) for key in REQUIRES)}</tbody>
                </table></form>"""

    def body(self):
        return f"""<style>.modal, .d-none {{ display: none }} .modal.show {{ display: block }}</style>{_navigation_loader()}
            <div id="librenms-sync-tabs" data-active-tab="interfaces" data-server-key="default">
              <a id="page-2" data-sync-nav href="?tab=interfaces&amp;interfaces_page=2">2</a>
              {_menu_markup(auto_select=self.auto_select)}
              <div id="interfaces" data-sync-filter-tab="interfaces">{self.tab()}
              </div>
            </div>
            <div id="htmx-modal" class="modal" tabindex="-1"><div class="modal-dialog"><div class="modal-content"
                id="htmx-modal-content"></div></div></div>"""

    def open(self):
        self.page.goto(f"{PAGE_URL}?tab=interfaces")
        self.page.wait_for_function("history.state && history.state.lnmsSync === true")
        self.requests.clear()

    def wait_for(self, kind, count=1):
        """Wait until *count* requests of *kind* came, and return the fields of the last one."""
        for _attempt in range(100):
            fields = [fields for sent, fields in self.requests if sent == kind]
            if len(fields) >= count:
                return fields[-1]
            self.page.wait_for_timeout(50)
        raise AssertionError(f"no request {count} of {kind}: {[sent for sent, _fields in self.requests]}")

    def wait_until(self, condition):
        """Wait until *condition* holds."""
        for _attempt in range(100):
            if condition():
                return
            self.page.wait_for_timeout(50)
        raise AssertionError("the condition did not come")

    def release(self):
        """Answer the oldest waiting request."""
        _kind, route, answer = self.held.pop(0)
        route.fulfill(**answer)


@pytest.fixture
def server(page):
    server = _TabServer(page)
    yield server
    assert server.errors == []


def _box(page, key):
    return page.locator(f'tr[data-row-key="{key}"] input[name="select"]')


def _checked(page):
    return {box.get_attribute("value") for box in page.locator('input[name="select"]:checked').all()}


def _open_vlans(page):
    page.click('tr[data-row-key="21"] .vlan-edit')
    dialog = page.locator("#htmx-modal")
    expect(dialog).to_be_visible()
    return dialog


def _read_tab(page):
    """Read the tab as the cache check does, and wait for the new rows."""
    rendered = page.locator('tr[data-row-key="21"]').get_attribute("data-rendered")
    page.evaluate("document.dispatchEvent(new CustomEvent('lnms-results-stale'))")
    expect(page.locator('tr[data-row-key="21"]')).not_to_have_attribute("data-rendered", rendered)


def test_a_check_ticks_the_required_rows_at_once_and_sends_the_evidence_that_the_page_shows_for_them(page, server):
    server.open()
    server.hold.add("selection")
    server.answer = {"checked": {"20", "21", "22"}}

    _box(page, "20").check()

    assert _checked(page) == {"20", "21", "22"}
    sent = server.wait_for("selection")
    # The page posts only the row that the user checked: the server decides which rows it requires.
    assert json.loads(sent["assignments"]) == {"20": {"state": "on", "token": "token-20"}}
    assert json.loads(sent["tokens"]) == {"21": "token-21", "22": "token-22"}
    server.release()
    expect(page.locator("#bulk-vc-member-button")).to_be_enabled()
    assert _checked(page) == {"20", "21", "22"}


def test_a_check_ticks_no_required_row_when_the_option_is_off(page, server):
    server.auto_select = False
    server.open()

    _box(page, "20").check()

    assert _checked(page) == {"20"}


def test_the_answer_corrects_the_ticks_and_the_page_reads_a_row_that_a_submit_would_refuse(page, server):
    server.open()
    rendered = page.locator('tr[data-row-key="21"]').get_attribute("data-rendered")
    # The user excluded row 22 before, and row 21 changed after the page showed it.
    server.answer = {"checked": {"20", "21"}, "refused": ["21"], "hidden_refused": ["eth99"]}

    _box(page, "20").check()

    expect(_box(page, "22")).not_to_be_checked()
    expect(page.locator('tr[data-row-key="21"]')).not_to_have_attribute("data-rendered", rendered)
    assert _checked(page) == {"20", "21"}
    expect(page.locator("[data-hidden-refused-names]")).to_have_text("eth99")


def test_the_answer_of_an_earlier_write_does_not_undo_a_later_tick(page, server):
    server.open()
    server.hold.add("selection")
    _box(page, "30").check()
    server.wait_for("selection")
    server.hold.clear()
    server.answer = {"checked": {"20", "21", "22", "30"}}
    _box(page, "20").check()

    server.release()
    page.wait_for_timeout(50)

    assert _checked(page) == {"20", "21", "22", "30"}
    server.wait_for("selection", 2)
    assert _checked(page) == {"20", "21", "22", "30"}


def test_the_member_button_works_also_when_every_selected_row_is_on_another_page(page, server):
    server.hidden = 2
    server.open()

    expect(page.locator("#bulk-vc-member-button")).to_be_enabled()


@pytest.mark.parametrize("control", ["#autoSelectLagMembers", "#reset-interface-sync-options"])
def test_the_menu_switches_the_automatic_selection_of_the_draft_on(page, server, control):
    server.auto_select = False
    server.open()

    # The menu is closed, and its state is not the subject.
    page.locator(control).evaluate("control => control.click()")

    assert server.wait_for("option")["auto_select"] == "on"


def test_a_rebind_posts_its_row_and_claims_no_selection(page, server):
    server.open()
    _box(page, "30").check()
    server.wait_for("selection")

    page.locator('tr[data-row-key="21"] [name="rebind_one"]').click()

    fields = server.wait_for("sync")
    assert fields["rebind_one"] == "21"
    assert not {"checked", "shown", "hidden_rows"} & fields.keys()
    expect(_box(page, "30")).to_be_checked()


def test_a_row_that_waits_for_a_member_can_be_picked_and_the_member_button_then_works(page, server):
    server.unassigned = {"30"}
    server.open()

    _box(page, "30").check()

    expect(page.locator("#bulk-vc-member-button")).to_be_enabled()
    # The page shows no operation of the row, so the pick approves nothing.
    assert json.loads(server.wait_for("selection")["assignments"]) == {"30": {"state": "on", "token": None}}


@pytest.mark.parametrize(
    ("button", "kind"), [(".lag-sync-btn", "lag"), ('[name="sync_one"]', "sync"), ('[name="rebind_one"]', "sync")]
)
def test_an_action_of_a_row_waits_for_the_row_of_the_chosen_member(page, server, button, kind):
    server.open()
    server.hold.add("row")
    row = page.locator('tr[data-row-key="21"]')
    row.locator("select").select_option("2")
    server.wait_for("row")

    # The row still shows what holds for the old member.
    row.locator(button).click()

    expect(page.locator("#librenms-draft-notice")).to_be_visible()
    expect(page.locator("#sync-selected")).to_be_enabled()
    server.release()
    expect(row).not_to_have_attribute("data-rendered", "2")
    assert kind not in [sent for sent, _fields in server.requests]
    row.locator(button).click()
    server.wait_for(kind)


def test_a_relationship_button_without_its_data_shows_that_it_cannot_act(page, server):
    server.open()
    button = page.locator('tr[data-row-key="21"] .lag-sync-btn')
    button.evaluate("button => button.removeAttribute('data-lag-port-id')")

    button.click()

    expect(button.locator(".mdi-alert")).to_have_count(1)
    assert server.requests == []


def test_an_action_of_a_row_does_not_go_while_the_tab_still_shows_what_a_dialog_changed(page, server):
    server.open()
    server.hold.add("page")
    _open_vlans(page).locator("button[type=submit]").click()
    server.wait_for("page")

    page.locator('tr[data-row-key="21"] .lag-sync-btn').click()

    expect(page.locator("#librenms-draft-notice")).to_be_visible()
    assert "lag" not in [sent for sent, _fields in server.requests]


def test_a_dialog_opens_after_the_writes_before_it(page, server):
    server.open()
    server.hold.add("selection")
    _box(page, "30").check()
    page.click('tr[data-row-key="21"] .vlan-edit')
    server.wait_for("selection")
    page.wait_for_timeout(200)
    assert [kind for kind, _fields in server.requests] == ["selection"]

    server.release()

    expect(page.locator("#htmx-modal")).to_be_visible()


def test_a_dialog_save_names_the_draft_and_the_shown_rows_and_closes_the_dialog(page, server):
    server.open()
    dialog = _open_vlans(page)

    # A read of the tab under the dialog leaves it open, and its save still names the current draft.
    _read_tab(page)
    expect(dialog).to_be_visible()
    dialog.locator("#apply-vlans-to-all").check()
    dialog.locator("button[type=submit]").click()

    sent = server.wait_for("save")
    assert (sent["draft_id"], sent["expected_revision"], sent["apply_to_all"]) == ("draft-1", "5", "on")
    assert json.loads(sent["shown"]) == list(REQUIRES)
    assert json.loads(sent["tokens"]) == {key: f"token-{key}" for key in REQUIRES}
    expect(dialog).to_be_hidden()
    # The page reads the tab, which shows the stored choices.
    server.wait_for("page", 2)


def test_the_focus_returns_to_the_row_after_a_dialog_save(page, server):
    server.open()
    rendered = page.locator('tr[data-row-key="21"]').get_attribute("data-rendered")

    _open_vlans(page).locator("button[type=submit]").click()

    expect(page.locator('tr[data-row-key="21"]')).not_to_have_attribute("data-rendered", rendered)
    page.wait_for_function("document.activeElement.closest('tr')?.dataset.rowKey === '21'")


def test_the_focus_goes_to_no_row_of_another_tab_that_has_the_key_of_the_row_of_the_dialog(page, server):
    server.open()
    server.hold.add("page")
    page.click("#page-2")
    server.wait_for("page")
    dialog = _open_vlans(page)
    server.draft = "draft-ip"
    server.held[0][2].update(server._page())
    server.release()
    expect(page.locator('[data-draft-id="draft-ip"]')).to_have_count(1)

    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    page.wait_for_timeout(200)
    assert page.evaluate("document.activeElement.closest('tr') === null")


def test_a_second_press_of_save_stores_once_and_says_nothing(page, server):
    server.open()
    server.hold.add("save")
    dialog = _open_vlans(page)

    dialog.locator("button[type=submit]").dblclick()
    server.wait_for("save")
    server.release()

    expect(dialog).to_be_hidden()
    server.wait_for("page")
    page.wait_for_timeout(100)
    assert [sent for sent, _fields in server.requests].count("save") == 1
    expect(page.locator("#librenms-draft-notice")).to_have_count(0)


def _refused_save(status):
    """Return the answer of a refused save; a conflict (409) has no body."""
    return {
        "status": status,
        "content_type": "text/plain",
        "body": "" if status == 409 else "VLAN 100 has no scope.",
    }


def _choose_scope(dialog, value="group:7"):
    dialog.locator('select[name="vlan_100"]').select_option(value)


def test_a_dialog_takes_no_input_from_the_press_of_save_until_the_answer(page, server):
    server.open()
    server.hold.add("save")
    server.refusal = {"status": 400, "content_type": "text/plain", "body": "VLAN 100 has no scope."}
    dialog = _open_vlans(page)
    controls = [dialog.locator(name) for name in ('[name="vlan_100"]', "#apply-vlans-to-all", "button[type=submit]")]
    _choose_scope(dialog)

    controls[-1].click()
    server.wait_for("save")

    for control in controls:
        expect(control).to_be_disabled()
    server.refusal = None
    server.release()
    for control in controls:
        expect(control).to_be_enabled()
    _choose_scope(dialog, "global")
    controls[-1].click()
    assert server.wait_for("save", 2)["vlan_100"] == "global"


@pytest.mark.parametrize("preview", [200, 400])
@pytest.mark.parametrize("status", [400, 409, 500])
def test_a_check_of_a_scope_that_a_save_overtakes_changes_nothing_in_the_dialog(page, server, status, preview):
    server.open()
    dialog = _open_vlans(page)
    server.hold.add("vlans")
    server.preview |= {"status": preview}
    ended = []
    for event in ("requestfinished", "requestfailed"):
        page.on(event, lambda request: ended.append(request) if "vid=" in request.url else None)
    _choose_scope(dialog)
    server.wait_for("vlans", 2)
    server.refusal = _refused_save(status)
    dialog.locator("button[type=submit]").click()
    alert = dialog.locator("[data-dialog-refusal]")
    expect(alert).to_be_visible()
    before = dialog.locator("#htmx-modal-content").inner_html()

    # The save ends the check, or the page gets its answer here.
    server.release()
    server.wait_until(lambda: ended)
    page.evaluate("() => new Promise((done) => requestAnimationFrame(() => setTimeout(done)))")

    assert dialog.locator("#htmx-modal-content").inner_html() == before


@pytest.mark.parametrize("status", [400, 409, 500])
def test_the_page_says_that_a_save_was_refused_when_the_user_closed_the_dialog(page, server, status):
    server.open()
    server.hold.add("save")
    server.refusal = _refused_save(status)
    dialog = _open_vlans(page)
    dialog.locator("button[type=submit]").click()
    server.wait_for("save")
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    _box(page, "30").check()

    server.release()

    notice = page.locator("#librenms-draft-notice")
    expect(notice).to_be_visible()
    if status != 409:
        expect(notice).to_contain_text("VLAN 100 has no scope.")
    if status in (409, 500):
        # The draft can have changed, so the tick after the save went to a draft that the page did not know.
        expect(_box(page, "30")).not_to_be_checked()
    else:
        assert json.loads(server.wait_for("selection")["assignments"])["30"]["state"] == "on"


def test_a_new_scope_shows_no_state_until_the_server_checked_it(page, server):
    server.open()
    dialog = _open_vlans(page)
    line = dialog.locator("#interface-vlan-100 span")
    expect(line).to_have_class("text-warning me-2")
    server.hold.add("vlans")

    _choose_scope(dialog)

    server.wait_for("vlans", 2)
    expect(line).to_have_class("text-muted me-2")
    server.release()
    expect(line).to_have_class("text-success")


@pytest.mark.parametrize("failure", ["status", "network"])
def test_a_scope_that_could_not_be_checked_shows_no_state_and_the_dialog_says_so(page, server, failure):
    server.open()
    dialog = _open_vlans(page)
    checked = server.preview
    server.preview = {"status": 400, "content_type": "text/plain", "body": "The group of VLAN 100 is gone."}
    if failure == "network":
        page.route(f"{API}vlans/?vid=**", lambda route: route.abort())

    _choose_scope(dialog)

    alert = dialog.locator("[data-dialog-refusal]")
    expect(alert).to_be_visible()
    if failure == "status":
        expect(alert).to_contain_text("The group of VLAN 100 is gone.")
    expect(dialog.locator("#interface-vlan-100 span")).to_have_class("text-muted me-2")
    # A later check that works takes the message away.
    page.unroute(f"{API}vlans/?vid=**")
    server.preview = checked
    _choose_scope(dialog, "global")
    expect(alert).to_be_hidden()
    expect(dialog.locator("#interface-vlan-100 span")).to_have_class("text-success")


@pytest.mark.parametrize("closed", [False, True])
def test_a_dialog_save_without_an_answer_reads_the_draft_and_does_not_say_that_nothing_was_stored(page, server, closed):
    server.open()
    server.hold.add("save")
    dialog = _open_vlans(page)
    dialog.locator("button[type=submit]").click()
    server.wait_for("save")
    if closed:
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()

    # The server stored the choice, and its answer is lost.
    server.held.pop(0)[1].abort()
    assert server.revision == 6

    server.wait_for("page")
    expect(page.locator("#librenms-interface-table")).to_have_attribute("data-draft-revision", "6")
    said = page.locator("#librenms-draft-notice" if closed else "#htmx-modal [data-dialog-refusal]")
    expect(said).to_be_visible()
    expect(said).not_to_contain_text("Not stored")
    if not closed:
        expect(dialog.locator("button[type=submit]")).to_be_disabled()
    # The page takes new input again on the draft that it read.
    page.evaluate("hideModal(document.getElementById('htmx-modal'))")
    _box(page, "30").check()
    assert server.wait_for("selection")["expected_revision"] == "6"


def _read_a_tab_without_a_table(page, server):
    """Read the tab as the cache check does, when the server shows no draft on it any more."""
    server.table = False
    page.evaluate("document.dispatchEvent(new CustomEvent('lnms-results-stale'))")
    expect(page.locator("#librenms-interface-table")).to_have_count(0)


@pytest.mark.parametrize("pressed", ["before the answer", "during the read"])
def test_no_dialog_opens_on_the_selection_that_a_failed_save_dropped(page, server, pressed):
    server.checked = {"20"}
    server.open()
    server.hold |= {"save", "page"}
    server.refusal = {"status": 500, "content_type": "text/plain", "body": "Failed."}
    dialog = _open_vlans(page)
    dialog.locator("button[type=submit]").click()
    server.wait_for("save")
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    _box(page, "20").uncheck()
    _box(page, "30").check()
    if pressed == "before the answer":
        page.click("#bulk-vc-member-button")
    server.release()
    server.wait_for("page")
    if pressed == "during the read":
        page.click("#bulk-vc-member-button")
    server.release()
    expect(_box(page, "20")).to_be_checked()

    page.wait_for_timeout(200)
    assert "members" not in [sent for sent, _fields in server.requests]
    # The user opens it again on the selection that the page shows now.
    page.click("#bulk-vc-member-button")
    expect(dialog.locator("#interface-members-form")).to_be_visible()


def test_no_dialog_opens_on_the_input_that_the_server_refused_before_it(page, server):
    server.open()
    held = []
    page.route(f"{API}selection/", lambda route: held.append(route))
    _box(page, "30").check()
    page.click("#bulk-vc-member-button")
    server.wait_until(lambda: held)

    held[0].fulfill(status=400, content_type="text/plain", body="Row 30 is gone.")

    server.wait_for("page")
    expect(page.locator("#librenms-draft-notice")).to_contain_text("Row 30 is gone.")
    page.wait_for_timeout(200)
    assert "members" not in [sent for sent, _fields in server.requests]


@pytest.mark.parametrize("read", ["before the dialog came", "under the dialog"])
def test_the_members_dialog_names_the_selection_of_the_click_that_opened_it(page, server, read):
    server.checked = {"20"}
    server.hidden_rows = "rows-at-the-click"
    server.open()
    server.hold.add("members")
    page.click("#bulk-vc-member-button")
    server.wait_for("members")
    dialog = page.locator("#htmx-modal")
    if read == "under the dialog":
        server.release()
        expect(dialog).to_be_visible()
    # Another window changed the selection and its rows.
    server.checked, server.hidden_rows, server.evidence = {"30"}, "rows-after-the-read", "later"
    _read_tab(page)
    if read == "before the dialog came":
        server.release()

    dialog.locator("button[type=submit]").click()

    sent = server.wait_for("members_save")
    assert (json.loads(sent["checked"]), sent["hidden_rows"]) == (["20"], "rows-at-the-click")
    assert json.loads(sent["shown"]) == list(REQUIRES)
    assert json.loads(sent["tokens"]) == {key: f"token-{key}" for key in REQUIRES}


@pytest.mark.parametrize("read", ["before the dialog came", "under the dialog"])
def test_a_dialog_save_after_the_draft_table_went_away_reaches_the_server(page, server, read):
    server.checked = {"20"}
    server.open()
    server.hold.add("members")
    page.click("#bulk-vc-member-button")
    server.wait_for("members")
    dialog = page.locator("#htmx-modal")
    if read == "under the dialog":
        server.release()
        expect(dialog).to_be_visible()
    _read_a_tab_without_a_table(page, server)
    if read == "before the dialog came":
        server.release()
    server.refusal = _refused_save(409)
    rendered = page.locator("#move").get_attribute("data-rendered")

    dialog.locator("button[type=submit]").click()

    assert json.loads(server.wait_for("members_save")["checked"]) == ["20"]
    expect(dialog.locator("[data-dialog-refusal]")).to_be_visible()
    page.evaluate("hideModal(document.getElementById('htmx-modal'))")
    page.click("#move")
    server.wait_for("move")
    # The page shows no draft that the conflict could have changed.
    expect(page.locator("#move")).to_have_attribute("data-rendered", rendered)


@pytest.mark.parametrize("version", [("draft-1", 6), ("draft-2", 5)], ids=["another choice", "a new draft"])
@pytest.mark.parametrize(
    ("opener", "save"), [('tr[data-row-key="21"] .vlan-edit', "save"), ("#bulk-vc-member-button", "members_save")]
)
def test_a_dialog_stores_nothing_in_a_draft_that_changed_after_it_opened(page, server, opener, save, version):
    server.checked = {"20"}
    server.open()
    page.click(opener)
    dialog = page.locator("#htmx-modal")
    expect(dialog).to_be_visible()
    # Another window changed a choice or refreshed the data, and the same rows stay selected.
    server.draft, server.revision = version
    _read_tab(page)
    rendered = page.locator('tr[data-row-key="21"]').get_attribute("data-rendered")

    dialog.locator("button[type=submit]").click()

    sent = server.wait_for(save)
    assert (sent["draft_id"], sent["expected_revision"]) == ("draft-1", "5")
    expect(dialog.locator("[data-dialog-refusal]")).to_be_visible()
    # The dialog shows the choices of an old draft, so it stores nothing more.
    expect(dialog.locator("button[type=submit]")).to_be_disabled()
    assert (server.draft, server.revision) == version
    # The page reads its draft again, but not when it already shows a newer one.
    page.evaluate("librenmsSyncDraft.flush()")
    row = expect(page.locator('tr[data-row-key="21"]'))
    (row.to_have_attribute if version[0] == "draft-2" else row.not_to_have_attribute)("data-rendered", rendered)
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    # The next dialog opens on the draft that the page read.
    page.click(opener)
    dialog.locator("button[type=submit]:enabled").click()
    expect(dialog).to_be_hidden()
    assert server.revision == version[1] + 1


@pytest.mark.parametrize("has_draft", [True, False])
@pytest.mark.parametrize("status", [204, 400, 409, 500])
def test_a_dialog_save_after_another_tab_came_changes_nothing_on_that_tab(page, server, status, has_draft):
    server.open()
    server.hold |= {"page", "save"}
    page.click("#page-2")
    server.wait_for("page")
    # The link shows another tab, with a draft of its own or with none; the user opens a dialog before it comes.
    dialog = _open_vlans(page)
    server.draft, server.revision, server.table = "draft-ip", 1, has_draft
    server.held[0][2].update(server._page())
    server.release()
    expect(page.locator('[data-draft-id="draft-ip"]' if has_draft else "#move")).to_have_count(1)
    server.hold.remove("page")
    server.requests.clear()
    dialog.locator("button[type=submit]").click()
    sent = server.wait_for("save")
    assert (sent["draft_id"], sent["expected_revision"]) == ("draft-1", "5")
    headers = {"X-Draft-Revision": "6", "HX-Trigger": json.dumps({"lnms-results-stale": None, "closeModal": None})}
    server.held.pop()[1].fulfill(
        status=status, headers=headers if status == 204 else {}, body="Failed." if status == 500 else ""
    )
    expect(dialog.locator("[data-dialog-refusal]")).to_be_visible(visible=status != 204)
    if status != 204:
        # Only after a refusal the user can correct the choice and save again.
        expect(dialog.locator("button[type=submit]")).to_be_enabled(enabled=status == 400)
    page.evaluate("hideModal(document.getElementById('htmx-modal'))")
    page.wait_for_timeout(500)

    # A read would discard what the user changed on that tab meanwhile.
    assert "page" not in [kind for kind, _fields in server.requests]
    if not has_draft:
        # A draft table that comes later gives the writer its draft.
        server.table = True
        page.evaluate("document.dispatchEvent(new CustomEvent('lnms-results-stale'))")
    _box(page, "20").check()
    sent = server.wait_for("selection")
    assert (sent["draft_id"], sent["expected_revision"]) == ("draft-ip", "1")


def test_a_dialog_that_the_user_opens_during_the_save_of_another_one_can_save(page, server):
    server.open()
    server.hold.add("save")
    dialog = _open_vlans(page)
    dialog.locator("button[type=submit]").click()
    server.wait_for("save")
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    page.click('tr[data-row-key="30"] .vlan-edit')
    server.hold.clear()
    server.release()
    server.wait_for("vlans", 2)
    expect(page.locator("#librenms-interface-table")).to_have_attribute("data-draft-revision", "6")

    dialog.locator("button[type=submit]:enabled").click()

    assert server.wait_for("save", 2)["expected_revision"] == "6"
    expect(dialog).to_be_hidden()
    assert server.revision == 7


def test_after_a_conflict_of_the_members_dialog_the_page_reads_the_tab_and_the_next_save_is_stored(page, server):
    server.checked = {"20", "30"}
    server.open()
    page.click("#bulk-vc-member-button")
    dialog = page.locator("#htmx-modal")
    expect(dialog).to_be_visible()
    # Row 20 changed after the page showed it, so it lost its approval at the same revision.
    server.checked = {"30"}
    server.refusal = _refused_save(409)
    dialog.locator("button[type=submit]").click()
    expect(dialog.locator("[data-dialog-refusal]")).to_be_visible()
    expect(_box(page, "20")).not_to_be_checked()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    server.refusal = None

    page.click("#bulk-vc-member-button")
    server.wait_for("members", 2)
    dialog.locator("button[type=submit]:enabled").click()

    assert json.loads(server.wait_for("members_save", 2)["checked"]) == ["30"]
    expect(dialog).to_be_hidden()


def test_no_dialog_save_goes_while_the_page_reads_the_draft_again(page, server):
    server.checked = {"20"}
    server.open()
    page.click("#bulk-vc-member-button")
    dialog = page.locator("#htmx-modal")
    expect(dialog).to_be_visible()
    server.hold.add("page")
    page.route(f"{API}selection/", lambda route: route.fulfill(status=409))
    # The dialog covers the row for a user; a write that waited gives the same answer.
    _box(page, "30").evaluate("box => box.click()")
    server.wait_for("page")

    dialog.locator("button[type=submit]").click()

    # The user can try again after the refusal.
    expect(dialog.locator("button[type=submit]")).to_be_enabled()
    page.wait_for_timeout(200)
    assert "members_save" not in [sent for sent, _fields in server.requests]


def test_an_action_without_a_draft_goes_when_the_read_after_a_conflict_brought_no_table(page, server):
    server.open()
    dialog = _open_vlans(page)
    server.refusal = _refused_save(409)
    # Another window migrated the device.
    server.table = False
    dialog.locator("button[type=submit]").click()
    expect(page.locator("#librenms-interface-table")).to_have_count(0)
    page.evaluate("hideModal(document.getElementById('htmx-modal'))")

    page.click("#move")

    server.wait_for("move")


@pytest.mark.parametrize("status", [400, 409])
def test_an_action_without_a_draft_goes_when_a_refresh_brought_no_table(page, server, status):
    server.open()
    server.hold.add("page")
    page.route(f"{API}selection/", lambda route: route.fulfill(status=status))
    _box(page, "30").check()
    server.wait_for("page")
    server.table = False
    page.click("#refresh")
    expect(page.locator("#librenms-interface-table")).to_have_count(0)

    page.click("#move")

    server.wait_for("move")


def test_a_save_without_an_answer_also_says_that_the_input_after_it_was_lost(page, server):
    """The page says more when it dropped input than when it dropped nothing."""
    notice = page.locator("#librenms-draft-notice")
    said = []
    for ticks in (False, True):
        server.open()
        server.hold.add("save")
        dialog = _open_vlans(page)
        dialog.locator("button[type=submit]").click()
        server.wait_for("save")
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        if ticks:
            _box(page, "30").check()
        server.held.pop(0)[1].abort()
        expect(notice).to_be_visible()
        said.append(notice.inner_text())

    assert said[0] in said[1] and len(said[1]) > len(said[0])


def test_a_write_that_the_server_refuses_with_a_reason_shows_the_reason(page, server):
    server.open()
    page.route(f"{API}selection/", lambda route: route.fulfill(status=409, json={"error": "Rule 7 is not valid."}))

    _box(page, "30").check()

    expect(page.locator("#librenms-draft-notice")).to_contain_text("Rule 7 is not valid.")
    server.wait_for("page")


@pytest.mark.parametrize(
    ("status", "content_type", "body", "can_save_again"),
    [
        (400, "text/plain", "VLAN 100 has no scope.", True),
        # A rule that became invalid gives a reason; another window's change gives an answer without a body.
        (409, "application/json", '{"error": "VLAN 100 has no scope."}', True),
        (409, "text/html", "", False),
        (500, "text/plain", "VLAN 100 has no scope.", False),
    ],
)
def test_a_refused_dialog_save_keeps_the_dialog_open_and_says_why(
    page, server, status, content_type, body, can_save_again
):
    server.open()
    dialog = _open_vlans(page)
    server.refusal = {"status": status, "content_type": content_type, "body": body}

    dialog.locator("button[type=submit]").click()

    alert = dialog.locator("[data-dialog-refusal]")
    expect(alert).to_be_visible()
    if body:
        expect(alert).to_contain_text("VLAN 100 has no scope.")
    # The dialog says it, and a notice of the page would cover the dialog.
    expect(page.locator("#librenms-draft-notice")).to_have_count(0)
    # After a conflict or a server error the dialog can show choices from before a change of the draft.
    assert dialog.locator("button[type=submit]").is_enabled() is can_save_again
    expect(dialog).to_be_visible()


def test_a_page_that_closes_sends_the_evidence_of_the_required_rows_with_the_last_input(page, server):
    server.open()
    page.on("dialog", lambda dialog: dialog.accept())

    page.evaluate(
        """() => {
            document.querySelector('tr[data-row-key="20"] input').click();
            window.dispatchEvent(new PageTransitionEvent('pagehide'));
        }"""
    )

    sent = server.wait_for("selection")
    assert json.loads(sent["assignments"]) == {"20": {"state": "on", "token": "token-20"}}
    assert json.loads(sent["tokens"]) == {"21": "token-21", "22": "token-22"}
